"""Tests for the procedure config files ported from MTFP's procedure.js.

Covers actions.json, bill_statuses.json, bill_types.json, vote_thresholds.json
and their loaders in ``pipeline.config``.
"""

from collections import Counter

from pipeline.config import (
    load_actions,
    load_bill_statuses,
    load_bill_types,
    load_vote_thresholds,
)

# The JS source itself contains this key twice (once with flags among the
# "major" actions, once bare among the minor "Committee Report" entries).
# MTFP resolves lookups with Array.find (first match wins), so the second
# entry is dead but harmless. We preserve it verbatim per the
# mechanical-extraction rule and allow exactly this known duplicate.
KNOWN_DUPLICATE_ACTION_KEYS = {"Committee Report--Bill Passed"}


# --- actions.json -----------------------------------------------------------


def test_actions_count_is_208():
    assert len(load_actions()["actions"]) == 208


def test_every_action_has_a_nonempty_string_key():
    for action in load_actions()["actions"]:
        assert isinstance(action["key"], str)
        assert action["key"].strip() != ""


def test_action_keys_unique_except_known_source_duplicate():
    counts = Counter(a["key"] for a in load_actions()["actions"])
    duplicates = {key for key, n in counts.items() if n > 1}
    assert duplicates == KNOWN_DUPLICATE_ACTION_KEYS


def test_action_non_key_fields_are_boolean_flags():
    for action in load_actions()["actions"]:
        for field, value in action.items():
            if field != "key":
                assert value is True, (action["key"], field, value)


def test_actions_spot_sample_matches_js_source():
    by_key = {}
    for action in load_actions()["actions"]:
        by_key.setdefault(action["key"], action)  # first match wins, as in JS

    assert by_key["Reconsidered Previous Action; Remains in Committee"] == {
        "key": "Reconsidered Previous Action; Remains in Committee",
        "isMajor": True,
        "committeeAction": True,
        "secondChamberAction": True,
    }
    assert by_key["Returned with Governor's Line-item Veto"] == {
        "key": "Returned with Governor's Line-item Veto",
        "isMajor": True,
        "isHighlight": True,
        "governorAction": True,
        "lineItemVetoed": True,
    }
    assert by_key["Fiscal Impact Unchanged"] == {"key": "Fiscal Impact Unchanged"}


# --- bill_statuses.json -----------------------------------------------------


def test_bill_statuses_count_is_23():
    assert len(load_bill_statuses()["statuses"]) == 23


def test_bill_statuses_have_required_fields_and_unique_keys():
    statuses = load_bill_statuses()["statuses"]
    keys = [s["key"] for s in statuses]
    assert len(set(keys)) == len(keys)
    for status in statuses:
        for field in ("key", "step", "label", "status", "statusAtSessionEnd"):
            assert field in status, (status.get("key"), field)


def test_bill_statuses_spot_sample_matches_js_source():
    by_key = {s["key"]: s for s in load_bill_statuses()["statuses"]}
    # Note the odd "Governor 's" spacing: verbatim from the source feed/JS.
    assert by_key["In Process to Attempt Override of Governor 's Veto"] == {
        "key": "In Process to Attempt Override of Governor 's Veto",
        "step": "Governor",
        "label": "Veto override attempt",
        "status": "live",
        "statusAtSessionEnd": "pending, passed legislature",
    }
    assert by_key["Became Law"] == {
        "key": "Became Law",
        "label": "",
        "step": "Passed",
        "status": "became-law",
        "statusAtSessionEnd": "became law",
    }


# --- bill_types.json --------------------------------------------------------


def test_bill_types_every_entry_has_key_rule_steps():
    for bill_type in load_bill_types()["bill_types"]:
        assert isinstance(bill_type["key"], str) and bill_type["key"]
        assert bill_type["rule"]["kind"] in {"subject", "key_in", "prefix"}
        assert "value" in bill_type["rule"]
        assert isinstance(bill_type["steps"], list) and bill_type["steps"]


def test_bill_types_steps_use_a_consistent_nonempty_vocabulary():
    step_vocabulary = set()
    for bill_type in load_bill_types()["bill_types"]:
        for step in bill_type["steps"]:
            assert isinstance(step, str) and step.strip() != ""
            step_vocabulary.add(step)
    assert step_vocabulary == {
        "introduced",
        "first committee",
        "first chamber",
        "second chamber",
        "reconciliation",
        "governor",
    }


def test_bill_types_rule_kinds_and_value_shapes():
    for bill_type in load_bill_types()["bill_types"]:
        kind = bill_type["rule"]["kind"]
        value = bill_type["rule"]["value"]
        if kind == "subject":
            assert isinstance(value, str)
        elif kind == "key_in":
            assert isinstance(value, list)
            assert all(isinstance(v, str) for v in value)
        elif kind == "prefix":
            # prefix values may be a single string or a list of strings
            # (matches if the bill key starts with ANY listed prefix + space).
            assert isinstance(value, (str, list))
            if isinstance(value, list):
                assert all(isinstance(v, str) for v in value)


def test_bill_types_order_and_rules_match_js_source():
    bill_types = load_bill_types()["bill_types"]
    assert [b["key"] for b in bill_types] == [
        "constitutional amendment",
        "referendum",
        "revenue resolution",
        "study resolution",
        "house resolution",
        "senate resolution",
        "joint resolution",
        "budget bill",
        "house bill",
        "senate bill",
    ]
    by_key = {b["key"]: b for b in bill_types}
    # single-string prefix form
    assert by_key["house bill"]["rule"] == {"kind": "prefix", "value": "HB"}
    # list-of-strings prefix form (JS: HJ || SJ disjunction)
    assert by_key["joint resolution"]["rule"] == {
        "kind": "prefix",
        "value": ["HJ", "SJ"],
    }
    assert by_key["budget bill"]["rule"]["kind"] == "key_in"
    assert by_key["budget bill"]["rule"]["value"] == [
        f"HB {n}" for n in range(1, 16)
    ]
    assert by_key["constitutional amendment"]["rule"] == {
        "kind": "subject",
        "value": "Constitutional Amendment Proposals",
    }
    # resolutions stop at first chamber; bills run through governor
    assert by_key["house resolution"]["steps"] == [
        "introduced",
        "first committee",
        "first chamber",
    ]
    assert by_key["senate bill"]["steps"] == [
        "introduced",
        "first committee",
        "first chamber",
        "second chamber",
        "reconciliation",
        "governor",
    ]


# --- vote_thresholds.json ---------------------------------------------------


def test_vote_thresholds_match_js_source():
    config = load_vote_thresholds()
    assert config["threshold_mapping"] == {
        "TWO_THIRDS_LEGISLATURE": "2/3 of Entire Legislature",
        "THREE_FOURTHS": "3/4 of Each House",
        "TWO_THIRDS": "2/3 of Each House",
        "SIMPLE": "Simple",
        "THREE_FIFTHS": "Three-Fifths",
    }
    assert config["thresholds"] == [
        "2/3 of Entire Legislature",
        "3/4 of Each House",
        "2/3 of Each House",
        "Simple",
        "Three-Fifths",
    ]
    # every mapped threshold appears in the thresholds list
    assert set(config["threshold_mapping"].values()) == set(config["thresholds"])


# --- loaders ----------------------------------------------------------------


def test_loaders_return_parsed_structures_and_are_cwd_independent(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    assert isinstance(load_actions()["actions"], list)
    assert isinstance(load_bill_statuses()["statuses"], list)
    assert isinstance(load_bill_types()["bill_types"], list)
    assert isinstance(load_vote_thresholds()["threshold_mapping"], dict)


def test_extracted_configs_carry_source_provenance():
    for config in (load_actions(), load_bill_statuses(), load_vote_thresholds()):
        assert (
            config["source"]
            == "mtfreepress/capitol-tracker-2025 process/config/procedure.js"
        )
        assert config["extracted"]
