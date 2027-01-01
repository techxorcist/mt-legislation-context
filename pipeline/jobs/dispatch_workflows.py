"""The clock for this repository's scheduled GitHub Actions workflows.

GitHub's own ``schedule:`` trigger is best-effort, and on this repository it
is far worse than the documented minutes of delay: measured 2026-10-06 to
2026-10-14, every scheduled workflow fired five to nine hours after its cron,
and a ``*/30`` cron fired every 3.5 to 8 hours. The run records show
``created_at == run_started_at``, so the event itself arrives late; no runner
queue is involved. That makes the GitHub clock unusable for the in-session
scrape (every 30 minutes) and for the uptime alert.

This process is the replacement clock. It reads
``pipeline/config/dispatch_schedule.json`` (the same cron expressions the
workflows carry, enforced by a test), wakes once a minute, and calls GitHub's
``workflow_dispatch`` endpoint for each job due in that minute. GitHub
Actions remains the executor; the workflows, their permissions and their
concurrency groups are unchanged. The workflow files carry no ``schedule:``
block (the fallback blocks were removed 2026-10-17), so this process is the
only clock: if it stops, every scheduled workflow stops with it.

It runs as the Fly app ``mt-legislation-dispatch`` (``deploy/dispatch/``), a
separate app from the MCP server so the dispatch token is never present on
the public server's machine. See docs/RUNBOOK-2027.md section 12.

Usage::

    GH_DISPATCH_TOKEN=... python -m pipeline.jobs.dispatch_workflows serve
    python -m pipeline.jobs.dispatch_workflows list
    python -m pipeline.jobs.dispatch_workflows once --at 2026-10-14T12:17:00Z --dry-run

Exit codes: 0 normal; 78 (EX_CONFIG) when the token is missing or rejected
or a workflow in the schedule does not exist. A config exit is deliberate in
``serve`` mode: Fly restarts the process a bounded number of times and then
leaves the Machine stopped; ``dispatcher-heartbeat.yml`` is what notices.
Transient errors (network, 5xx) are logged and the loop continues.

The token is read from the environment and never logged or echoed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Callable

SCHEDULE_PATH = Path(__file__).resolve().parents[1] / "config" / "dispatch_schedule.json"

TOKEN_ENV = "GH_DISPATCH_TOKEN"
REPO_ENV = "GH_DISPATCH_REPO"
REF_ENV = "GH_DISPATCH_REF"
DEFAULT_REPO = "techxorcist/mt-legislation-context"
DEFAULT_REF = "main"
API_BASE = "https://api.github.com"
USER_AGENT = "montana-legislation-context/1.0 (support@techxorcist.net)"

EXIT_CONFIG = 78

# When the loop falls behind (a stalled request, a paused Machine), minutes
# older than this are skipped rather than fired late. Firing a 12:17 scrape
# at 12:40 is fine; firing it at 18:00 is the problem this process exists to
# remove. A skipped daily job waits for its next cron.
CATCH_UP_LIMIT = timedelta(minutes=5)


class DispatchConfigError(RuntimeError):
    """Token missing or rejected, workflow or ref unknown: not retryable."""


class DispatchTransientError(RuntimeError):
    """Network trouble or a 5xx: log and try again next time."""


# --- cron --------------------------------------------------------------------

_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))
_FIELD_NAMES = ("minute", "hour", "day-of-month", "month", "day-of-week")


@dataclass(frozen=True)
class CronSpec:
    """A five-field cron expression, parsed to the set of values each field admits."""

    minute: frozenset[int]
    hour: frozenset[int]
    dom: frozenset[int]
    month: frozenset[int]
    dow: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool

    def matches(self, when: datetime) -> bool:
        """Standard cron semantics: when both day fields are restricted, either may match."""
        if when.minute not in self.minute or when.hour not in self.hour or when.month not in self.month:
            return False
        dow = (when.weekday() + 1) % 7  # Python Monday=0 -> cron Sunday=0
        dom_ok, dow_ok = when.day in self.dom, dow in self.dow
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        return dom_ok and dow_ok


def _parse_field(text: str, lo: int, hi: int, name: str) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = _int(step_text, name)
            if step < 1:
                raise ValueError(f"{name}: step must be positive in {text!r}")
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = _int(a, name), _int(b, name)
        else:
            start = end = _int(part, name)
            if step != 1:
                end = hi  # `5/10` means 5, 15, 25 ... as in Vixie cron
        if not (lo <= start <= end <= hi):
            raise ValueError(f"{name}: {part!r} is outside {lo}-{hi} in {text!r}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def _int(text: str, name: str) -> int:
    try:
        return int(text)
    except ValueError as exc:
        raise ValueError(f"{name}: {text!r} is not a number") from exc


def parse_cron(expr: str) -> CronSpec:
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError(f"cron needs five fields, got {len(fields)}: {expr!r}")
    parsed = []
    for text, (lo, hi), name in zip(fields, _FIELD_RANGES, _FIELD_NAMES):
        if name == "day-of-week":
            text = ",".join("0" if p == "7" else p for p in text.split(","))
        parsed.append(_parse_field(text, lo, hi, name))
    minute, hour, dom, month, dow = parsed
    return CronSpec(
        minute, hour, dom, month, dow,
        dom_restricted=fields[2] != "*",
        dow_restricted=fields[4] != "*",
    )


# --- schedule ----------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    workflow: str
    cron: str
    enabled: bool = True
    note: str = ""
    spec: CronSpec = field(compare=False, repr=False, default=None)  # type: ignore[assignment]

    @classmethod
    def from_dict(cls, raw: dict) -> "Job":
        workflow = raw.get("workflow")
        cron = raw.get("cron")
        if not workflow or not isinstance(workflow, str) or not workflow.endswith(".yml"):
            raise ValueError(f"job needs a workflow file name ending in .yml: {raw!r}")
        if not cron or not isinstance(cron, str):
            raise ValueError(f"job {workflow}: cron is missing")
        return cls(
            workflow=workflow,
            cron=cron,
            enabled=bool(raw.get("enabled", True)),
            note=str(raw.get("note") or ""),
            spec=parse_cron(cron),
        )

    def key(self) -> str:
        return f"{self.workflow} @ {self.cron}"


@dataclass(frozen=True)
class Schedule:
    ref: str
    jobs: tuple[Job, ...]

    @classmethod
    def from_dict(cls, raw: dict) -> "Schedule":
        jobs = tuple(Job.from_dict(j) for j in (raw.get("jobs") or []) if j is not None)
        if not jobs:
            raise ValueError("schedule has no jobs")
        return cls(ref=str(raw.get("ref") or DEFAULT_REF), jobs=jobs)

    def due(self, when: datetime) -> list[Job]:
        """Jobs whose cron matches this minute. Duplicates (two entries for one
        workflow both matching) collapse to one dispatch."""
        seen: set[str] = set()
        out: list[Job] = []
        for job in self.jobs:
            if job.enabled and job.spec.matches(when) and job.workflow not in seen:
                seen.add(job.workflow)
                out.append(job)
        return out


def load_schedule(path: Path = SCHEDULE_PATH) -> Schedule:
    return Schedule.from_dict(json.loads(path.read_text(encoding="utf-8")))


# --- dispatch ----------------------------------------------------------------

Sender = Callable[[urllib.request.Request], int]


def _send(req: urllib.request.Request) -> int:
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status


def dispatch(job: Job, token: str, repo: str, ref: str, send: Sender = _send) -> int:
    """POST a workflow_dispatch for one job. Returns the HTTP status (204 on
    success). Raises DispatchConfigError for 401/403/404/422 and
    DispatchTransientError for everything else."""
    url = f"{API_BASE}/repos/{repo}/actions/workflows/{job.workflow}/dispatches"
    req = urllib.request.Request(
        url,
        data=json.dumps({"ref": ref}).encode(),
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        status = send(req)
    except urllib.error.HTTPError as exc:
        # exc.read() can echo the request path; it never contains the token.
        detail = exc.read().decode(errors="replace")[:200] if hasattr(exc, "read") else ""
        if exc.code in (401, 403):
            raise DispatchConfigError(f"{job.workflow}: token rejected ({exc.code}): {detail}") from None
        if exc.code in (404, 422):
            raise DispatchConfigError(
                f"{job.workflow}: GitHub refused the dispatch ({exc.code}); "
                f"workflow missing, ref {ref!r} unknown, or no workflow_dispatch trigger: {detail}"
            ) from None
        raise DispatchTransientError(f"{job.workflow}: HTTP {exc.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DispatchTransientError(f"{job.workflow}: {exc}") from None
    if status != 204:
        raise DispatchTransientError(f"{job.workflow}: unexpected status {status}")
    return status


# --- the loop ----------------------------------------------------------------


def floor_minute(when: datetime) -> datetime:
    return when.replace(second=0, microsecond=0)


def _log(message: str) -> None:
    print(f"{datetime.now(UTC).isoformat(timespec='seconds')} {message}", flush=True)


def fire(
    schedule: Schedule, minute: datetime, token: str, repo: str, *,
    send: Sender = _send, dry_run: bool = False, log: Callable[[str], None] = _log,
) -> list[str]:
    """Dispatch every job due in ``minute``. Returns the workflows dispatched.
    Transient failures are logged; config failures propagate."""
    fired: list[str] = []
    for job in schedule.due(minute):
        if dry_run:
            log(f"[dry-run] {minute:%Y-%m-%dT%H:%MZ} would dispatch {job.workflow}")
            fired.append(job.workflow)
            continue
        try:
            dispatch(job, token, repo, schedule.ref, send=send)
        except DispatchTransientError as exc:
            log(f"{minute:%Y-%m-%dT%H:%MZ} dispatch failed, will not retry this minute: {exc}")
            continue
        log(f"{minute:%Y-%m-%dT%H:%MZ} dispatched {job.workflow} ({job.cron})")
        fired.append(job.workflow)
    return fired


def serve(
    schedule: Schedule, token: str, repo: str, *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    send: Sender = _send,
    log: Callable[[str], None] = _log,
    max_ticks: int | None = None,
) -> None:
    """Wake every minute and fire what is due. Minutes missed while the process
    was stalled are fired in order if they are within CATCH_UP_LIMIT, else
    skipped with a log line (a skipped daily job waits for its next cron)."""
    enabled = [j for j in schedule.jobs if j.enabled]
    log(f"dispatcher up: {len(enabled)} jobs for {repo}@{schedule.ref}: "
        + "; ".join(j.key() for j in enabled))
    last = floor_minute(clock())
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        now = clock()
        current = floor_minute(now)
        while last < current:
            last += timedelta(minutes=1)
            if current - last > CATCH_UP_LIMIT:
                log(f"skipping {last:%Y-%m-%dT%H:%MZ}: more than {CATCH_UP_LIMIT} behind")
                continue
            fire(schedule, last, token, repo, send=send, log=log)
        ticks += 1
        next_minute = current + timedelta(minutes=1)
        sleep(max(1.0, (next_minute - clock()).total_seconds() + 1.0))


# --- CLI ---------------------------------------------------------------------


def _parse_at(text: str | None) -> datetime:
    if not text:
        return floor_minute(datetime.now(UTC))
    when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return floor_minute(when.astimezone(UTC))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="print the schedule")
    once = sub.add_parser("once", help="fire whatever is due in one minute, then exit")
    once.add_argument("--at", help="ISO-8601 minute to evaluate (default: now, UTC)")
    once.add_argument("--dry-run", action="store_true")
    sub.add_parser("serve", help="run the minute loop forever")
    args = parser.parse_args(argv)

    try:
        schedule = load_schedule()
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"dispatch_workflows: cannot load {SCHEDULE_PATH}: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    if args.command == "list":
        for job in schedule.jobs:
            flag = "" if job.enabled else "  (disabled)"
            print(f"{job.cron:<26} {job.workflow:<20}{flag}  {job.note}")
        return 0

    repo = os.environ.get(REPO_ENV, DEFAULT_REPO).strip() or DEFAULT_REPO
    ref = os.environ.get(REF_ENV, "").strip()
    if ref:
        schedule = Schedule(ref=ref, jobs=schedule.jobs)
    token = os.environ.get(TOKEN_ENV, "").strip()
    dry_run = getattr(args, "dry_run", False)
    if not token and not dry_run:
        print(f"dispatch_workflows: {TOKEN_ENV} is not set.", file=sys.stderr)
        return EXIT_CONFIG

    try:
        if args.command == "once":
            fired = fire(schedule, _parse_at(args.at), token, repo, dry_run=dry_run)
            if not fired:
                _log("nothing due")
            return 0
        serve(schedule, token, repo)
    except DispatchConfigError as exc:
        _log(f"configuration error, exiting: {exc}")
        return EXIT_CONFIG
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
