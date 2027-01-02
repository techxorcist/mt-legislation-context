"""Generate ``pipeline/config/legacy_keys.json`` from the July/August join.

In August 2026 the Legislature's API replaced its action vocabulary: the old
outcome-bearing descriptions ("Committee Report--Bill Concurred as Amended")
became a short name plus a ``result`` enum ("Committee Report" +
``BILL_CONCURRED_AS_AMENDED``). The MTFP procedure table in ``actions.json``
is keyed by the old descriptions. Rather than redesign the classifier, we
translate: ``(new cleaned name, result) -> old key``, built from the one
dataset that exists in both vocabularies, the 2025 session.

Inputs (docs/PLAN-vocabulary-migration.md, Phase 2):

* the July oracle: ``data/raw/20251`` as committed at the git tag
  ``vocab-migration/oracle-july-2025`` (old descriptions, and the code-level
  progress category each action carried then);
* the current committed ``data/raw/20251`` (new names and ``result``).

Both carry the API's action ids, so the join is exact. Every pair that maps
to one old key is taken as is. Pairs that map to several old keys are
resolved here, by name, with a reason (``RESOLUTIONS``); an unresolved
ambiguity stops the build so a new one cannot slip through silently. Two
pairs are the inverted rows of the August table (issue #44), and two are the
negative third readings upstream wrote over carried votes on 2027-01-01
(this repository's issue #11); the table marks them as corrections and the
classifier applies the guard.

The table also carries the progress category per ``(old key, house)``, where
house is "first" or "second" by comparing the action's chamber with the
bill's origin chamber. In July the category came from the status *code*,
whose chamber was sometimes wrong (a Senate tabling entered under the House
code); the majority per (key, house) is taken and the minorities are recorded
in the table for inspection. Phase 3 reads this instead of the API's
deprecated code-level category.

Usage::

    uv run python -m pipeline.jobs.build_legacy_keys            # rewrite the table
    uv run python -m pipeline.jobs.build_legacy_keys --oracle   # also rewrite the oracle fixture
    uv run python -m pipeline.jobs.build_legacy_keys --check    # exit 1 if the table would change

``--oracle`` runs today's derivation over the July data and writes
``tests/fixtures/oracle/july_2025_derived.json`` (status and progress per
bill), the baseline the concordance tests compare the current data against.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from pipeline.config import load_actions
from pipeline.derive.classify_actions import build_action_lookup, clean_description

REPO_ROOT = Path(__file__).resolve().parents[2]
ORACLE_TAG = "vocab-migration/oracle-july-2025"
SESSION_ORDINAL = 20251
TABLE_PATH = REPO_ROOT / "pipeline" / "config" / "legacy_keys.json"
ORACLE_FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "oracle" / "july_2025_derived.json"

# Pairs that stood for several old keys in 2025, and which one the table
# takes. Reasons are from the plan's "Ambiguous pairs" table.
RESOLUTIONS: dict[tuple[str, str | None], tuple[str, str]] = {
    ("2nd Reading", "BILL_NOT_PASSED"): (
        "2nd Reading Not Passed",
        "both old keys carry `failed`; Not Passed has the superset of flags",
    ),
    ("2nd Reading", "BILL_NOT_CONCURRED"): (
        "2nd Reading Not Concurred",
        "both old keys carry `failed`; Not Concurred has the superset of flags",
    ),
    ("2nd Reading Senate Amendments", "BILL_CONCURRED_AS_AMENDED"): (
        "2nd Reading Senate Amendments Concurred",
        "the one 'Not Concur Motion Failed' row has the same outcome (concurred)",
    ),
    ("2nd Reading House Amendments", "BILL_NOT_CONCURRED_AS_AMENDED"): (
        "2nd Reading House Amendments Not Concurred",
        "identical flags on both old keys",
    ),
    ("Reconsidered Previous Action", "REVOTE_ON_PREVIOUS_ACTION"): (
        "Reconsidered Previous Action; Placed on 2nd Reading",
        "identical flags on both old keys; 36 of 43 rows were this one",
    ),
    ("Transmitted to Senate", None): (
        "Transmitted to Senate",
        "identical flags; the Governor's-amendments variant occurred once",
    ),
    ("Returned to Senate", None): (
        "Returned to Senate",
        "identical flags; the Governor's-amendments variant occurred once",
    ),
    ("Bill Withdrawn", None): (
        "Bill Withdrawn per House Rule H30-50(3)(b)",
        "identical flags on both old keys; the House-rule form is the majority",
    ),
    ("Veto Override Vote in Progress", None): (
        "Veto Override Vote Mail Poll in Progress",
        "the 'Letter Being Prepared' form was unmatched in July too",
    ),
    # The two inverted rows of the August table (#44). The majority old key is
    # what the rows meant; the classifier applies the guard named here.
    ("Committee Report", "BILL_NOT_CONCURRED_AS_AMENDED"): (
        "Committee Report--Bill Concurred as Amended",
        "inverted row (#44): in 2025 every instance followed an affirmative executive action",
    ),
    ("3rd Reading", "BILL_CONCURRED"): (
        "3rd Reading Concurred",
        "inverted row (#44): rows on failed votes carried BILL_CONCURRED; upstream "
        "corrected 11 of the 14 on 2027-01-01 and 3 remain",
    ),
    # Upstream's correction of 2027-01-01 (#11) rewrote 17 third-reading
    # results to the negative form. Most were failed votes; six had carried
    # and the bill had gone on. The majority old key is what the pair means,
    # and the classifier's guard picks out the contradicted rows.
    ("3rd Reading", "BILL_NOT_CONCURRED"): (
        "3rd Reading Failed",
        "upstream correction of 2027-01-01: 11 rows are failed votes; 3 carried and "
        "the bill proceeded (guarded correction)",
    ),
    ("3rd Reading", "BILL_NOT_PASSED"): (
        "3rd Reading Failed",
        "21 failed votes; 3 rows flipped upstream on 2027-01-01 carried and were "
        "transmitted (guarded correction)",
    ),
}

# Pairs the join cannot produce because they never occurred in 2025: the
# sanctioned way to teach the classifier a pair the 2027 session introduces
# (RUNBOOK-2027 section 4). Each maps to an existing actions.json key with
# the reason; the generator adds them to the table marked ``"manual": true``
# and refuses one that conflicts with a joined pair.
MANUAL_PAIRS: dict[tuple[str, str | None], tuple[str, str]] = {
    # Added ahead of need: if upstream un-inverts the committee report the
    # way it did the third readings, every amended bill leaving a
    # second-chamber committee would otherwise go unmatched and its status
    # would stop moving (273 rows in 2025). The negative committee-report
    # pairs are deliberately NOT pre-added: their keys carry no category, so
    # adding them would silence the monitor without fixing the status.
    ("Committee Report", "BILL_CONCURRED_AS_AMENDED"): (
        "Committee Report--Bill Concurred as Amended",
        "the un-inverted form of the #44 row; upstream began correcting inverted rows on 2027-01-01",
    ),
}

_CONTRADICTED_GUARD_TEXT = (
    "apply only when the floor vote attached to the action carried (yes > no, "
    "effective tally) AND a transmittal, return or enrolling row follows before "
    "any later 3rd Reading or reconsideration; otherwise keep the upstream "
    "meaning, '3rd Reading Failed', and flag the row for review when the vote "
    "carried on a simple-majority bill with no such row yet, or when such a row "
    "follows a vote that failed or is not attached"
)

CORRECTIONS: list[dict[str, Any]] = [
    {
        "id": "committee-report-inverted",
        "name": "Committee Report",
        "result": "BILL_NOT_CONCURRED_AS_AMENDED",
        "upstream_means": "the committee did not concur in the bill as amended",
        "corrected_key": "Committee Report--Bill Concurred as Amended",
        "guard": "prior-executive-action-affirmative",
        "guard_text": (
            "apply only when the bill's most recent earlier Committee Executive "
            "Action in the same chamber carries an affirmative result "
            "(BILL_CONCURRED, BILL_CONCURRED_AS_AMENDED, BILL_PASSED, "
            "BILL_PASSED_AS_AMENDED, RESOLUTION_ADOPTED, RESOLUTION_ADOPTED_AS_AMENDED); "
            "otherwise keep the upstream meaning as "
            "'Committee Report--Bill Not Concurred' and flag the row for review"
        ),
        "fallback_key": "Committee Report--Bill Not Concurred",
        "issue": "#44",
    },
    {
        "id": "third-reading-inverted",
        "name": "3rd Reading",
        "result": "BILL_CONCURRED",
        "upstream_means": "the second chamber concurred on third reading",
        "corrected_key": "3rd Reading Failed",
        "guard": "attached-vote-failed",
        "guard_text": (
            "apply only when the floor vote attached to the action has yes <= no "
            "(effective tally); otherwise the row is a genuine concurrence, "
            "'3rd Reading Concurred'"
        ),
        "fallback_key": "3rd Reading Concurred",
        "issue": "#44",
    },
    {
        "id": "third-reading-not-concurred-contradicted",
        "name": "3rd Reading",
        "result": "BILL_NOT_CONCURRED",
        "upstream_means": "the second chamber did not concur on third reading",
        "corrected_key": "3rd Reading Concurred",
        "guard": "floor-vote-carried-and-bill-proceeded",
        "guard_text": _CONTRADICTED_GUARD_TEXT,
        "fallback_key": "3rd Reading Failed",
        "issue": "#11",
    },
    {
        "id": "third-reading-not-passed-contradicted",
        "name": "3rd Reading",
        "result": "BILL_NOT_PASSED",
        "upstream_means": "the first chamber did not pass the bill on third reading",
        "corrected_key": "3rd Reading Passed",
        "guard": "floor-vote-carried-and-bill-proceeded",
        "guard_text": _CONTRADICTED_GUARD_TEXT,
        "fallback_key": "3rd Reading Failed",
        "issue": "#11",
    },
]


def _git_archive(tag: str, paths: list[str], dest: Path) -> None:
    tar = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", tag, *paths],
        capture_output=True, check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
        tf.extractall(dest, filter="data")


def _git_rev(ref: str) -> str:
    # Pin the length: bare --short grows with the object count, so the
    # committed oracle_commit would stop matching once the repo got big enough
    # (a full clone reached 9 characters in 2026-11; CI's clone still gave 8).
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--short=8", ref],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _oracle_commit() -> str:
    """The oracle tag's commit, or the one the committed table records.

    The tag exists only in clones that still hold it; without it the build
    can still run from ``--oracle-dir``, and the provenance keeps naming the
    commit the extracted tree came from.
    """
    try:
        return _git_rev(ORACLE_TAG)
    except subprocess.CalledProcessError:
        if not TABLE_PATH.exists():
            raise
        return json.loads(TABLE_PATH.read_text(encoding="utf-8"))["provenance"]["oracle_commit"]


def house_of(action_chamber: str | None, bill_key: str) -> str:
    """'first' when the action happened in the bill's origin chamber, else 'second'."""
    origin = "HOUSE" if bill_key.upper().startswith("H") else "SENATE"
    return "first" if (action_chamber or origin).upper() == origin else "second"


def read_actions(bills_dir: Path) -> dict[int, dict[str, Any]]:
    """id -> {key, result, house, category} for every action under bills_dir."""
    out: dict[int, dict[str, Any]] = {}
    for path in sorted(bills_dir.glob("*.json")):
        bill = json.loads(path.read_text(encoding="utf-8"))
        for a in bill.get("actions") or []:
            out[int(a["id"])] = {
                "key": clean_description(a.get("description") or ""),
                "result": a.get("result"),
                "house": house_of(a.get("chamber"), bill["key"]),
                "category": a.get("progress_category"),
            }
    return out


def join(old: dict[int, dict], new: dict[int, dict]) -> dict[str, Any]:
    """The raw join: pair -> Counter(old key), (old key, house) -> Counter(category)."""
    pairs: dict[tuple[str, str | None], Counter] = defaultdict(Counter)
    cats: dict[tuple[str, str], Counter] = defaultdict(Counter)
    unjoined = 0
    for aid, cur in new.items():
        prev = old.get(aid)
        if prev is None:
            unjoined += 1
            continue
        pairs[(cur["key"], cur["result"])][prev["key"]] += 1
    for prev in old.values():
        if prev["category"]:
            cats[(prev["key"], prev["house"])][prev["category"]] += 1
    return {"pairs": pairs, "categories": cats, "unjoined": unjoined}


def build_table(joined: dict[str, Any], actions_cfg: dict[str, Any]) -> dict[str, Any]:
    lookup = build_action_lookup(actions_cfg)
    pairs_out: dict[str, Any] = {}
    unresolved: list[str] = []
    for (name, result), counts in sorted(joined["pairs"].items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        entry: dict[str, Any] = {"name": name, "result": result, "count": sum(counts.values())}
        if len(counts) == 1:
            (key,) = counts
        else:
            res = RESOLUTIONS.get((name, result))
            if res is None:
                unresolved.append(f"{name!r} + {result!r}: {dict(counts)}")
                continue
            key, reason = res
            if key not in counts:
                unresolved.append(f"{name!r} + {result!r}: resolution {key!r} is not among {dict(counts)}")
                continue
            entry["alternatives"] = dict(sorted(counts.items(), key=lambda kv: -kv[1]))
            entry["resolution"] = reason
        if key not in lookup:
            unresolved.append(f"{name!r} + {result!r}: old key {key!r} is not in actions.json")
            continue
        entry["legacy_key"] = key
        for c in CORRECTIONS:
            if c["name"] == name and c["result"] == result:
                entry["correction"] = c["id"]
        pairs_out[pair_id(name, result)] = entry
    for (name, result), (key, reason) in sorted(MANUAL_PAIRS.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        pid = pair_id(name, result)
        if pid in pairs_out:
            unresolved.append(f"{name!r} + {result!r}: MANUAL_PAIRS entry conflicts with a pair the join produced")
            continue
        if key not in lookup:
            unresolved.append(f"{name!r} + {result!r}: manual key {key!r} is not in actions.json")
            continue
        pairs_out[pid] = {"name": name, "result": result, "count": 0, "legacy_key": key, "manual": True, "resolution": reason}
    if unresolved:
        raise SystemExit("unresolved pairs; add a RESOLUTIONS entry with a reason:\n  " + "\n  ".join(unresolved))

    cats_out: dict[str, dict[str, str]] = {}
    minorities: dict[str, dict[str, Any]] = {}
    for (key, house), counts in sorted(joined["categories"].items()):
        category, n = counts.most_common(1)[0]
        cats_out.setdefault(key, {})[house] = category
        if len(counts) > 1:
            minorities[f"{key}|{house}"] = {"taken": category, "counts": dict(counts.most_common())}
    return {"pairs": pairs_out, "categories": cats_out, "category_minorities": minorities}


def pair_id(name: str, result: str | None) -> str:
    return f"{name}|{result or ''}"


def render(table: dict[str, Any], provenance: dict[str, Any]) -> dict[str, Any]:
    return {
        "_comment": [
            "Generated by `uv run python -m pipeline.jobs.build_legacy_keys`; do not hand-edit.",
            "pairs: (new cleaned name | result) -> the actions.json key it stood for in 2025;",
            "  `alternatives` lists every old key the pair stood for when there were several,",
            "  `resolution` says why this one was taken, `correction` names a correction the",
            "  classifier applies with its guard (see `corrections`; each names its issue).",
            "categories: old key -> progress category by house ('first' = the action happened",
            "  in the bill's origin chamber), the majority in the July data; minorities are",
            "  listed under category_minorities for inspection.",
            "docs/PLAN-vocabulary-migration.md explains the design.",
        ],
        "provenance": provenance,
        "corrections": CORRECTIONS,
        "pairs": table["pairs"],
        "categories": table["categories"],
        "category_minorities": table["category_minorities"],
    }


def build(oracle_root: Path, current_root: Path) -> dict[str, Any]:
    old = read_actions(oracle_root / "bills")
    new = read_actions(current_root / "bills")
    joined = join(old, new)
    table = build_table(joined, load_actions())
    provenance = {
        "oracle": ORACLE_TAG,
        "oracle_commit": _oracle_commit(),
        "current_commit": _git_rev("HEAD"),
        "generated": datetime.now().date().isoformat(),
        "old_actions": len(old),
        "new_actions": len(new),
        "unjoined_new_actions": joined["unjoined"],
        "pairs": len(table["pairs"]),
        "ambiguous_pairs": sum(1 for p in table["pairs"].values() if "alternatives" in p),
    }
    return render(table, provenance)


def _stable_dump(obj: Any) -> str:
    return json.dumps(obj, indent=1, ensure_ascii=False) + "\n"


def _fixture_dump(bills: dict[str, Any]) -> str:
    """One bill per line, so a diff of the fixture reads bill by bill."""
    lines = [f'  {json.dumps(key)}: {json.dumps(value, separators=(",", ":"))}' for key, value in sorted(bills.items())]
    return (
        '{\n "source": ' + json.dumps(ORACLE_TAG) + ',\n "bills": {\n'
        + ",\n".join(lines) + "\n }\n}\n"
    )


def _without_volatile(doc: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(doc))
    out["provenance"].pop("generated", None)
    out["provenance"].pop("current_commit", None)
    return out


# --- oracle fixture ------------------------------------------------------------


def derive_session(data_root: Path, ordinal: int = SESSION_ORDINAL, *, plane: str = "live") -> dict[str, Any]:
    """status_key and progress per bill, derived by today's code from ``data_root``."""
    from pipeline.config import (
        load_bill_statuses, load_bill_types, load_legacy_keys, load_session_config, load_vote_thresholds,
    )
    from pipeline.db.build import _load_bill, _load_committees, _load_legislators, _load_votes
    from pipeline.derive.orchestrate import derive_bill

    root = data_root / "raw" / str(ordinal)
    config = {
        "actions": load_actions(),
        "bill_types": load_bill_types(),
        "bill_statuses": load_bill_statuses(),
        "vote_thresholds": load_vote_thresholds(),
        "legacy_keys": load_legacy_keys(),
    }
    session_cfg = load_session_config()
    roster = {leg.id: leg.party for leg in _load_legislators(root / "legislators.json") if leg.party}
    committee_names = {c.id: c.name for c in _load_committees(root / "committees.json")}
    out: dict[str, Any] = {}
    for bf in sorted((root / "bills").glob("*.json")):
        bill = _load_bill(bf)
        votes = _load_votes(root / "votes" / bf.name)
        derived = derive_bill(
            bill, votes, roster, config, session_cfg,
            committee_names=committee_names or None, now=datetime(2026, 7, 6), plane=plane,
        )
        out[bill.key] = {
            "status_key": derived.status["status_key"],
            "progress": [[p["step"], p["status"]] for p in derived.progress],
        }
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build legacy_keys.json from the July/August join.")
    ap.add_argument("--oracle-dir", type=Path, help="an extracted copy of the oracle tag (default: extract to a temp dir)")
    ap.add_argument("--current", type=Path, default=REPO_ROOT / "data" / "raw" / str(SESSION_ORDINAL))
    ap.add_argument("--check", action="store_true", help="exit 1 if the committed table would change")
    ap.add_argument("--oracle", action="store_true", help="also rewrite the July oracle fixture")
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        if args.oracle_dir is None:
            _git_archive(ORACLE_TAG, [f"data/raw/{SESSION_ORDINAL}", "data/sessions.json"], Path(tmp))
            oracle_data = Path(tmp) / "data"
        else:
            oracle_data = args.oracle_dir / "data"
        doc = build(oracle_data / "raw" / str(SESSION_ORDINAL), args.current)
        if args.check:
            current = json.loads(TABLE_PATH.read_text(encoding="utf-8")) if TABLE_PATH.exists() else {}
            if _without_volatile(current) != _without_volatile(doc):
                print("legacy_keys.json is stale; run build_legacy_keys to regenerate", file=sys.stderr)
                return 1
            print("legacy_keys.json is up to date")
            return 0
        TABLE_PATH.write_text(_stable_dump(doc), encoding="utf-8")
        p = doc["provenance"]
        print(f"wrote {TABLE_PATH.relative_to(REPO_ROOT)}: {p['pairs']} pairs ({p['ambiguous_pairs']} resolved), "
              f"{len(doc['categories'])} keyed categories, {len(doc['category_minorities'])} minorities, "
              f"{p['unjoined_new_actions']} unjoined actions")
        if args.oracle:
            fixture = derive_session(oracle_data)
            ORACLE_FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
            ORACLE_FIXTURE_PATH.write_text(_fixture_dump(fixture), encoding="utf-8")
            print(f"wrote {ORACLE_FIXTURE_PATH.relative_to(REPO_ROOT)}: {len(fixture)} bills")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
