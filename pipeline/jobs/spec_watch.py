"""Watch the Montana Legislature API's own OpenAPI documents and reference tables.

Each live-plane service publishes a springdoc OpenAPI 3.1 document (see
``docs/API-REFERENCE.md`` §1). We vendor those documents, plus the small
reference tables whose rows drive our vocabulary (status codes, progress
categories), under ``docs/openapi/``. This job fetches the current versions,
canonicalizes them, diffs them against the vendored copies, and renders a
human-readable report of what changed.

Why canonicalize: the served documents carry no ETag or Last-Modified and are
not byte-stable between fetches (the committees document reorders keys), so a
text diff would alarm on nothing. Sorting keys makes identical content
identical bytes.

Why both specs and tables: the August 2026 change had a schema half (the new
``result`` field) and a data half (two mis-keyed rows in the status mapping).
A schema watcher sees only the first. The tables are where the second shows.

Pure functions (``canonical_json``, ``diff_openapi``, ``diff_table``,
``render_report``, ``generated_reference``, ``replace_generated``) take and
return plain values and are unit-tested. I/O lives in ``fetch_all`` and
``main``.

Usage::

    uv run python -m pipeline.jobs.spec_watch --fetch --report report.md
    uv run python -m pipeline.jobs.spec_watch --fetch --write --report report.md

``--write`` overwrites the vendored copies, regenerates the generated block in
``docs/API-REFERENCE.md`` and ``docs/openapi/ENDPOINTS.md``, and appends an
entry to ``docs/openapi/CHANGELOG.md``. With ``--github-output`` the job also
writes ``changed=true|false`` to ``$GITHUB_OUTPUT`` for the workflow.

A service whose only difference is ``info.version`` counts as unchanged: the
services stamp a new version on every upstream deploy, so a version alone says
nothing about the contract. Its vendored copy is left as it is, and the bump
is reported with the next change of substance (see ``hold_version_only``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from pipeline.fetch.client import LegmtClient

ROOT = Path(__file__).resolve().parents[2]
OPENAPI_DIR = ROOT / "docs" / "openapi"
TABLES_DIR = OPENAPI_DIR / "tables"
REFERENCE_MD = ROOT / "docs" / "API-REFERENCE.md"
ENDPOINTS_MD = OPENAPI_DIR / "ENDPOINTS.md"
CHANGELOG_MD = OPENAPI_DIR / "CHANGELOG.md"

GENERATED_START = "<!-- generated:start -->"
GENERATED_END = "<!-- generated:end -->"

# Service name -> (OpenAPI document path, Swagger UI path). The archive service
# mounts springdoc under /v1; the others at the service root.
SPECS: dict[str, tuple[str, str]] = {
    "bills": ("/bills/api-docs", "/bills/swagger-ui/index.html"),
    "committees": ("/committees/api-docs", "/committees/swagger-ui/index.html"),
    "legislators": ("/legislators/api-docs", "/legislators/swagger-ui/index.html"),
    "docs": ("/docs/api-docs", "/docs/swagger-ui/index.html"),
    "archive": ("/archive/v1/api-docs", "/archive/swagger-ui/index.html"),
}

# Operations this repo actually calls, per service, as ``"METHOD /path"`` keys
# of the vendored document. Rendered as the "Used" column of ENDPOINTS.md so a
# reader can tell the handful we depend on from the hundreds documented; a test
# asserts every entry still exists in the vendored spec, so an upstream removal
# of an endpoint we call fails loudly. Keep in step with pipeline/fetch/ and
# the jobs that call the API directly (watch_session, check_api, this module).
CONSUMED: dict[str, frozenset[str]] = {
    "bills": frozenset({
        "GET /v1/activeSessions/getActiveSession",
        "GET /v1/billProgressCategories",
        "GET /v1/billStatusCodes",
        "POST /v1/bills/search",
        "GET /v1/votes/findByBillId",
    }),
    "committees": frozenset({
        "GET /v1/executiveActions/findByBillId",
        "POST /v1/nonStandingCommittees/search",
        "GET /v1/standingCommitteeMeetingBillHearings/findByBillId",
        "GET /v1/standingCommittees/findBySessionId",
    }),
    "legislators": frozenset({
        "GET /v1/legislators",
        "GET /v1/staffMembers",  # bill drafters / fiscal analysts (#71)
        "GET /v1/organizations",  # AGENCY requester names (#77)
    }),
    "docs": frozenset({
        "GET /v1/documents/getBillAmendments",
        "GET /v1/documents/getBillFiscalNotes",
        "GET /v1/documents/getBillFiscalNotesRebuttals",
        "GET /v1/documents/getBillOther",
        "GET /v1/documents/getBillVersions",
    }),
    "archive": frozenset({
        "GET /v1/actionTypes",
        "POST /v1/bills/search",
        "GET /v1/progressCategories",
        "GET /v1/sessions",
    }),
}

# Reference tables: file stem -> (path, key field used to pair rows across
# snapshots). ``code`` is the stable key on the archive action types, which
# carry no id.
TABLES: dict[str, tuple[str, str]] = {
    "billStatusCodes": ("/bills/v1/billStatusCodes", "id"),
    "billProgressCategories": ("/bills/v1/billProgressCategories", "id"),
    "archive-actionTypes": ("/archive/v1/actionTypes", "code"),
    "archive-progressCategories": ("/archive/v1/progressCategories", "code"),
}


# --- canonical form ------------------------------------------------------


def canonical_json(obj: Any) -> str:
    """Deterministic JSON text: sorted keys, one-space indent, trailing newline."""
    return json.dumps(obj, sort_keys=True, indent=1, ensure_ascii=False) + "\n"


def load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


# --- OpenAPI diff --------------------------------------------------------


def _is_deprecated(prop: dict) -> bool:
    if prop.get("deprecated") is True:
        return True
    return "deprecat" in str(prop.get("description") or "").lower()


def _required(schema: dict | None) -> set[str]:
    """Property names a schema lists as ``required``.

    Anything other than a list (absent, null, a bare string) reads as nothing
    required, so a malformed document never yields per-character names.
    """
    req = (schema or {}).get("required")
    if not isinstance(req, list):
        return set()
    return {r for r in req if isinstance(r, str)}


def _schemas(spec: dict) -> dict[str, dict]:
    return (spec.get("components") or {}).get("schemas") or {}


def _operations(spec: dict) -> dict[str, dict]:
    """``"GET /v1/bills/{id}"`` -> operation object."""
    ops: dict[str, dict] = {}
    for path, methods in (spec.get("paths") or {}).items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            if method.lower() in {
                "get",
                "post",
                "put",
                "patch",
                "delete",
                "head",
                "options",
            }:
                ops[f"{method.upper()} {path}"] = op or {}
    return ops


@dataclass
class SpecDiff:
    name: str
    version_old: str | None = None
    version_new: str | None = None
    ops_added: list[str] = field(default_factory=list)
    ops_removed: list[str] = field(default_factory=list)
    schemas_added: list[str] = field(default_factory=list)
    schemas_removed: list[str] = field(default_factory=list)
    props_added: list[str] = field(default_factory=list)  # "Schema.prop"
    props_removed: list[str] = field(default_factory=list)
    deprecated_added: list[str] = field(default_factory=list)
    deprecated_removed: list[str] = field(default_factory=list)
    required_added: list[str] = field(default_factory=list)  # "Schema.prop"
    required_removed: list[str] = field(default_factory=list)
    enums_changed: list[tuple[str, list[str], list[str]]] = field(
        default_factory=list
    )  # (Schema.prop, added values, removed values)
    descriptions_changed: list[str] = field(default_factory=list)
    baseline: bool = False  # first snapshot; nothing to diff against

    @property
    def version_changed(self) -> bool:
        return self.version_old != self.version_new

    @property
    def empty(self) -> bool:
        """Nothing of substance changed.

        ``info.version`` is left out on purpose: the services bump it on
        every deploy, so a diff that is only a version is not drift. The
        report still prints the version line beside any real change.
        """
        return not any(
            [
                self.baseline,
                self.ops_added,
                self.ops_removed,
                self.schemas_added,
                self.schemas_removed,
                self.props_added,
                self.props_removed,
                self.deprecated_added,
                self.deprecated_removed,
                self.required_added,
                self.required_removed,
                self.enums_changed,
                self.descriptions_changed,
            ]
        )


def diff_openapi(name: str, old: dict, new: dict) -> SpecDiff:
    """Structural diff of two OpenAPI documents, in the terms a reader cares about."""
    d = SpecDiff(name=name)
    d.version_old = str((old.get("info") or {}).get("version") or "") or None
    d.version_new = str((new.get("info") or {}).get("version") or "") or None

    old_ops, new_ops = _operations(old), _operations(new)
    d.ops_added = sorted(set(new_ops) - set(old_ops))
    d.ops_removed = sorted(set(old_ops) - set(new_ops))

    old_s, new_s = _schemas(old), _schemas(new)
    d.schemas_added = sorted(set(new_s) - set(old_s))
    d.schemas_removed = sorted(set(old_s) - set(new_s))

    for schema in sorted(set(old_s) & set(new_s)):
        op = (old_s[schema] or {}).get("properties") or {}
        np = (new_s[schema] or {}).get("properties") or {}
        d.props_added += [f"{schema}.{p}" for p in sorted(set(np) - set(op))]
        d.props_removed += [f"{schema}.{p}" for p in sorted(set(op) - set(np))]
        # A property that arrives already required counts as newly required: on
        # a request body we send, that is what starts our calls failing. A
        # property that left the schema is reported once, as removed.
        oreq, nreq = _required(old_s[schema]), _required(new_s[schema])
        d.required_added += [f"{schema}.{p}" for p in sorted(nreq - oreq)]
        d.required_removed += [
            f"{schema}.{p}" for p in sorted((oreq - nreq) & set(np))
        ]
        for prop in sorted(set(op) & set(np)):
            o, n = op[prop] or {}, np[prop] or {}
            key = f"{schema}.{prop}"
            if _is_deprecated(n) and not _is_deprecated(o):
                d.deprecated_added.append(key)
            elif _is_deprecated(o) and not _is_deprecated(n):
                d.deprecated_removed.append(key)
            oe, ne = o.get("enum"), n.get("enum")
            if (oe or ne) and sorted(map(str, oe or [])) != sorted(map(str, ne or [])):
                d.enums_changed.append(
                    (
                        key,
                        sorted(set(map(str, ne or [])) - set(map(str, oe or []))),
                        sorted(set(map(str, oe or [])) - set(map(str, ne or []))),
                    )
                )
            if (o.get("description") or "") != (n.get("description") or ""):
                d.descriptions_changed.append(key)
    return d


# --- reference-table diff ------------------------------------------------


@dataclass
class TableDiff:
    name: str
    key: str
    added: list[Any] = field(default_factory=list)
    removed: list[Any] = field(default_factory=list)
    changed: list[tuple[Any, dict[str, tuple[Any, Any]]]] = field(
        default_factory=list
    )  # (key, {field: (old, new)})
    baseline: bool = False

    @property
    def empty(self) -> bool:
        return not (self.baseline or self.added or self.removed or self.changed)


def _flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    """``{"a": {"b": 1}}`` -> ``{"a.b": 1}`` so nested rows diff field by field."""
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(_flatten(v, f"{prefix}{k}."))
    else:
        out[prefix[:-1]] = obj
    return out


def diff_table(name: str, key: str, old: list, new: list) -> TableDiff:
    """Row-level diff of two reference-table snapshots, paired on ``key``."""
    d = TableDiff(name=name, key=key)
    old_by = {str(r.get(key)): r for r in old or [] if isinstance(r, dict)}
    new_by = {str(r.get(key)): r for r in new or [] if isinstance(r, dict)}
    d.added = sorted(set(new_by) - set(old_by), key=_sort_key)
    d.removed = sorted(set(old_by) - set(new_by), key=_sort_key)
    for k in sorted(set(old_by) & set(new_by), key=_sort_key):
        fo, fn = _flatten(old_by[k]), _flatten(new_by[k])
        changes = {
            f: (fo.get(f), fn.get(f))
            for f in sorted(set(fo) | set(fn))
            if fo.get(f) != fn.get(f)
        }
        if changes:
            d.changed.append((k, changes))
    return d


def _sort_key(s: str) -> tuple[int, Any]:
    try:
        return (0, int(s))
    except ValueError:
        return (1, s)


# --- report --------------------------------------------------------------

# How many changed descriptions the short report names before it trails off.
DESCRIPTIONS_SHOWN = 12


def _row_label(rows: list, key: str, k: str) -> str:
    for r in rows:
        if str(r.get(key)) == k:
            return str(r.get("name") or r.get("description") or "")
    return ""


def render_report(
    spec_diffs: list[SpecDiff],
    table_diffs: list[TableDiff],
    tables_new: dict[str, list] | None = None,
    tables_old: dict[str, list] | None = None,
    *,
    full: bool = False,
) -> str:
    """Markdown summary. Empty string when nothing changed.

    By default the list of changed descriptions is cut at
    ``DESCRIPTIONS_SHOWN``, which suits a pull-request body. ``full=True``
    lists every one; that is the form written to the CHANGELOG, the permanent
    record.
    """
    lines: list[str] = []
    for d in spec_diffs:
        if d.empty:
            continue
        lines.append(f"### `{d.name}` service")
        if d.baseline:
            lines += ["- First snapshot vendored; nothing to diff against yet.", ""]
            continue
        if d.version_changed:
            lines.append(f"- info.version: `{d.version_old}` -> `{d.version_new}`")
        for label, items in [
            ("Operations added", d.ops_added),
            ("Operations removed", d.ops_removed),
            ("Schemas added", d.schemas_added),
            ("Schemas removed", d.schemas_removed),
            ("Properties added", d.props_added),
            ("Properties removed", d.props_removed),
            ("Newly deprecated", d.deprecated_added),
            ("No longer deprecated", d.deprecated_removed),
            ("Newly required", d.required_added),
            ("No longer required", d.required_removed),
        ]:
            if items:
                lines.append(f"- {label}: " + ", ".join(f"`{i}`" for i in items))
        for key, added, removed in d.enums_changed:
            parts = []
            if added:
                parts.append("added " + ", ".join(f"`{v}`" for v in added))
            if removed:
                parts.append("removed " + ", ".join(f"`{v}`" for v in removed))
            lines.append(f"- Enum `{key}`: " + "; ".join(parts))
        if d.descriptions_changed:
            cut = not full and len(d.descriptions_changed) > DESCRIPTIONS_SHOWN
            shown = (
                d.descriptions_changed[:DESCRIPTIONS_SHOWN]
                if cut
                else d.descriptions_changed
            )
            lines.append(
                f"- Descriptions changed on {len(d.descriptions_changed)} "
                "propert" + ("y" if len(d.descriptions_changed) == 1 else "ies")
                + ": " + ", ".join(f"`{i}`" for i in shown)
                + (" ..." if cut else "")
            )
        lines.append("")
    for t in table_diffs:
        if t.empty:
            continue
        new_rows = (tables_new or {}).get(t.name, [])
        old_rows = (tables_old or {}).get(t.name, [])
        lines.append(f"### `{t.name}` table")
        if t.baseline:
            lines += [
                f"- First snapshot vendored ({len(new_rows)} rows); nothing to diff against yet.",
                "",
            ]
            continue
        if t.added:
            lines.append(
                f"- Rows added ({len(t.added)}): "
                + ", ".join(
                    f"`{k}` {_row_label(new_rows, t.key, k)}".rstrip() for k in t.added
                )
            )
        if t.removed:
            lines.append(
                f"- Rows removed ({len(t.removed)}): "
                + ", ".join(
                    f"`{k}` {_row_label(old_rows, t.key, k)}".rstrip()
                    for k in t.removed
                )
            )
        if t.changed:
            lines.append(f"- Rows changed ({len(t.changed)}):")
            for k, changes in t.changed[:40]:
                label = _row_label(old_rows, t.key, k)
                detail = "; ".join(
                    f"{f}: `{o}` -> `{n}`" for f, (o, n) in changes.items()
                )
                lines.append(f"  - `{k}` {label}: {detail}".replace(" :", ":"))
            if len(t.changed) > 40:
                lines.append(f"  - ... and {len(t.changed) - 40} more")
        lines.append("")
    return "\n".join(lines).rstrip() + ("\n" if lines else "")


# --- generated documentation ---------------------------------------------


def deprecated_fields(specs: dict[str, dict]) -> list[tuple[str, str, str]]:
    """``(service, "Schema.prop", description)`` for every deprecated property."""
    out = []
    for name in sorted(specs):
        for schema, body in sorted(_schemas(specs[name]).items()):
            for prop, p in sorted(((body or {}).get("properties") or {}).items()):
                if _is_deprecated(p or {}):
                    out.append((name, f"{schema}.{prop}", str(p.get("description") or "")))
    return out


def generated_reference(specs: dict[str, dict], tables: dict[str, list]) -> str:
    """The block that lives between the markers in docs/API-REFERENCE.md."""
    lines = [
        GENERATED_START,
        "<!-- Regenerated by `uv run python -m pipeline.jobs.spec_watch --write`; "
        "edit the generator, not this block. -->",
        "",
        "| Service | `info.title` | `info.version` | OpenAPI | Swagger UI | Document | Operations | Schemas | Vendored copy |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name in SPECS:
        spec = specs.get(name)
        if spec is None:
            continue
        doc_path, ui_path = SPECS[name]
        info = spec.get("info") or {}
        lines.append(
            f"| {name} | {info.get('title', '')} | {info.get('version', '')} | "
            f"{spec.get('openapi', '')} | `{ui_path}` | `{doc_path}` | "
            f"{len(_operations(spec))} | {len(_schemas(spec))} | `docs/openapi/{name}.json` |"
        )
    lines += [
        "",
        "Reference tables vendored under `docs/openapi/tables/`:",
        "",
        "| Table | Endpoint | Rows | Paired on |",
        "| --- | --- | --- | --- |",
    ]
    for stem, (path, key) in TABLES.items():
        rows = tables.get(stem)
        lines.append(
            f"| `{stem}.json` | `{path}` | {len(rows) if rows is not None else '?'} | `{key}` |"
        )
    deps = deprecated_fields(specs)
    lines += ["", "Properties the schemas mark deprecated:", ""]
    if deps:
        for svc, key, desc in deps:
            lines.append(f"- `{svc}` `{key}`: {desc}")
    else:
        lines.append("- none")
    lines.append(GENERATED_END)
    return "\n".join(lines) + "\n"


_READ_POST_PREFIXES = ("search", "find", "filter", "by", "get")


def is_read_operation(key: str, used: frozenset[str] = frozenset()) -> bool:
    """Whether ``"METHOD /path"`` only reads.

    ``GET`` always does. The services also put queries behind ``POST``
    (``/search``, ``/findByParameters``, ``/byDate``): those are recognised
    by the last path segment. Anything this repo calls counts as read, so a
    consumed operation can never drop out of the listing unnoticed.
    """
    if key in used:
        return True
    method, path = key.split(" ", 1)
    if method == "GET":
        return True
    if method != "POST":
        return False
    return path.rstrip("/").rsplit("/", 1)[-1].startswith(_READ_POST_PREFIXES)


def generated_endpoints(specs: dict[str, dict]) -> str:
    """Read-operation listing per service, for docs/openapi/ENDPOINTS.md."""
    lines = [
        "# Read operations documented by each legmt API service",
        "",
        "Generated by `uv run python -m pipeline.jobs.spec_watch --write` from the",
        "vendored OpenAPI documents in this directory. Do not edit by hand.",
        "",
        "Only operations that read are listed: every `GET`, and the `POST` routes",
        "that are queries (`/search`, `/find...`, `/filter`, `/by...`). The",
        "services also document routes that create or change records, for staff",
        "systems; this project never calls them and they are left out here.",
        "",
        "**Used** marks the operations this repo calls (`CONSUMED` in",
        "`pipeline/jobs/spec_watch.py`).",
        "",
    ]
    for name in SPECS:
        spec = specs.get(name)
        if spec is None:
            continue
        info = spec.get("info") or {}
        lines.append(f"## {name}: {info.get('title', '')} {info.get('version', '')}")
        lines.append("")
        lines.append("| Method | Path | Summary | Used |")
        lines.append("| --- | --- | --- | --- |")
        used = CONSUMED.get(name, frozenset())
        # Sort by (path, method), never by path alone: a path-only key keeps
        # the document's method order, which differs between the served JSON
        # and the canonical (sorted-key) vendored copy, so --write and the
        # regeneration test disagreed on 2026-10-14 and turned the guard red.
        for key, op in sorted(_operations(spec).items(), key=lambda kv: tuple(reversed(kv[0].split(" ", 1)))):
            if not is_read_operation(key, used):
                continue
            method, path = key.split(" ", 1)
            summary = str(op.get("summary") or op.get("operationId") or "").strip()
            mark = "yes" if key in used else ""
            lines.append(f"| {method} | `{path}` | {summary} | {mark} |")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def replace_generated(doc: str, block: str) -> str:
    """Swap the text between the markers (inclusive) for ``block``."""
    start = doc.find(GENERATED_START)
    end = doc.find(GENERATED_END)
    if start < 0 or end < 0 or end < start:
        raise ValueError(
            f"document lacks the {GENERATED_START} / {GENERATED_END} markers"
        )
    end += len(GENERATED_END)
    # Consume one trailing newline so the block's own newline does not double up.
    if doc[end : end + 1] == "\n":
        end += 1
    return doc[:start] + block + doc[end:]


def changelog_entry(
    today: date, report: str, spec_diffs: list[SpecDiff], table_diffs: list[TableDiff]
) -> str:
    changed = [d.name for d in spec_diffs if not d.empty] + [
        t.name for t in table_diffs if not t.empty
    ]
    head = f"## {today.isoformat()}: " + (", ".join(changed) if changed else "no change")
    return head + "\n\n" + report.rstrip() + "\n\n"


# --- I/O -----------------------------------------------------------------


async def fetch_all() -> tuple[dict[str, dict], dict[str, list]]:
    specs: dict[str, dict] = {}
    tables: dict[str, list] = {}
    async with LegmtClient() as client:
        for name, (path, _ui) in SPECS.items():
            specs[name] = await client.get_json(path)
        for stem, (path, _key) in TABLES.items():
            tables[stem] = await client.get_json(path)
    return specs, tables


def load_vendored() -> tuple[dict[str, dict], dict[str, list]]:
    specs = {
        name: load_json(OPENAPI_DIR / f"{name}.json")
        for name in SPECS
        if (OPENAPI_DIR / f"{name}.json").exists()
    }
    tables = {
        stem: load_json(TABLES_DIR / f"{stem}.json")
        for stem in TABLES
        if (TABLES_DIR / f"{stem}.json").exists()
    }
    return specs, tables


def compare(
    old_specs: dict[str, dict],
    old_tables: dict[str, list],
    new_specs: dict[str, dict],
    new_tables: dict[str, list],
) -> tuple[list[SpecDiff], list[TableDiff]]:
    spec_diffs = []
    for name in new_specs:
        if name in old_specs:
            spec_diffs.append(diff_openapi(name, old_specs[name], new_specs[name]))
        else:
            spec_diffs.append(SpecDiff(name=name, baseline=True))
    table_diffs = []
    for stem in new_tables:
        if stem in old_tables:
            table_diffs.append(
                diff_table(stem, TABLES[stem][1], old_tables[stem], new_tables[stem])
            )
        else:
            table_diffs.append(TableDiff(name=stem, key=TABLES[stem][1], baseline=True))
    return spec_diffs, table_diffs


def hold_version_only(
    old_specs: dict[str, dict],
    new_specs: dict[str, dict],
    spec_diffs: list[SpecDiff],
) -> dict[str, dict]:
    """The documents to vendor: ``new_specs``, except that a service whose
    only difference is ``info.version`` keeps its vendored copy.

    Holding the old copy back keeps the old version on record, so the next
    change of substance reports the whole ``old -> new`` jump, and keeps a
    version bump in one service out of a drift PR raised by another.
    """
    held = {
        d.name
        for d in spec_diffs
        if d.empty and d.version_changed and d.name in old_specs
    }
    return {
        name: old_specs[name] if name in held else spec
        for name, spec in new_specs.items()
    }


def write_all(
    specs: dict[str, dict],
    tables: dict[str, list],
    report: str,
    spec_diffs: list[SpecDiff],
    table_diffs: list[TableDiff],
    today: date | None = None,
) -> None:
    OPENAPI_DIR.mkdir(parents=True, exist_ok=True)
    TABLES_DIR.mkdir(parents=True, exist_ok=True)
    for name, spec in specs.items():
        (OPENAPI_DIR / f"{name}.json").write_text(canonical_json(spec), encoding="utf-8")
    for stem, rows in tables.items():
        (TABLES_DIR / f"{stem}.json").write_text(canonical_json(rows), encoding="utf-8")
    REFERENCE_MD.write_text(
        replace_generated(
            REFERENCE_MD.read_text(encoding="utf-8"), generated_reference(specs, tables)
        ),
        encoding="utf-8",
    )
    ENDPOINTS_MD.write_text(generated_endpoints(specs), encoding="utf-8")
    if report:
        entry = changelog_entry(today or date.today(), report, spec_diffs, table_diffs)
        existing = CHANGELOG_MD.read_text(encoding="utf-8") if CHANGELOG_MD.exists() else ""
        header, _, body = existing.partition("\n## ")
        if not header.strip():
            header = "# Changes observed in the legmt API documents and reference tables\n\nNewest first. Entries are written by `pipeline.jobs.spec_watch`.\n"
        rest = ("## " + body) if body else ""
        CHANGELOG_MD.write_text(header.rstrip() + "\n\n" + entry + rest, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--fetch", action="store_true", help="fetch current documents from the API")
    ap.add_argument("--write", action="store_true", help="overwrite vendored copies and regenerate docs")
    ap.add_argument("--report", type=Path, help="write the markdown report here")
    ap.add_argument("--github-output", action="store_true", help="write changed=... to $GITHUB_OUTPUT")
    args = ap.parse_args(argv)

    old_specs, old_tables = load_vendored()
    if args.fetch:
        new_specs, new_tables = asyncio.run(fetch_all())
    else:
        new_specs, new_tables = old_specs, old_tables

    spec_diffs, table_diffs = compare(old_specs, old_tables, new_specs, new_tables)
    # Short form for the report file, the log and the PR body.
    report = render_report(spec_diffs, table_diffs, new_tables, old_tables)
    changed = bool(report)

    if args.report:
        args.report.write_text(report or "No change.\n", encoding="utf-8")
    if args.write:
        # The CHANGELOG is the permanent record, so it gets the untruncated form.
        full_report = render_report(
            spec_diffs, table_diffs, new_tables, old_tables, full=True
        )
        write_all(
            hold_version_only(old_specs, new_specs, spec_diffs),
            new_tables,
            full_report,
            spec_diffs,
            table_diffs,
        )
    if args.github_output and (out := os.environ.get("GITHUB_OUTPUT")):
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"changed={'true' if changed else 'false'}\n")

    sys.stdout.write(report or "No change.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
