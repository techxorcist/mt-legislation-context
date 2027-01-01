"""Typed change events recorded during live scrapes.

A changelog entry answers "what changed about this bill since we last saw it?".
``diff_bill`` is a pure function comparing the previously committed snapshot of a
bill against the freshly normalized one; it emits a list of :class:`ChangeEntry`.
``append_entries`` writes them to ``data/changelog/<ordinal>.jsonl`` (append-only
committed data). ``pipeline/db/build.py`` loads that JSONL into the ``changelog``
table; it never re-diffs.

Design notes:

* Identity keys are compared as strings so live (int) and archive (str) ids, and
  dict-vs-model inputs, all line up. ``old_*`` inputs are raw JSON (dicts, read
  from disk before overwrite); ``new_*`` inputs are canonical models.
* Votes are keyed by ``(id, source)`` because vote ids collide across the
  floor/committee namespaces (same key discipline as the DB).
* ``bill_introduced`` fires ONLY when ``old_bill_json is None`` (a bill file that
  did not previously exist). The first scrape after this feature ships therefore
  emits genuine diffs for already-committed bills, never a flood of introductions.
  Its ``detail`` carries the bill's ``lc_identifier``, which is how an LC draft
  is followed across introduction (the LC leaves ``drafts.json`` the same run).
* Draft events (``draft_*``) are keyed by the LC identifier in ``bill_key``
  ("LC0003") and come from :func:`diff_drafts`, which emits nothing when there
  was no previous ``drafts.json`` -- the same no-flood rule, for the first
  scrape after drafts started being recorded.
* A pre-session's drafting history is not lost to that rule: each draft
  carries its whole upstream status list, so :func:`seed_draft_history`
  replays it once per session as ``draft_requested`` / ``draft_status_changed``
  entries stamped with the upstream time (``detail.seeded`` true), leaving
  out statuses a diff already logged. Diffed entries keep the scrape start
  time as ``ts`` -- at or after the ``upstream_checked_at`` of any earlier
  scrape, which is the cursor a polling client needs -- and carry the
  upstream time in ``detail.status_date``.
* A diff against the previous snapshot loses for good whatever one run
  misses: the status is in the snapshot from then on, so no later diff sees
  it as new. :func:`reconcile_draft_statuses` therefore runs after the diff
  on every scrape and compares each draft's status list with the changelog
  itself, reporting any dated status no logged event accounts for
  (``detail.backfilled`` true, ``ts`` the scrape time like any diffed entry).
* Upstream timestamps are naive Montana local time (drafting statuses cluster
  07:00-15:00 in them, and a change stamped 06:32 was absent from a scrape at
  12:18 UTC the same day). :func:`upstream_to_utc` converts them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from pipeline.derive.votes import effective_tally
from pipeline.normalize.schema import (
    CanonicalAction,
    CanonicalBill,
    CanonicalDraft,
    CanonicalHearing,
    CanonicalVote,
)

CHANGE_TYPES = (
    "bill_introduced",
    "action_added",
    "vote_recorded",
    "status_changed",
    "text_version_added",
    "hearing_scheduled",
    "draft_requested",
    "draft_status_changed",
    "draft_title_changed",
    "draft_subjects_changed",
    "draft_drafter_changed",
    "draft_removed",
)

# The Legislature's API stamps times in Montana local time without an offset.
UPSTREAM_TZ = ZoneInfo("America/Denver")


def upstream_to_utc(value: datetime | str | None) -> str | None:
    """An upstream timestamp (naive Montana local) as a UTC ISO string."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UPSTREAM_TZ)
    return value.astimezone(timezone.utc).isoformat()


@dataclass
class ChangeEntry:
    """One typed change event about a bill."""

    ts: str
    session_ordinal: int
    bill_key: str
    change_type: str
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_json_dict(self) -> dict[str, Any]:
        """JSON-safe dict with a stable key order (via sort_keys at dump time)."""
        return {
            "ts": self.ts,
            "session_ordinal": self.session_ordinal,
            "bill_key": self.bill_key,
            "change_type": self.change_type,
            "summary": self.summary,
            "detail": self.detail,
        }


def status_name(label: str | None, status_key: str | None) -> str:
    """The short label for a summary, or the status key when MTFP left the
    label empty (Probably Dead, Became Law), or ``None`` for no status."""
    return label or status_key or "None"


def _get(obj: Any, name: str) -> Any:
    """Read ``name`` from a dict OR an object attribute (uniform old/new access)."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _action_id(action: Any) -> str:
    return str(_get(action, "id"))


def _vote_key(vote: Any) -> tuple[str, str]:
    return (str(_get(vote, "id")), str(_get(vote, "source")))


def _hearing_id(hearing: Any) -> str:
    return str(_get(hearing, "id"))


def _tally(vote: Any) -> tuple[int, int]:
    """Count effective yes/no ballots on a vote (for the vote_recorded summary),
    with the same variant rules as pipeline.derive.votes."""
    return effective_tally(_get(ballot, "vote") for ballot in _get(vote, "ballots") or [])


def number_reassigned(old_bill_json: dict | None, new_bill: CanonicalBill) -> bool:
    """True when a bill number we already hold now names a different bill."""
    old_id = (old_bill_json or {}).get("api_bill_id")
    return old_id is not None and old_id != new_bill.api_bill_id


def diff_bill(
    old_bill_json: dict | None,
    new_bill: CanonicalBill,
    old_votes: Iterable[Any],
    new_votes: Iterable[CanonicalVote],
    old_hearings: Iterable[Any],
    new_hearings: Iterable[CanonicalHearing],
    derived_status_old: dict | None,
    derived_status_new: dict | None,
    *,
    ts: str,
) -> list[ChangeEntry]:
    """Compare a bill's previous snapshot to its new state; return change events.

    Emits, in a stable order:

    * ``bill_introduced`` -- when ``old_bill_json is None``, or when the number
      now belongs to a different bill (its ``api_bill_id`` changed: the
      Legislature moved the number to another LC). The latter carries
      ``detail.previous_lc_identifier``;
    * ``action_added`` -- one per action id present in ``new_bill`` but not before;
    * ``vote_recorded`` -- one per new ``(vote id, source)``;
    * ``status_changed`` -- when the derived status key changed;
    * ``hearing_scheduled`` -- one per new hearing id.

    ``ts`` (scrape time, ISO string) stamps every entry.
    """
    session_ordinal = new_bill.session_ordinal
    bill_key = new_bill.key
    entries: list[ChangeEntry] = []

    def entry(change_type: str, summary: str, detail: dict[str, Any]) -> ChangeEntry:
        return ChangeEntry(
            ts=ts,
            session_ordinal=session_ordinal,
            bill_key=bill_key,
            change_type=change_type,
            summary=summary,
            detail=detail,
        )

    reassigned = number_reassigned(old_bill_json, new_bill)
    if old_bill_json is None or reassigned:
        previous_lc = _get(old_bill_json, "lc_identifier") if reassigned else None
        entries.append(
            entry(
                "bill_introduced",
                f"{bill_key}: {new_bill.title}"
                + (f" (number reassigned from {previous_lc})" if reassigned else ""),
                {
                    **({"previous_lc_identifier": previous_lc} if reassigned else {}),
                    "title": new_bill.title,
                    "bill_number": new_bill.bill_number,
                    "lc_identifier": new_bill.lc_identifier,
                },
            )
        )

    # --- actions -----------------------------------------------------------
    old_action_ids = {_action_id(a) for a in (_get(old_bill_json, "actions") or [])}
    for action in new_bill.actions:
        if _action_id(action) not in old_action_ids:
            entries.append(
                entry(
                    "action_added",
                    action.description,
                    {
                        "action_id": _action_id(action),
                        "date": action.date.isoformat() if action.date else None,
                        "code": action.code,
                    },
                )
            )

    # --- votes -------------------------------------------------------------
    old_vote_keys = {_vote_key(v) for v in (old_votes or [])}
    for vote in new_votes or []:
        key = _vote_key(vote)
        if key not in old_vote_keys:
            yes, no = _tally(vote)
            motion = vote.motion or "Vote"
            entries.append(
                entry(
                    "vote_recorded",
                    f"{motion}: {yes}-{no}",
                    {
                        "vote_id": key[0],
                        "source": key[1],
                        "motion": vote.motion,
                        "yes": yes,
                        "no": no,
                    },
                )
            )

    # --- status ------------------------------------------------------------
    old_key = _get(derived_status_old, "status_key") if derived_status_old else None
    new_key = _get(derived_status_new, "status_key") if derived_status_new else None
    old_label = _get(derived_status_old, "label") if derived_status_old else None
    new_label = _get(derived_status_new, "label") if derived_status_new else None
    # Compare keys, not labels: MTFP's table gives several keys one label
    # ("In committee" in either house, "In reconciliation" for three keys)
    # and leaves Probably Dead and Became Law with none, so a label compare
    # misses real moves and a label summary prints "None" for those two.
    if old_key != new_key:
        entries.append(
            entry(
                "status_changed",
                f"{status_name(old_label, old_key)} → {status_name(new_label, new_key)}",
                {
                    "old_status_key": old_key,
                    "new_status_key": new_key,
                    "old_label": old_label,
                    "new_label": new_label,
                },
            )
        )

    # --- hearings ----------------------------------------------------------
    old_hearing_ids = {_hearing_id(h) for h in (old_hearings or [])}
    for hearing in new_hearings or []:
        if _hearing_id(hearing) not in old_hearing_ids:
            entries.append(
                entry(
                    "hearing_scheduled",
                    f"Hearing scheduled: {hearing.committee_name or 'committee'}",
                    {
                        "hearing_id": _hearing_id(hearing),
                        "committee_id": hearing.committee_id,
                        "committee_name": hearing.committee_name,
                        "date": hearing.date.isoformat() if hearing.date else None,
                    },
                )
            )

    return entries


def diff_drafts(
    old_drafts_json: list[dict] | None,
    new_drafts: Iterable[CanonicalDraft],
    introduced_lcs: Iterable[str],
    *,
    session_ordinal: int,
    ts: str,
    staff_names: Mapping[int, str] | None = None,
) -> list[ChangeEntry]:
    """Compare the previous ``drafts.json`` to this scrape's drafts.

    Emits, ordered by LC identifier:

    * ``draft_requested`` -- an LC not in the previous snapshot;
    * ``draft_status_changed`` -- one per status entry (by upstream id) the
      previous snapshot did not hold, oldest first, so a status entered a
      second time and every status passed through between two scrapes are
      each reported (see :func:`_new_statuses`);
    * ``draft_title_changed`` -- an LC whose short title changed;
    * ``draft_subjects_changed`` -- an LC whose subject list changed;
    * ``draft_drafter_changed`` -- an LC that had a drafter and now has a
      different one, or none (see below);
    * ``draft_removed`` -- an LC that left the snapshot WITHOUT being
      introduced (``introduced_lcs`` are the LCs of this run's introduced
      bills; those leave silently, because ``bill_introduced`` covers them).

    One LC can emit several of these in one run (retitled and moved on, or
    moved twice). ``detail.status_date`` is the upstream time of the status, as recorded
    (naive Montana local); ``ts`` is the scrape time.

    A drafter change is the one draft edit upstream makes with no status
    entry and no timestamp of its own (14 LCs moved off one attorney at once
    on 2026-12-20), so the diff is the only place it can be seen. A first
    assignment is not reported: the "(LC) Drafter Assigned" status covers it.
    ``staff_names`` (staff id -> display name) puts names in the summary and
    detail; without it only the ids are given. Upstream re-registers a person
    under a new id now and then, so a change of id between two rows with the
    same name is not a change of drafter and emits nothing.

    ``old_drafts_json is None`` (no previous file) emits nothing.
    """
    names = staff_names or {}
    if old_drafts_json is None:
        return []
    old = {d["lc_identifier"]: d for d in old_drafts_json}
    new = {d.lc_identifier: d for d in new_drafts}
    introduced = set(introduced_lcs)
    entries: list[ChangeEntry] = []

    def entry(lc: str, change_type: str, summary: str, detail: dict[str, Any]) -> ChangeEntry:
        return ChangeEntry(
            ts=ts,
            session_ordinal=session_ordinal,
            bill_key=lc,
            change_type=change_type,
            summary=summary,
            detail=detail,
        )

    for lc in sorted(set(old) | set(new)):
        before, after = old.get(lc), new.get(lc)
        if before is None:
            entries.append(
                entry(
                    lc,
                    "draft_requested",
                    f"{lc}: {after.title}",
                    {
                        "title": after.title,
                        "draft_status": after.draft_status,
                        "status_date": _iso(after.draft_status_date),
                    },
                )
            )
            continue
        if after is None:
            if lc not in introduced:
                entries.append(
                    entry(
                        lc,
                        "draft_removed",
                        f"{lc} no longer listed: {before.get('title')}",
                        {"title": before.get("title")},
                    )
                )
            continue
        if before.get("title") != after.title:
            entries.append(
                entry(
                    lc,
                    "draft_title_changed",
                    f"{lc} retitled: {before.get('title')} → {after.title}",
                    {"old_title": before.get("title"), "new_title": after.title},
                )
            )
        if list(before.get("subjects") or []) != list(after.subjects):
            entries.append(
                entry(
                    lc,
                    "draft_subjects_changed",
                    f"{lc} subjects: {', '.join(after.subjects) or 'none'}",
                    {
                        "old_subjects": list(before.get("subjects") or []),
                        "new_subjects": list(after.subjects),
                    },
                )
            )
        old_drafter, new_drafter = before.get("drafter_staff_id"), after.drafter_staff_id
        old_name, new_name = names.get(old_drafter), names.get(new_drafter)
        if (
            old_drafter is not None
            and old_drafter != new_drafter
            and not (old_name and old_name == new_name)
        ):
            entries.append(
                entry(
                    lc,
                    "draft_drafter_changed",
                    f"{lc} drafter: {old_name or f'staff {old_drafter}'} → "
                    + (
                        "none"
                        if new_drafter is None
                        else new_name or f"staff {new_drafter}"
                    ),
                    {
                        "old_drafter_staff_id": old_drafter,
                        "new_drafter_staff_id": new_drafter,
                        "old_drafter": old_name,
                        "new_drafter": new_name,
                        "title": after.title,
                    },
                )
            )
        added = _new_statuses(before, after)
        for previous, action in added:
            entries.append(
                entry(
                    lc,
                    "draft_status_changed",
                    f"{previous or 'None'} → {action.description}",
                    {
                        "old_draft_status": previous,
                        "new_draft_status": action.description,
                        "status_date": _iso(action.date),
                        "title": after.title,
                    },
                )
            )
        if not added and before.get("draft_status") != after.draft_status:
            # No new status entry explains the move: a snapshot written before
            # drafts kept their status list, or upstream deleted an entry.
            entries.append(
                entry(
                    lc,
                    "draft_status_changed",
                    f"{before.get('draft_status') or 'None'} → {after.draft_status or 'None'}",
                    {
                        "old_draft_status": before.get("draft_status"),
                        "new_draft_status": after.draft_status,
                        "status_date": _iso(after.draft_status_date),
                        "title": after.title,
                    },
                )
            )
    return entries


def _new_statuses(
    before: dict, after: CanonicalDraft
) -> list[tuple[str | None, CanonicalAction]]:
    """Status entries of ``after`` whose upstream id the old snapshot lacks.

    Each comes with the status that preceded it in the draft's own
    time-ordered list (the old snapshot's newest status for an entry that
    sorts first), oldest first. Comparing ids rather than the newest status
    name is what reports a status entered a second time ("Draft On Hold"
    again) and every status passed through between two scrapes.

    An old snapshot with no status list yields nothing; the caller falls back
    to comparing the newest status name. That means a snapshot written before
    drafts kept the list: the key is missing, or the list is empty although
    the draft had a status. An empty list on a draft with no status is a real
    one (upstream lists a new request before its first status), and every
    status it has since gained is new.
    """
    old_actions = before.get("actions")
    if not old_actions and (old_actions is None or before.get("draft_status")):
        return []
    old_actions = old_actions or []
    old_ids = {str(a.get("id")) for a in old_actions}
    ordered = sorted(after.actions, key=lambda a: (a.date, str(a.id)))
    added = []
    previous = before.get("draft_status")
    for i, action in enumerate(ordered):
        if str(action.id) not in old_ids:
            added.append((ordered[i - 1].description if i else previous, action))
    return added


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def read_entries(path: str | Path) -> list[dict[str, Any]]:
    """The entries already in a changelog JSONL file, as raw dicts ([] if none)."""
    path = Path(path)
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _first_logged_draft_events(logged: Iterable[dict]) -> dict[str, dict]:
    """Per LC, the earliest diffed (not seeded) draft request or status event."""
    first: dict[str, dict] = {}
    for e in logged:
        if e.get("change_type") not in ("draft_requested", "draft_status_changed"):
            continue
        if (e.get("detail") or {}).get("seeded"):
            continue
        lc = e.get("bill_key")
        if lc not in first or (e.get("ts") or "") < (first[lc].get("ts") or ""):
            first[lc] = e
    return first


def _unlogged_prefix(dated: list, first: dict | None) -> list:
    """The part of an LC's dated status list a diff has not already reported.

    A diff can only report what changed after a snapshot, so everything up to
    the status the scraper knew before its first diff is safe to replay. That
    cut is by ``status_date`` when the diff recorded one, else at the first
    occurrence of the diff's ``old_draft_status`` (a status that recurs later
    loses the statuses between, but never repeats a logged one). An LC whose
    request was itself diffed, or whose old status is not in its history,
    replays nothing.
    """
    if first is None:
        return dated
    if first["change_type"] == "draft_requested":
        return []
    detail = first.get("detail") or {}
    if detail.get("status_date"):
        cutoff = datetime.fromisoformat(detail["status_date"])
        return [a for a in dated if a.date < cutoff]
    old_status = detail.get("old_draft_status")
    for i, action in enumerate(dated):
        if action.description == old_status:
            return dated[: i + 1]
    return []


def seed_draft_history(
    drafts: Iterable[CanonicalDraft],
    *,
    session_ordinal: int,
    logged: Iterable[dict] = (),
) -> list[ChangeEntry]:
    """Replay each draft's upstream status list as changelog entries.

    For each LC, in status-time order: one ``draft_requested`` at its first
    status, then one ``draft_status_changed`` per later status. ``ts`` is the
    upstream time in UTC (the scrape did not see these happen, so there is no
    observation time to use), and ``detail.seeded`` marks them. Titles are the
    current title; upstream keeps no title history. Statuses with no date
    cannot be placed in time and are skipped. Ordered by ``(ts, LC)``.

    ``logged`` is the session's changelog so far (raw dicts). Statuses that a
    diff already reported are not replayed (see :func:`_unlogged_prefix`), so
    seeding a session whose drafts were diffed before seeding shipped does not
    report the same move twice.
    """
    first_logged = _first_logged_draft_events(logged)
    entries: list[ChangeEntry] = []
    for d in drafts:
        dated = sorted(
            (a for a in d.actions if a.date is not None),
            key=lambda a: (a.date, str(a.id)),
        )
        dated = _unlogged_prefix(dated, first_logged.get(d.lc_identifier))
        previous: str | None = None
        for i, action in enumerate(dated):
            detail: dict[str, Any] = {
                "status_date": action.date.isoformat(),
                "title": d.title,
                "seeded": True,
            }
            if i == 0:
                change_type = "draft_requested"
                summary = f"{d.lc_identifier}: {d.title}"
                detail["draft_status"] = action.description
            else:
                change_type = "draft_status_changed"
                summary = f"{previous} → {action.description}"
                detail["old_draft_status"] = previous
                detail["new_draft_status"] = action.description
            entries.append(
                ChangeEntry(
                    ts=upstream_to_utc(action.date),
                    session_ordinal=session_ordinal,
                    bill_key=d.lc_identifier,
                    change_type=change_type,
                    summary=summary,
                    detail=detail,
                )
            )
            previous = action.description
    entries.sort(key=lambda e: (e.ts, e.bill_key, e.change_type))
    return entries


def _utc(value: datetime | str) -> datetime:
    """An upstream time (naive Montana local) or a UTC ``ts`` as aware UTC."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UPSTREAM_TZ)
    return value.astimezone(timezone.utc)


def _unreported(dated: list[CanonicalAction], events: list[dict]) -> list[CanonicalAction]:
    """The statuses of one LC (time-ordered) that no logged event accounts
    for, after the first one that some event does.

    The log's record of an LC starts at the earliest status an event accounts
    for. Statuses before it predate the scrape's tracking of the draft and
    were left out on purpose (a first snapshot is not diffed; a replay stops
    where a diff had already begun), so they are history, not holes.

    What a logged event accounts for:

    * a ``draft_status_changed`` with ``detail.status_date``: the status at
      that upstream time;
    * a ``draft_requested``: every status up to its ``status_date`` (the
      request reports the draft as it then stood, however many statuses it
      already had), or up to its ``ts`` when it has no ``status_date``;
    * a ``draft_status_changed`` without ``status_date`` (written before
      diffs recorded one): the newest status of that name dated at or before
      its ``ts`` that nothing else accounts for -- the diff reported the
      status current at its scrape.
    """
    covered: set[int] = set()
    undated: list[dict] = []
    for e in events:
        detail = e.get("detail") or {}
        stamp = detail.get("status_date")
        if e["change_type"] == "draft_requested":
            cutoff = _utc(stamp or e["ts"])
            covered |= {i for i, a in enumerate(dated) if _utc(a.date) <= cutoff}
        elif stamp:
            at = _utc(stamp)
            covered |= {i for i, a in enumerate(dated) if _utc(a.date) == at}
        else:
            undated.append(e)
    for e in sorted(undated, key=lambda e: e.get("ts") or ""):
        name, seen = (e.get("detail") or {}).get("new_draft_status"), _utc(e["ts"])
        for i in range(len(dated) - 1, -1, -1):
            a = dated[i]
            if i not in covered and a.description == name and _utc(a.date) <= seen:
                covered.add(i)
                break
    if not covered:
        return []
    start = min(covered)
    return [a for i, a in enumerate(dated) if i not in covered and i > start]


def reconcile_draft_statuses(
    drafts: Iterable[CanonicalDraft],
    logged: Iterable[dict],
    *,
    session_ordinal: int,
    ts: str,
) -> list[ChangeEntry]:
    """One ``draft_status_changed`` per dated status the changelog lacks.

    The invariant the feed owes its readers is that every dated status of a
    draft has an event. :func:`diff_drafts` keeps it only while every scrape
    diffs correctly against the one before; this checks it against ``logged``
    (the session's changelog so far, raw dicts, this scrape's diff included)
    and returns the missing events, ordered by LC then status time. Run again
    over a log holding its own output it returns nothing.

    Entries carry ``ts`` (the scrape time, so a client polling by cursor
    receives them), the upstream time in ``detail.status_date`` and
    ``detail.backfilled`` true. ``old_draft_status`` is the status before it
    in the draft's own time-ordered list.

    Only holes are filled, never history: statuses older than the first one
    the log accounts for are left alone, and so is an LC with no logged
    request or status event at all. Both were skipped on purpose (the
    no-flood rule of a first snapshot), and replaying them is
    :func:`seed_draft_history`'s job. Such an LC is tracked from its next
    status move, which the diff reports. Undated statuses cannot be placed
    in time and are skipped.
    """
    by_lc: dict[str, list[dict]] = {}
    for e in logged:
        if e.get("change_type") in ("draft_requested", "draft_status_changed"):
            by_lc.setdefault(e.get("bill_key"), []).append(e)
    entries: list[ChangeEntry] = []
    for d in sorted(drafts, key=lambda d: d.lc_identifier):
        events = by_lc.get(d.lc_identifier)
        if not events:
            continue
        dated = sorted(
            (a for a in d.actions if a.date is not None),
            key=lambda a: (a.date, str(a.id)),
        )
        before = {id(a): dated[i - 1].description if i else None for i, a in enumerate(dated)}
        for action in _unreported(dated, events):
            previous = before[id(action)]
            entries.append(
                ChangeEntry(
                    ts=ts,
                    session_ordinal=session_ordinal,
                    bill_key=d.lc_identifier,
                    change_type="draft_status_changed",
                    summary=f"{previous or 'None'} → {action.description}",
                    detail={
                        "old_draft_status": previous,
                        "new_draft_status": action.description,
                        "status_date": action.date.isoformat(),
                        "title": d.title,
                        "backfilled": True,
                    },
                )
            )
    return entries


def append_entries(path: str | Path, entries: Iterable[ChangeEntry]) -> int:
    """Append entries to a JSONL file (one line each, stable key order).

    Creates the parent directory if needed. Returns the number of lines written.
    """
    entries = list(entries)
    if not entries:
        return 0
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(e.to_json_dict(), sort_keys=True, ensure_ascii=False)
        for e in entries
    ]
    with path.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return len(entries)
