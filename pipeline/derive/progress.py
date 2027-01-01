"""Derive bill type, step-by-step progress, and status from classified actions.

Faithful Python port of MTFP capitol-tracker-2025 ``process/models/Bill.js``
(``getType`` / ``getProgress`` / ``getStatus``).

KNOWN BUG FIXED (per task brief): in ``getProgress`` the ``'first chamber'``
step's fallback branch -- reached when there are no floor actions yet but
subsequent-committee actions exist -- set ``hasPassedACommittee = true`` where
it should set ``hasPassedFirstChamber = true`` (a copy-paste bug from the
committee branch). We port the INTENDED behavior (``hasPassedFirstChamber``) so
a bill that advanced through a subsequent committee correctly unlocks the
second-chamber step. See ``tests/test_derive_progress.py`` for the pinned
scenario.

DEPARTURE FROM MTFP: the session-end "Died in Process" row is flagged as a
first-chamber floor action, and MTFP let it decide the first-chamber step. The
originating chamber records that row wherever a bill died, so a bill the House
passed and the Senate voted down read "Failed in House". Here a final passage
the bill left the chamber after still decides the step
(``_last_floor_action``), and a bill that died between the chambers is blocked
at reconciliation. 91 bills of the 2025 session differ from MTFP's output for
this reason; they are listed in
``tests/fixtures/oracle/expected_differences.json``. Derived status is
unaffected.

Other porting decisions (see also votes.py / classify_actions.py docstrings):

* MTFP's raw ``possession`` is substituted by canonical ``chamber`` (in
  ``classify_actions.determine_bill_holder``).
* Committees are grouped by ``committee_id`` (we lack committee *names*); the
  approps-subcommittee exclusion is applied only when a ``committee_names`` map
  is supplied (it is for budget bills; harmless otherwise).
* ``now`` (used for the post-session retroactive blocking) is injectable for
  tests; it defaults to ``datetime.now()``. The session end date is read from
  session config -- never hardcoded.
* The blast-failed branch inside the first-committee step is DEAD CODE in MTFP
  (the blast action lacks the ``committeeAction`` flag, so it can never appear
  in ``committeeActionsInFirstChamber``). We port it faithfully; it never fires.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

from pipeline.derive.classify_actions import ClassifiedAction
from pipeline.derive.votes import BLAST_MOTION_KEY, DerivedVote
from pipeline.normalize.schema import CanonicalBill

# Joint appropriations subcommittees -- excluded from first-committee detection
# so HB 2's multi-subcommittee process doesn't confuse the "first committee".
_JOINT_APPROPS_NAMES = {
    "Joint Appropriations Section A — General Government",
    "Joint Appropriations Section B — Health and Human Services",
    "Joint Appropriations Section E — Education",
    "Joint Appropriations Section C — Natural Resources and Transportation",
    "Joint Appropriations Section D — Judicial Branch, Law Enforcement, and Justice",
}


def _capitalize(chamber: str) -> str:
    return chamber[:1].upper() + chamber[1:]


# --- Bill type -----------------------------------------------------------


def bill_type_for(bill: CanonicalBill, config: dict[str, Any]) -> str:
    """First-match over ``bill_types.json`` rules; returns the type key.

    Rule kinds: ``subject`` (bill.subjects contains value), ``key_in`` (bill.key
    in value list), ``prefix`` (bill.key starts with value + space; value may be
    a single string or a list of strings, matching if ANY prefix matches).
    """
    key = bill.key
    for entry in config["bill_types"]:
        rule = entry["rule"]
        kind = rule["kind"]
        value = rule["value"]
        if kind == "subject":
            if value in bill.subjects:
                return entry["key"]
        elif kind == "key_in":
            if key in value:
                return entry["key"]
        elif kind == "prefix":
            prefixes = [value] if isinstance(value, str) else value
            if any(key.startswith(f"{p} ") for p in prefixes):
                return entry["key"]
        else:
            raise ValueError(f"Unknown bill_types rule kind {kind!r}")
    raise ValueError(f"Unhandled bill type for {key!r}")


def _steps_for_type(bill_type: str, config: dict[str, Any]) -> list[str]:
    for entry in config["bill_types"]:
        if entry["key"] == bill_type:
            return entry["steps"]
    raise ValueError(f'Unhandled bill type "{bill_type}"')


# --- Progress ------------------------------------------------------------


def _session_end_date(session_cfg: dict[str, Any], session_ordinal: int) -> datetime:
    entry = session_cfg.get("sessions", {}).get(str(session_ordinal)) or {}
    end = entry.get("endDate")
    if not end:
        raise ValueError(f"session {session_ordinal} config has no endDate")
    return datetime.strptime(end, "%Y-%m-%d")


def _house_blast_threshold(session_cfg: dict[str, Any], session_ordinal: int) -> int:
    entry = session_cfg.get("sessions", {}).get(str(session_ordinal)) or {}
    t = entry.get("houseBlastThreshold")
    if t is None:
        raise ValueError(f"session {session_ordinal} config has no houseBlastThreshold")
    return int(t)


def _last_floor_action(
    floor_actions: list[ClassifiedAction],
    actions: list[ClassifiedAction],
    second_chamber: str,
) -> ClassifiedAction:
    """The floor action that decides the first-chamber step.

    Normally the last one. The exception is the session-end marker ("Died in
    Process", flagged ``ultimatelyFailed``): the originating chamber records it
    on its own bills wherever they died, so it can follow a final passage in
    that chamber by months. It says the bill is dead, not that this chamber
    voted it down.

    The passage decides the step when both hold: it is the last floor action
    before the marker, and the bill left for the other chamber after it. Either
    sign of leaving counts, because the record sometimes has only one: a
    transmittal row, or a later action held by the other chamber. The later
    steps then show where the bill stopped. Otherwise the bill
    did stop in this chamber and the marker decides, as MTFP had it. That
    covers a bill still at a preliminary vote, and one that came back amended
    and fell short on its last vote here.
    """
    last = floor_actions[-1]
    if not last.flag("ultimatelyFailed"):
        return last
    before = [a for a in floor_actions if not a.flag("ultimatelyFailed")]
    if not before or not before[-1].flag("finalPassage"):
        return last
    passage_at = next(i for i, a in enumerate(actions) if a is before[-1])
    transmittal = f"Transmitted to {_capitalize(second_chamber)}"
    if any(
        a.key == transmittal or a.bill_holder == second_chamber
        for a in actions[passage_at + 1 :]
    ):
        return before[-1]
    return last


def derive_progress(
    bill: CanonicalBill,
    classified_actions: list[ClassifiedAction],
    derived_votes: Iterable[DerivedVote],
    session_cfg: dict[str, Any],
    bill_types_config: dict[str, Any],
    *,
    committee_names: dict[int, str] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Port of Bill.getProgress. Returns a list of per-step dicts.

    Each dict is ``{step, status, status_label, status_date}`` with status in
    ``current | future | passed | blocked | skipped``.
    """
    now = now or datetime.now()
    committee_names = committee_names or {}
    session_end = _session_end_date(session_cfg, bill.session_ordinal)
    blast_threshold = _house_blast_threshold(session_cfg, bill.session_ordinal)

    first_chamber = "house" if bill.key.startswith("H") else "senate"
    second_chamber = "senate" if first_chamber == "house" else "house"

    votes_by_action_id: dict[Any, DerivedVote] = {
        dv.action_id: dv for dv in derived_votes if dv.action_id is not None
    }

    actions = classified_actions

    def with_flag(seq: list[ClassifiedAction], flag: str) -> list[ClassifiedAction]:
        return [a for a in seq if a.flag(flag)]

    def has_flag(seq: list[ClassifiedAction], flag: str) -> bool:
        return any(a.flag(flag) for a in seq)

    def first_with_flag(seq: list[ClassifiedAction], flag: str):
        for a in seq:
            if a.flag(flag):
                return a
        return None

    def motion_passed(a: ClassifiedAction) -> bool | None:
        """Whether the action's associated vote passed (both planes)."""
        dv = votes_by_action_id.get(a.action.id)
        if dv is not None:
            return dv.passed
        # Archive-plane fallback: per-action tally.
        if a.action.vote_yes is not None:
            yes = a.action.vote_yes
            no = a.action.vote_no or 0
            if a.key == BLAST_MOTION_KEY and a.bill_holder == "house":
                return yes >= blast_threshold
            return yes > no
        return None

    def has_vote(a: ClassifiedAction) -> bool:
        return a.action.id in votes_by_action_id or a.action.vote_yes is not None

    first_chamber_actions = [a for a in actions if a.bill_holder == first_chamber]
    second_chamber_actions = [a for a in actions if a.bill_holder == second_chamber]
    has_reached_governor = len(with_flag(actions, "transmittedToGovernor")) > 0

    committee_actions_first_chamber = with_flag(first_chamber_actions, "committeeAction")

    # Distinct committees (by id), in appearance order, minus approps subcommittees.
    first_chamber_committees: list[int | None] = []
    for a in committee_actions_first_chamber:
        cid = a.committee_id
        if committee_names.get(cid) in _JOINT_APPROPS_NAMES:
            continue
        if cid not in first_chamber_committees:
            first_chamber_committees.append(cid)

    first_committee_id = (
        first_chamber_committees[0] if first_chamber_committees else object()
    )
    subsequent_committee_ids = set(first_chamber_committees[1:])

    committee_actions_first_committee = [
        a for a in committee_actions_first_chamber if a.committee_id == first_committee_id
    ]
    committee_actions_subsequent = [
        a
        for a in committee_actions_first_chamber
        if a.committee_id in subsequent_committee_ids
    ]

    steps = _steps_for_type(bill_type_for(bill, bill_types_config), bill_types_config)

    has_been_introduced = False
    has_passed_a_committee = False
    has_passed_first_chamber = False
    has_passed_second_chamber = False
    reconciliation_necessary = False
    reconciliation_complete = False

    progression: list[dict[str, Any]] = []

    for step in steps:
        if step == "introduced":
            introduced = first_with_flag(actions, "introduction")
            has_been_introduced = introduced is not None
            progression.append(
                {
                    "step": step,
                    "status": "passed" if has_been_introduced else "future",
                    "status_label": "Introduced" if has_been_introduced else "Not introduced",
                    "status_date": introduced.date if has_been_introduced else None,
                }
            )

        elif step == "first committee":
            status, label, date = "future", None, None
            if not has_been_introduced:
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                continue
            status, label = "current", "Pending"

            # Dead code in MTFP (blast action lacks committeeAction flag); ported.
            failed_blast = next(
                (
                    a
                    for a in committee_actions_first_chamber
                    if a.key == BLAST_MOTION_KEY and has_vote(a) and motion_passed(a) is False
                ),
                None,
            )
            if failed_blast is not None:
                progression.append(
                    {"step": step, "status": "blocked", "status_label": "Blast motion failed", "status_date": failed_blast.date}
                )
                continue

            # No committee action, or every committee action was an approps
            # subcommittee (so no identifiable first committee) -> stay Pending.
            # (Defensive: MTFP would throw on an empty first-committee slice.)
            if len(committee_actions_first_chamber) == 0 or not committee_actions_first_committee:
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                continue

            last = committee_actions_first_committee[-1]
            if last.flag("failed"):
                status, label = "blocked", "Voted down"
            if last.flag("missedDeadline"):
                status, label = "blocked", "Missed deadline"
            if last.flag("tabled"):
                status, label = "blocked", "Tabled"
            if last.flag("withdrawn"):
                status, label = "blocked", "Withdrawn"
            if last.flag("advanced"):
                status, label = "passed", "Advanced"
                has_passed_a_committee = True
            if last.flag("blasted"):
                status, label = "passed", "Blasted to floor"
                has_passed_a_committee = True
            date = last.date
            progression.append({"step": step, "status": status, "status_label": label, "status_date": date})

        elif step == "first chamber":
            status, label, date = "future", None, None
            if not has_passed_a_committee:
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                continue
            status, label = "current", "Pending"

            floor_actions = with_flag(first_chamber_actions, "firstChamberFloorAction")
            if len(floor_actions) == 0:
                if len(committee_actions_subsequent) == 0:
                    progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                    continue
                last = committee_actions_subsequent[-1]
                if last.flag("failed"):
                    status, label = "blocked", "Voted down"
                if last.flag("missedDeadline"):
                    status, label = "blocked", "Missed deadline"
                if last.flag("tabled"):
                    status, label = "blocked", "Tabled"
                if last.flag("withdrawn"):
                    status, label = "blocked", "Withdrawn"
                if last.flag("advanced"):
                    status, label = "passed", "Advanced"
                    has_passed_first_chamber = True  # BUG FIX (was hasPassedACommittee)
                if last.flag("blasted"):
                    status, label = "passed", "Blasted to floor"
                    has_passed_first_chamber = True  # BUG FIX (was hasPassedACommittee)
                date = last.date
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
            else:
                last = _last_floor_action(floor_actions, actions, second_chamber)
                if last.flag("failed"):
                    status, label = "blocked", "Voted down"
                if last.flag("preliminaryPassage"):
                    status, label = "current", "Passed preliminary floor vote"
                if last.flag("finalPassage"):
                    status, label = "passed", f"Passed {_capitalize(first_chamber)}"
                    has_passed_first_chamber = True
                date = last.date
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})

        elif step == "second chamber":
            status, label, date = "future", None, None
            if not has_passed_first_chamber:
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                continue
            status, label = "current", "Pending"

            second_actions = with_flag(second_chamber_actions, "secondChamberAction")
            if len(second_actions) == 0:
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                continue
            last = second_actions[-1]
            if last.flag("failed"):
                status, label = "blocked", "Voted down"
            if last.flag("preliminaryPassage"):
                status, label = "current", "Passed preliminary vote"
            if last.flag("finalPassage"):
                status, label = "passed", f"Passed {_capitalize(second_chamber)}"
                has_passed_second_chamber = True
            if last.flag("finalPassage") and has_flag(second_chamber_actions, "amended"):
                # Only real reconciliation if an explicit "Returned ... with
                # Amendments" action exists (MTFP HB-337 fix).
                needs = any(
                    a.action.description
                    and (
                        "Returned to House with Amendments" in a.action.description
                        or "Returned to Senate with Amendments" in a.action.description
                    )
                    for a in actions
                )
                reconciliation_necessary = needs
            date = last.date
            progression.append({"step": step, "status": status, "status_label": label, "status_date": date})

        elif step == "reconciliation":
            status, label, date = "skipped", None, None
            if not reconciliation_necessary:
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                continue
            status, label = "current", "Pending"
            recon_actions = with_flag(actions, "reconciliationAction")
            if len(recon_actions) == 0:
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                continue
            last = recon_actions[-1]
            if last.flag("advanced"):
                status, label = "passed", "Reconciled"
                reconciliation_complete = True
            date = last.date
            progression.append({"step": step, "status": status, "status_label": label, "status_date": date})

        elif step == "governor":
            status, label, date = "future", None, None
            if not has_reached_governor and (
                not has_passed_second_chamber
                or (reconciliation_necessary and not reconciliation_complete)
            ):
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                continue
            status, label = "current", "Pending"

            governor_actions = with_flag(actions, "governorAction")
            became_law = has_flag(actions, "ultimatelyPassed")
            if len(governor_actions) == 0 and not became_law:
                progression.append({"step": step, "status": status, "status_label": label, "status_date": date})
                continue
            if len(governor_actions) == 0 and became_law:
                progression.append(
                    {"step": step, "status": "passed", "status_label": "Became law unsigned", "status_date": date}
                )
                continue

            last = governor_actions[-1]
            house_overrode = has_flag(governor_actions, "vetoOverriddenHouse")
            senate_overrode = has_flag(governor_actions, "vetoOverriddenSenate")
            legislature_overrode = has_flag(governor_actions, "vetoOverridden")
            if last.flag("lineItemVetoed"):
                if now > session_end:
                    status, label = "passed", "Became law with line-item vetoes"
                else:
                    label = "Line-item veto: awaiting legislative action"
            if last.flag("signed"):
                status, label = "passed", "Signed"
            if last.flag("vetoed"):
                status, label = "blocked", "Vetoed"
            if last.flag("amendmentSuggested"):
                label = "Amendment suggested"
            if last.flag("vetoOverridePending") or (
                (house_overrode or senate_overrode) and not last.flag("vetoOverrideFailed")
            ):
                status, label = "blocked", "Veto Override Pending"
            if legislature_overrode or last.flag("vetoOverridden") or (house_overrode and senate_overrode):
                status, label = "passed", "Veto Overridden"
            date = last.date
            progression.append({"step": step, "status": status, "status_label": label, "status_date": date})

    # --- Post-session retroactive blocking ------------------------------
    bill_ultimately_passed = has_flag(actions, "ultimatelyPassed")

    def idx_of(step_name: str) -> int:
        for i, s in enumerate(progression):
            if s["step"] == step_name:
                return i
        return -1

    if now > session_end:
        committee_idx = idx_of("first committee")
        committee_step_was_blast = False
        if committee_idx != -1:
            committee_step = progression[committee_idx]
            last_committee = (
                committee_actions_first_committee[-1]
                if committee_actions_first_committee
                else None
            )
            if (
                last_committee is not None
                and last_committee.key == "Taken from Table in Committee"
                and (not has_vote(last_committee) or motion_passed(last_committee) is False)
            ):
                committee_step["status"] = "blocked"
                committee_step["status_label"] = "Blast motion not taken up"
                committee_step_was_blast = True

        # Cascade: once a step is blocked, everything after it is 'future'.
        blocked_found = False
        for s in progression:
            if blocked_found:
                s["status"] = "future"
                s["status_label"] = None
                s["status_date"] = None
            if s["status"] == "blocked":
                blocked_found = True

        first_committee_idx = idx_of("first committee")
        if (
            first_committee_idx != -1
            and progression[first_committee_idx]["status"] == "current"
            and not bill_ultimately_passed
        ):
            progression[first_committee_idx]["status"] = "blocked"
            progression[first_committee_idx]["status_label"] = "No committee action before deadline"

        first_chamber_idx = next(
            (
                i
                for i, s in enumerate(progression)
                if s["step"] == "first chamber" and s["status"] in ("current", "future")
            ),
            -1,
        )
        any_blocked_before_first = any(
            s["status"] == "blocked" for s in progression[:first_chamber_idx]
        ) if first_chamber_idx != -1 else False
        committee_passed = (
            first_committee_idx != -1 and progression[first_committee_idx]["status"] == "passed"
        )
        if (
            first_chamber_idx != -1
            and not any_blocked_before_first
            and committee_passed
            and not bill_ultimately_passed
        ):
            progression[first_chamber_idx]["status"] = "blocked"
            progression[first_chamber_idx]["status_label"] = f"Failed in {_capitalize(first_chamber)}"

        second_chamber_idx = next(
            (
                i
                for i, s in enumerate(progression)
                if s["step"] == "second chamber" and s["status"] in ("current", "future")
            ),
            -1,
        )
        any_blocked_before_second = any(
            s["status"] == "blocked" for s in progression[:second_chamber_idx]
        ) if second_chamber_idx != -1 else False
        has_transmitted_to_second = any(
            a.key == f"Transmitted to {_capitalize(second_chamber)}" for a in actions
        )
        if (
            second_chamber_idx != -1
            and not any_blocked_before_second
            and has_transmitted_to_second
        ):
            second_name = "Senate" if first_chamber == "house" else "House"
            progression[second_chamber_idx]["status"] = "blocked"
            progression[second_chamber_idx]["status_label"] = f"Failed in {second_name}"

        reconciliation_idx = idx_of("reconciliation")
        # A bill that died between the chambers without a "Returned ... with
        # Amendments" row never had reconciliation marked necessary, so the
        # step reads skipped and the governor step is left pending on a dead
        # bill. Reconciliation actions with no agreement are the evidence.
        recon_actions_all = with_flag(actions, "reconciliationAction")
        if (
            reconciliation_idx != -1
            and progression[reconciliation_idx]["status"] == "skipped"
            and recon_actions_all
            and has_flag(actions, "ultimatelyFailed")
            and not has_reached_governor
            and not bill_ultimately_passed
            and not any(s["status"] == "blocked" for s in progression)
        ):
            progression[reconciliation_idx]["status"] = "blocked"
            progression[reconciliation_idx]["status_label"] = "No agreement between chambers"
            progression[reconciliation_idx]["status_date"] = recon_actions_all[-1].date
            for s in progression[reconciliation_idx + 1 :]:
                s["status"], s["status_label"], s["status_date"] = "future", None, None
        if (
            reconciliation_idx != -1
            and has_reached_governor
            and progression[reconciliation_idx]["status"] != "passed"
        ):
            progression[reconciliation_idx]["status"] = "skipped"
            progression[reconciliation_idx]["status_label"] = "Not required"
        any_blocked_before_recon = any(
            s["status"] == "blocked" for s in progression[:reconciliation_idx]
        ) if reconciliation_idx != -1 else False
        if (
            reconciliation_idx != -1
            and not any_blocked_before_recon
            and progression[reconciliation_idx]["status"] != "skipped"
            and progression[reconciliation_idx]["status"] != "passed"
        ):
            progression[reconciliation_idx]["status"] = "blocked"
            progression[reconciliation_idx]["status_label"] = "No agreement between chambers"

    # --- Final: reaching governor / ultimate passage forces chambers passed ---
    first_chamber_idx = idx_of("first chamber")
    second_chamber_idx = idx_of("second chamber")
    reconciliation_idx = idx_of("reconciliation")
    if (has_reached_governor or bill_ultimately_passed) and first_chamber_idx != -1:
        progression[first_chamber_idx]["status"] = "passed"
        progression[first_chamber_idx]["status_label"] = f"Passed {_capitalize(first_chamber)}"
    if (has_reached_governor or bill_ultimately_passed) and second_chamber_idx != -1:
        progression[second_chamber_idx]["status"] = "passed"
        progression[second_chamber_idx]["status_label"] = f"Passed {_capitalize(second_chamber)}"
    if (has_reached_governor or bill_ultimately_passed) and reconciliation_idx != -1:
        progression[reconciliation_idx]["status"] = "skipped"
        progression[reconciliation_idx]["status_label"] = "Not required"

    return progression


# --- Status --------------------------------------------------------------


def derive_status(
    bill: CanonicalBill,
    classified_actions: list[ClassifiedAction],
    session_cfg: dict[str, Any],
    bill_statuses_config: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Port of Bill.getStatus over our canonical data.

    MTFP keyed off a curated bill-level ``billStatus`` string from the LAWS feed.
    Our classified actions instead carry a resolved ``progress_category`` on
    every action (the legacy table's value for the resolved key and house on
    the live plane, the archive API's own value on the archive plane), and
    those values are exactly the ``bill_statuses.json`` keys. We therefore
    take the current status from the LAST action (chronologically) whose
    category matches a known status -- walking back over trailing actions
    whose category is null (e.g. "Chapter Number Assigned", "Printed - New
    Version Available"). MTFP's MANUAL_SIGNINGS / MANUAL_VETOS overrides
    (workarounds for stale *live* LAWS data) are intentionally omitted.
    """
    lookup = {s["key"]: s for s in bill_statuses_config["statuses"]}
    matched = None
    for ca in reversed(classified_actions):
        cat = ca.progress_category
        if cat and cat in lookup:
            matched = lookup[cat]
            break

    if matched is None:
        return {
            "status_key": None,
            "label": None,
            "status": None,
            "status_at_session_end": None,
        }

    return {
        "status_key": matched["key"],
        "label": matched.get("label"),
        "status": matched.get("status"),
        "status_at_session_end": matched.get("statusAtSessionEnd"),
    }
