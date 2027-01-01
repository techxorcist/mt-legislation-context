"""Unit tests for pipeline.jobs.spec_watch: the OpenAPI/table diff and the
generated-documentation plumbing. Offline; the live fetch is not exercised."""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path

import pytest

from pipeline.jobs import spec_watch as sw

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def spec() -> dict:
    return {
        "openapi": "3.1.0",
        "info": {"title": "Bills Service", "version": "v1"},
        "paths": {
            "/v1/bills/{id}": {"get": {"summary": "Get Bill Details by Bill ID"}},
            "/v1/bills/search": {"post": {"summary": "Search bills"}},
        },
        "components": {
            "schemas": {
                "BillStatus": {
                    "properties": {
                        "id": {"type": "integer", "description": "Bill Status Id"},
                        "result": {
                            "type": "string",
                            "enum": ["BILL_PASSED", "BILL_NOT_PASSED"],
                        },
                        "billStatusCode": {"$ref": "#/components/schemas/BillStatusCode"},
                    }
                },
                "BillStatusCode": {
                    "properties": {
                        "name": {"type": "string"},
                        "billProgressCategory": {
                            "$ref": "#/components/schemas/BillProgressCategory",
                            "description": "Deprecated - use billProgressCategory attribute of BillStatus entity",
                        },
                    }
                },
            }
        },
    }


# --- canonical form ------------------------------------------------------


def test_canonical_json_is_order_independent():
    a = {"b": 1, "a": {"y": [1, 2], "x": None}}
    b = {"a": {"x": None, "y": [1, 2]}, "b": 1}
    assert sw.canonical_json(a) == sw.canonical_json(b)
    assert sw.canonical_json(a).endswith("\n")
    assert json.loads(sw.canonical_json(a)) == a


# --- OpenAPI diff --------------------------------------------------------


def test_identical_specs_produce_empty_diff(spec):
    d = sw.diff_openapi("bills", spec, copy.deepcopy(spec))
    assert d.empty
    assert sw.render_report([d], []) == ""


def test_diff_reports_operations_and_schemas(spec):
    new = copy.deepcopy(spec)
    new["paths"]["/v1/bills/filter"] = {"post": {"summary": "Filter bills"}}
    del new["paths"]["/v1/bills/search"]
    new["components"]["schemas"]["Amendment"] = {"properties": {"id": {"type": "integer"}}}
    d = sw.diff_openapi("bills", spec, new)
    assert d.ops_added == ["POST /v1/bills/filter"]
    assert d.ops_removed == ["POST /v1/bills/search"]
    assert d.schemas_added == ["Amendment"]
    assert not d.empty


def test_diff_reports_properties_enums_and_deprecations(spec):
    new = copy.deepcopy(spec)
    props = new["components"]["schemas"]["BillStatus"]["properties"]
    props["result"]["enum"].append("BILL_TABLED")
    props["result"]["enum"].remove("BILL_NOT_PASSED")
    props["vote"] = {"$ref": "#/components/schemas/Vote"}
    props["id"]["deprecated"] = True
    del new["components"]["schemas"]["BillStatusCode"]["properties"]["name"]
    # Deprecation via description text, lifted by a changed description.
    new["components"]["schemas"]["BillStatusCode"]["properties"]["billProgressCategory"][
        "description"
    ] = "Progress category"

    d = sw.diff_openapi("bills", spec, new)
    assert d.props_added == ["BillStatus.vote"]
    assert d.props_removed == ["BillStatusCode.name"]
    assert d.deprecated_added == ["BillStatus.id"]
    assert d.deprecated_removed == ["BillStatusCode.billProgressCategory"]
    assert d.enums_changed == [("BillStatus.result", ["BILL_TABLED"], ["BILL_NOT_PASSED"])]
    assert "BillStatusCode.billProgressCategory" in d.descriptions_changed

    report = sw.render_report([d], [])
    assert "Newly deprecated: `BillStatus.id`" in report
    assert "added `BILL_TABLED`; removed `BILL_NOT_PASSED`" in report


def test_diff_reports_required_changes():
    """The 2026-11-02 committees drift dropped ``propylonUuid`` from
    ``StaffMembership.required`` and the summary never said so (#86)."""
    old = {
        "components": {
            "schemas": {
                "StaffMembership": {
                    "properties": {
                        "propylonUuid": {"type": "string"},
                        "staffId": {"type": "integer"},
                        "staffMembershipType": {"type": "string"},
                    },
                    "required": ["propylonUuid", "staffId", "staffMembershipType"],
                },
                "BillFilterCriteria": {
                    "properties": {"sessionIds": {"type": "array"}},
                },
            }
        }
    }
    new = copy.deepcopy(old)
    schemas = new["components"]["schemas"]
    schemas["StaffMembership"]["required"].remove("propylonUuid")
    # A request body gaining a property that arrives already required is the
    # case that can start 400ing our searches, so it counts as newly required.
    schemas["BillFilterCriteria"]["properties"]["sortBy"] = {"type": "string"}
    schemas["BillFilterCriteria"]["required"] = ["sessionIds", "sortBy"]

    d = sw.diff_openapi("committees", old, new)
    assert d.required_added == [
        "BillFilterCriteria.sessionIds",
        "BillFilterCriteria.sortBy",
    ]
    assert d.required_removed == ["StaffMembership.propylonUuid"]
    assert not d.empty

    report = sw.render_report([d], [])
    assert "No longer required: `StaffMembership.propylonUuid`" in report
    assert "Newly required: `BillFilterCriteria.sessionIds`, `BillFilterCriteria.sortBy`" in report


def test_required_change_alone_makes_the_diff_non_empty(spec):
    new = copy.deepcopy(spec)
    new["components"]["schemas"]["BillStatus"]["required"] = ["id"]
    d = sw.diff_openapi("bills", spec, new)
    assert d.required_added == ["BillStatus.id"]
    assert not d.empty


def test_removed_property_is_not_also_reported_as_no_longer_required():
    old = {"components": {"schemas": {"A": {
        "properties": {"p": {}, "q": {}}, "required": ["p", "q"],
    }}}}
    new = {"components": {"schemas": {"A": {
        "properties": {"q": {}}, "required": ["q"],
    }}}}
    d = sw.diff_openapi("x", old, new)
    assert d.props_removed == ["A.p"]
    assert d.required_removed == []


@pytest.mark.parametrize("required", [None, [], "staffId", {"staffId": True}])
def test_required_tolerates_absent_empty_or_malformed_lists(required):
    """Null, empty or non-list ``required`` reads as "nothing required"."""
    base = {"components": {"schemas": {"A": {"properties": {"staffId": {}}}}}}
    other = copy.deepcopy(base)
    other["components"]["schemas"]["A"]["required"] = required
    for old, new in [(base, other), (other, base)]:
        d = sw.diff_openapi("x", old, new)
        assert d.required_added == [] and d.required_removed == []
        assert d.empty


def test_diff_tolerates_missing_or_null_sections():
    d = sw.diff_openapi("x", {}, {"paths": None, "components": {"schemas": None}})
    assert d.empty
    d = sw.diff_openapi(
        "x",
        {"components": {"schemas": {"A": None}}},
        {"components": {"schemas": {"A": {"properties": {"p": None}}}}},
    )
    assert d.props_added == ["A.p"]


# --- version-only drift --------------------------------------------------


@pytest.fixture
def bumped(spec) -> dict:
    """The same document after an upstream deploy: only ``info.version`` moved."""
    new = copy.deepcopy(spec)
    new["info"]["version"] = "0.291.2"
    return new


def test_version_only_diff_is_empty(spec, bumped):
    d = sw.diff_openapi("bills", spec, bumped)
    assert d.version_changed
    assert (d.version_old, d.version_new) == ("v1", "0.291.2")
    assert d.empty
    assert sw.render_report([d], []) == ""
    assert sw.render_report([d], [], full=True) == ""


def test_version_with_a_real_change_is_not_empty_and_reports_the_version(spec, bumped):
    bumped["components"]["schemas"]["BillStatus"]["properties"]["vote"] = {}
    d = sw.diff_openapi("bills", spec, bumped)
    assert not d.empty
    report = sw.render_report([d], [])
    assert "- info.version: `v1` -> `0.291.2`" in report
    assert "- Properties added: `BillStatus.vote`" in report


@pytest.mark.parametrize(
    "old_info, new_info",
    [
        (None, {"version": "1.0"}),
        ({"version": "1.0"}, None),
        ({}, {"version": "1.0"}),
        ({"version": None}, {"version": "1.0"}),
        ({"version": "1.0"}, {"version": None}),
        ({"version": ""}, {"version": None}),
    ],
)
def test_missing_or_null_info_version_on_one_side_is_still_version_only(
    spec, old_info, new_info
):
    old, new = copy.deepcopy(spec), copy.deepcopy(spec)
    for doc, info in [(old, old_info), (new, new_info)]:
        if info is None:
            del doc["info"]
        else:
            doc["info"] = info
    d = sw.diff_openapi("bills", old, new)
    assert d.empty
    assert sw.render_report([d], []) == ""


def test_hold_version_only_keeps_the_vendored_copy_of_a_bumped_service(spec, bumped):
    """A version bump in one service stays out of a drift PR raised by another."""
    changed = copy.deepcopy(spec)
    changed["info"]["version"] = "v2"
    changed["paths"]["/v1/new"] = {"get": {}}
    old = {"bills": spec, "committees": spec, "docs": spec}
    new = {"bills": bumped, "committees": changed, "docs": copy.deepcopy(spec), "archive": spec}
    diffs, _ = sw.compare(old, {}, new, {})
    held = sw.hold_version_only(old, new, diffs)
    assert held["bills"] is spec  # version only: vendored copy kept
    assert held["committees"] is changed  # real change: new copy, new version
    assert held["docs"] is new["docs"]
    assert held["archive"] is spec  # first snapshot is vendored as served
    assert list(held) == list(new)


@pytest.fixture
def vendored(tmp_path, monkeypatch, spec) -> Path:
    """A throwaway ``docs/`` tree holding ``spec`` for every watched service,
    with the module's paths pointed at it."""
    openapi = tmp_path / "openapi"
    tables = openapi / "tables"
    tables.mkdir(parents=True)
    for name in sw.SPECS:
        (openapi / f"{name}.json").write_text(sw.canonical_json(spec), encoding="utf-8")
    for stem in sw.TABLES:
        (tables / f"{stem}.json").write_text(
            sw.canonical_json([{"id": 1, "code": "A", "name": "x"}]), encoding="utf-8"
        )
    reference = tmp_path / "API-REFERENCE.md"
    reference.write_text(
        f"intro\n{sw.GENERATED_START}\nstale\n{sw.GENERATED_END}\noutro\n", encoding="utf-8"
    )
    monkeypatch.setattr(sw, "OPENAPI_DIR", openapi)
    monkeypatch.setattr(sw, "TABLES_DIR", tables)
    monkeypatch.setattr(sw, "REFERENCE_MD", reference)
    monkeypatch.setattr(sw, "ENDPOINTS_MD", openapi / "ENDPOINTS.md")
    monkeypatch.setattr(sw, "CHANGELOG_MD", openapi / "CHANGELOG.md")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh-output"))
    return tmp_path


def _serve(monkeypatch, specs: dict, tables: dict) -> None:
    async def fake_fetch_all():
        return specs, tables

    monkeypatch.setattr(sw, "fetch_all", fake_fetch_all)


def _run(vendored: Path) -> str:
    args = ["--fetch", "--write", "--report", str(vendored / "report.md"), "--github-output"]
    assert sw.main(args) == 0
    return (vendored / "gh-output").read_text(encoding="utf-8")


def test_run_where_every_service_is_version_only_reports_no_drift(
    vendored, monkeypatch, spec, bumped
):
    old_specs, old_tables = sw.load_vendored()
    before = {p: p.read_text(encoding="utf-8") for p in sw.OPENAPI_DIR.rglob("*.json")}
    _serve(monkeypatch, {name: copy.deepcopy(bumped) for name in sw.SPECS}, old_tables)

    assert _run(vendored) == "changed=false\n"
    assert (vendored / "report.md").read_text(encoding="utf-8") == "No change.\n"
    assert not sw.CHANGELOG_MD.exists()
    # Nothing for the workflow to commit: the vendored copies keep the old version.
    assert {p: p.read_text(encoding="utf-8") for p in sw.OPENAPI_DIR.rglob("*.json")} == before
    assert "| v1 |" in sw.REFERENCE_MD.read_text(encoding="utf-8")


def test_table_change_beside_version_only_specs_is_still_drift(
    vendored, monkeypatch, bumped
):
    """The version rule is per service; it must not mute the reference tables."""
    _, tables = sw.load_vendored()
    tables = copy.deepcopy(tables)
    tables["billStatusCodes"].append({"id": 2, "name": "new row"})
    _serve(monkeypatch, {name: copy.deepcopy(bumped) for name in sw.SPECS}, tables)

    assert _run(vendored) == "changed=true\n"
    changelog = sw.CHANGELOG_MD.read_text(encoding="utf-8")
    assert ": billStatusCodes\n" in changelog
    assert "info.version" not in changelog
    assert sw.load_json(sw.OPENAPI_DIR / "bills.json")["info"]["version"] == "v1"
    assert len(sw.load_json(sw.TABLES_DIR / "billStatusCodes.json")) == 2


def test_held_version_rides_along_with_the_next_real_change(
    vendored, monkeypatch, spec, bumped
):
    served = {name: copy.deepcopy(bumped) for name in sw.SPECS}
    _, tables = sw.load_vendored()
    _serve(monkeypatch, served, tables)
    assert _run(vendored) == "changed=false\n"

    served["bills"]["paths"]["/v1/new"] = {"get": {}}
    assert _run(vendored).endswith("changed=true\n")
    report = (vendored / "report.md").read_text(encoding="utf-8")
    assert "### `bills` service\n- info.version: `v1` -> `0.291.2`" in report
    assert "`committees`" not in report
    assert sw.load_json(sw.OPENAPI_DIR / "bills.json")["info"]["version"] == "0.291.2"
    assert sw.load_json(sw.OPENAPI_DIR / "committees.json")["info"]["version"] == "v1"
    assert sw.CHANGELOG_MD.read_text(encoding="utf-8").count("\n## ") == 1


# --- the CHANGELOG is not truncated ------------------------------------


@pytest.fixture
def many_descriptions(spec) -> tuple[dict, dict, list[str]]:
    """Old and new documents differing in 15 property descriptions."""
    old = copy.deepcopy(spec)
    names = [f"p{i:02d}" for i in range(sw.DESCRIPTIONS_SHOWN + 3)]
    old["components"]["schemas"]["Wide"] = {
        "properties": {n: {"description": "before"} for n in names}
    }
    new = copy.deepcopy(old)
    for n in names:
        new["components"]["schemas"]["Wide"]["properties"][n]["description"] = "after"
    return old, new, [f"Wide.{n}" for n in names]


def test_short_report_truncates_descriptions_and_full_report_does_not(many_descriptions):
    old, new, keys = many_descriptions
    d = sw.diff_openapi("bills", old, new)
    short = sw.render_report([d], [])
    full = sw.render_report([d], [], full=True)

    assert "Descriptions changed on 15 properties" in short
    assert short.rstrip().endswith("`Wide.p11` ...")
    assert "`Wide.p12`" not in short

    assert "Descriptions changed on 15 properties" in full
    assert all(f"`{k}`" in full for k in keys)
    assert "..." not in full


def test_twelve_descriptions_render_the_same_either_way(many_descriptions):
    old, new, keys = many_descriptions
    d = sw.diff_openapi("bills", old, new)
    d.descriptions_changed = d.descriptions_changed[: sw.DESCRIPTIONS_SHOWN]
    assert sw.render_report([d], []) == sw.render_report([d], [], full=True)
    assert "..." not in sw.render_report([d], [])


def test_changelog_gets_every_description_while_the_pr_report_stays_short(
    vendored, monkeypatch, many_descriptions
):
    old, new, keys = many_descriptions
    (sw.OPENAPI_DIR / "bills.json").write_text(sw.canonical_json(old), encoding="utf-8")
    specs, tables = sw.load_vendored()
    _serve(monkeypatch, {**specs, "bills": new}, tables)

    assert _run(vendored) == "changed=true\n"
    changelog = sw.CHANGELOG_MD.read_text(encoding="utf-8")
    assert all(f"`{k}`" in changelog for k in keys)
    assert "..." not in changelog
    report = (vendored / "report.md").read_text(encoding="utf-8")
    assert "`Wide.p11` ..." in report
    assert keys[-1] not in report


# --- table diff ----------------------------------------------------------


def test_table_diff_pairs_rows_on_key_and_flattens_nested_changes():
    old = [
        {"id": 1, "name": "(H) 2nd Reading Passed", "billProgressCategory": {"description": "Floor"}},
        {"id": 2, "name": "(H) Tabled"},
    ]
    new = [
        {"id": 1, "name": "(H) 2nd Reading", "billProgressCategory": {"description": "Progress Stopped"}},
        {"id": 3, "name": "(H) Motion"},
    ]
    d = sw.diff_table("billStatusCodes", "id", old, new)
    assert d.added == ["3"]
    assert d.removed == ["2"]
    assert d.changed == [
        (
            "1",
            {
                "billProgressCategory.description": ("Floor", "Progress Stopped"),
                "name": ("(H) 2nd Reading Passed", "(H) 2nd Reading"),
            },
        )
    ]
    report = sw.render_report([], [d], {"billStatusCodes": new}, {"billStatusCodes": old})
    assert "Rows added (1): `3` (H) Motion" in report
    assert "Rows removed (1): `2` (H) Tabled" in report
    assert "`1` (H) 2nd Reading Passed: billProgressCategory.description: `Floor` -> `Progress Stopped`" in report


def test_table_diff_handles_empty_and_non_dict_rows():
    assert sw.diff_table("t", "id", [], []).empty
    assert sw.diff_table("t", "id", None, [{"id": 1}]).added == ["1"]
    assert sw.diff_table("t", "id", [None, "junk"], [{"id": 1}]).added == ["1"]


# --- generated documentation ---------------------------------------------


def test_replace_generated_swaps_only_the_marked_block():
    doc = f"before\n{sw.GENERATED_START}\nold\n{sw.GENERATED_END}\nafter\n"
    out = sw.replace_generated(doc, f"{sw.GENERATED_START}\nnew\n{sw.GENERATED_END}\n")
    assert out == f"before\n{sw.GENERATED_START}\nnew\n{sw.GENERATED_END}\nafter\n"
    with pytest.raises(ValueError):
        sw.replace_generated("no markers here", "x")


def test_generated_reference_lists_deprecated_fields(spec):
    block = sw.generated_reference({"bills": spec}, {"billStatusCodes": [{"id": 1}]})
    assert block.startswith(sw.GENERATED_START)
    assert block.rstrip().endswith(sw.GENERATED_END)
    assert "| bills | Bills Service | v1 | 3.1.0 |" in block
    assert "`bills` `BillStatusCode.billProgressCategory`: Deprecated - use" in block
    assert "| `billStatusCodes.json` | `/bills/v1/billStatusCodes` | 1 | `id` |" in block


def test_generated_endpoints_do_not_depend_on_method_order(spec):
    """The served document lists methods in one order and the canonical
    vendored copy in another; the listing must come out identical."""
    spec["paths"]["/v1/bills/{id}"] = {
        "put": {"summary": "Update"}, "delete": {"summary": "Remove"}, "get": {"summary": "Get"},
    }
    reordered = copy.deepcopy(spec)
    reordered["paths"]["/v1/bills/{id}"] = {
        "get": {"summary": "Get"}, "delete": {"summary": "Remove"}, "put": {"summary": "Update"},
    }
    out = sw.generated_endpoints({"bills": spec})
    assert out == sw.generated_endpoints({"bills": reordered})
    rows = [line for line in out.splitlines() if "`/v1/bills/{id}`" in line]
    assert [r.split(" | ")[0].strip("| ") for r in rows] == ["GET"]


@pytest.mark.parametrize(
    "key, expected",
    [
        ("GET /v1/bills/{id}", True),
        ("POST /v1/bills/search", True),
        ("POST /v1/documents/findByParameters", True),
        ("POST /v1/legislativeCalendars/byDate", True),
        ("POST /v1/bills/filter/", True),
        ("POST /v1/sessions", False),
        ("POST /v1/documents/uploadBillOther", False),
        ("POST /v1/activeSessions/setActiveSession", False),
        ("PUT /v1/bills/{id}", False),
        ("PATCH /v1/bills/{id}", False),
        ("DELETE /v1/bills/{id}", False),
    ],
)
def test_only_read_operations_are_listed(key, expected):
    assert sw.is_read_operation(key) is expected


def test_a_consumed_operation_is_always_listed():
    key = "POST /v1/documents/shortPdfUrl"
    assert sw.is_read_operation(key) is False
    assert sw.is_read_operation(key, frozenset({key})) is True


def test_every_consumed_operation_appears_in_the_committed_listing():
    listing = sw.ENDPOINTS_MD.read_text(encoding="utf-8")
    for name, keys in sw.CONSUMED.items():
        for key in keys:
            method, path = key.split(" ", 1)
            assert f"| {method} | `{path}` |" in listing, (name, key)


def test_changelog_entry_names_what_changed():
    d = sw.SpecDiff(name="bills", ops_added=["GET /x"])
    t = sw.TableDiff(name="billStatusCodes", key="id")
    entry = sw.changelog_entry(date(2026, 10, 12), "### `bills` service\n- x\n", [d], [t])
    assert entry.startswith("## 2026-10-12: bills\n")


# --- the committed docs match the generator -----------------------------


def test_committed_reference_and_endpoints_are_regenerated_from_vendored_specs():
    """If this fails, run `uv run python -m pipeline.jobs.spec_watch --write`.

    Keeps the generated block in docs/API-REFERENCE.md and docs/openapi/ENDPOINTS.md
    from drifting away from the vendored documents they describe."""
    specs, tables = sw.load_vendored()
    assert set(specs) == set(sw.SPECS), "every watched service must be vendored"
    assert set(tables) == set(sw.TABLES), "every watched table must be vendored"
    doc = sw.REFERENCE_MD.read_text(encoding="utf-8")
    assert sw.replace_generated(doc, sw.generated_reference(specs, tables)) == doc
    assert sw.ENDPOINTS_MD.read_text(encoding="utf-8") == sw.generated_endpoints(specs)


def test_vendored_documents_are_in_canonical_form():
    for path in sorted(sw.OPENAPI_DIR.glob("*.json")) + sorted(sw.TABLES_DIR.glob("*.json")):
        text = path.read_text(encoding="utf-8")
        assert text == sw.canonical_json(json.loads(text)), f"{path.name} is not canonical"


def test_every_consumed_operation_exists_in_the_vendored_spec():
    """An endpoint we call vanishing from upstream's document is a drift
    signal; a typo in CONSUMED would silently drop a "Used" mark."""
    specs, _ = sw.load_vendored()
    assert set(sw.CONSUMED) <= set(specs)
    for name, keys in sw.CONSUMED.items():
        missing = keys - set(sw._operations(specs[name]))
        assert not missing, f"{name}: {sorted(missing)}"
    assert "GET /v1/staffMembers" in sw.CONSUMED["legislators"]
