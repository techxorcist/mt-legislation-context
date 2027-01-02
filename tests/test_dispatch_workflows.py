"""Tests for pipeline.jobs.dispatch_workflows: the cron matcher, the schedule,
the dispatch call (with a fake sender; no network), the minute loop, and the
committed schedule against the committed workflows and the Fly manifest.
"""

from __future__ import annotations

import io
import json
import tomllib
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from pipeline.jobs import dispatch_workflows as dw

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# --- cron ------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr,when,expected",
    [
        ("17 12 * * *", "2026-10-14T12:17", True),
        ("17 12 * * *", "2026-10-14T12:18", False),
        ("17 12 * * *", "2026-10-14T13:17", False),
        ("*/30 * * * *", "2026-10-14T09:00", True),
        ("*/30 * * * *", "2026-10-14T09:30", True),
        ("*/30 * * * *", "2026-10-14T09:15", False),
        # In-session scrape: Wed 2026-10-14 is a weekday; 05:00 UTC is in the 0-5 range.
        ("*/30 12-23,0-5 * * 1-6", "2026-10-14T05:30", True),
        ("*/30 12-23,0-5 * * 1-6", "2026-10-14T06:00", False),
        ("*/30 12-23,0-5 * * 1-6", "2026-10-14T23:30", True),
        ("*/30 12-23,0-5 * * 1-6", "2026-10-18T12:00", False),  # Sunday
        ("23 14 * * 1", "2026-10-12T14:23", True),  # Monday
        ("23 14 * * 1", "2026-10-13T14:23", False),
        ("23 14 * * 7", "2026-10-18T14:23", True),  # 7 means Sunday
        ("0 0 1 1 *", "2027-01-01T00:00", True),
        ("0 0 1 1 *", "2027-02-01T00:00", False),
        ("5/10 * * * *", "2026-10-14T00:25", True),
        ("5/10 * * * *", "2026-10-14T00:20", False),
    ],
)
def test_cron_matches(expr, when, expected):
    assert dw.parse_cron(expr).matches(at(when)) is expected


def test_cron_day_fields_or_when_both_restricted():
    # Vixie cron: with both day-of-month and day-of-week set, either matches.
    spec = dw.parse_cron("0 0 15 * 1")
    assert spec.matches(at("2026-10-15T00:00"))  # the 15th, a Thursday
    assert spec.matches(at("2026-10-12T00:00"))  # a Monday, the 12th
    assert not spec.matches(at("2026-10-14T00:00"))


@pytest.mark.parametrize(
    "expr",
    ["", "* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "a * * * *", "*/0 * * * *", "5-3 * * * *"],
)
def test_cron_rejects_bad_expressions(expr):
    with pytest.raises(ValueError):
        dw.parse_cron(expr)


# --- schedule ----------------------------------------------------------------


@pytest.fixture
def schedule() -> dw.Schedule:
    return dw.Schedule.from_dict(
        {
            "ref": "main",
            "jobs": [
                {"workflow": "scrape.yml", "cron": "17 12 * * *"},
                {"workflow": "scrape.yml", "cron": "*/30 * * * *", "enabled": False},
                {"workflow": "uptime.yml", "cron": "*/30 * * * *", "note": "x"},
                None,
            ],
        }
    )


def test_schedule_due_respects_enabled_and_dedupes(schedule):
    assert [j.workflow for j in schedule.due(at("2026-10-14T12:17"))] == ["scrape.yml"]
    assert [j.workflow for j in schedule.due(at("2026-10-14T12:30"))] == ["uptime.yml"]
    assert schedule.due(at("2026-10-14T12:31")) == []
    both = dw.Schedule.from_dict(
        {"jobs": [{"workflow": "a.yml", "cron": "* * * * *"}, {"workflow": "a.yml", "cron": "0 * * * *"}]}
    )
    assert [j.workflow for j in both.due(at("2026-10-14T12:00"))] == ["a.yml"]


@pytest.mark.parametrize(
    "raw",
    [{"jobs": []}, {"jobs": [{"cron": "* * * * *"}]}, {"jobs": [{"workflow": "a.yml"}]},
     {"jobs": [{"workflow": "a", "cron": "* * * * *"}]}, {"jobs": [{"workflow": "a.yml", "cron": None}]}],
)
def test_schedule_rejects_malformed_jobs(raw):
    with pytest.raises(ValueError):
        dw.Schedule.from_dict(raw)


# --- dispatch ----------------------------------------------------------------


class FakeSender:
    def __init__(self, outcome=204):
        self.outcome, self.requests = outcome, []

    def __call__(self, req):
        self.requests.append(req)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.github.com/x", code, "msg", {}, io.BytesIO(b'{"message":"m"}'))


def test_dispatch_posts_to_the_workflow_dispatches_endpoint():
    sender = FakeSender()
    job = dw.Job.from_dict({"workflow": "scrape.yml", "cron": "* * * * *"})
    assert dw.dispatch(job, "tok", "o/r", "main", send=sender) == 204
    (req,) = sender.requests
    assert req.full_url == "https://api.github.com/repos/o/r/actions/workflows/scrape.yml/dispatches"
    assert req.get_method() == "POST"
    assert json.loads(req.data) == {"ref": "main"}
    assert req.get_header("Authorization") == "Bearer tok"
    assert req.get_header("User-agent") == dw.USER_AGENT


@pytest.mark.parametrize("code", [401, 403, 404, 422])
def test_dispatch_treats_auth_and_missing_workflow_as_config_errors(code):
    job = dw.Job.from_dict({"workflow": "scrape.yml", "cron": "* * * * *"})
    secret = "ghp-s3cr3t-value"
    with pytest.raises(dw.DispatchConfigError) as info:
        dw.dispatch(job, secret, "o/r", "main", send=FakeSender(http_error(code)))
    assert secret not in str(info.value)


@pytest.mark.parametrize("outcome", [http_error(502), urllib.error.URLError("dns"), TimeoutError(), 200])
def test_dispatch_treats_other_failures_as_transient(outcome):
    job = dw.Job.from_dict({"workflow": "scrape.yml", "cron": "* * * * *"})
    with pytest.raises(dw.DispatchTransientError):
        dw.dispatch(job, "tok", "o/r", "main", send=FakeSender(outcome))


def test_fire_logs_transient_failures_and_continues(schedule):
    logs = []
    fired = dw.fire(schedule, at("2026-10-14T12:30"), "tok", "o/r", send=FakeSender(http_error(503)), log=logs.append)
    assert fired == []
    assert any("dispatch failed" in line and "uptime.yml" in line for line in logs)
    assert dw.fire(schedule, at("2026-10-14T12:30"), "", "o/r", dry_run=True, log=logs.append) == ["uptime.yml"]


def test_fire_propagates_config_errors(schedule):
    with pytest.raises(dw.DispatchConfigError):
        dw.fire(schedule, at("2026-10-14T12:30"), "tok", "o/r", send=FakeSender(http_error(401)), log=lambda s: None)


# --- the loop ----------------------------------------------------------------


class FakeClock:
    """Advances by `step` on every read; `sleep` jumps it forward."""

    def __init__(self, start: datetime, step=timedelta(seconds=0)):
        self.now, self.step, self.slept = start, step, []

    def __call__(self) -> datetime:
        self.now += self.step
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


def test_serve_fires_each_minute_once(schedule):
    clock = FakeClock(at("2026-10-14T12:29:30"))
    sender = FakeSender()
    dw.serve(schedule, "tok", "o/r", clock=clock, sleep=clock.sleep, send=sender, log=lambda s: None, max_ticks=3)
    # Ticks at 12:29, 12:30, 12:31 -> only 12:30 is due (uptime).
    assert [r.full_url.rsplit("/", 2)[-2] for r in sender.requests] == ["uptime.yml"]
    assert all(s >= 1.0 for s in clock.slept)


def test_serve_catches_up_recent_minutes_but_skips_old_ones(schedule):
    # The process stalls 10 minutes across 12:00. 12:00 (uptime) is older
    # than the catch-up limit and is skipped; 12:17 is not reached.
    clock = FakeClock(at("2026-10-14T11:59:00"))
    sender = FakeSender()
    logs: list[str] = []

    def sleep(seconds: float) -> None:
        clock.now += timedelta(minutes=10)

    dw.serve(schedule, "tok", "o/r", clock=clock, sleep=sleep, send=sender, log=logs.append, max_ticks=2)
    assert sender.requests == []
    assert any("skipping 2026-10-14T12:00Z" in line for line in logs)

    # Stalled only 3 minutes across 12:30: within the limit, fired late.
    clock = FakeClock(at("2026-10-14T12:29:00"))
    sender = FakeSender()

    def sleep3(seconds: float) -> None:
        clock.now += timedelta(minutes=3)

    dw.serve(schedule, "tok", "o/r", clock=clock, sleep=sleep3, send=sender, log=lambda s: None, max_ticks=2)
    assert len(sender.requests) == 1


# --- CLI ---------------------------------------------------------------------


def test_cli_once_dry_run_needs_no_token(monkeypatch, capsys):
    monkeypatch.delenv(dw.TOKEN_ENV, raising=False)
    assert dw.main(["once", "--at", "2027-01-04T12:30:00Z", "--dry-run"]) == 0
    assert "would dispatch scrape.yml" in capsys.readouterr().out


def test_cli_refuses_to_serve_without_a_token(monkeypatch, capsys):
    monkeypatch.delenv(dw.TOKEN_ENV, raising=False)
    assert dw.main(["serve"]) == dw.EXIT_CONFIG
    assert dw.TOKEN_ENV in capsys.readouterr().err


def test_cli_list_prints_every_job(capsys):
    assert dw.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "scrape.yml" in out and "(disabled)" in out


# --- the committed schedule against the committed workflows -------------------


def _triggers(name: str) -> dict:
    doc = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    # PyYAML reads the bare key ``on`` as boolean True.
    return doc.get(True, doc.get("on")) or {}


def test_committed_schedule_loads():
    schedule = dw.load_schedule()
    assert schedule.ref == "main"
    assert any(j.enabled for j in schedule.jobs)


def test_the_uptime_check_runs_twice_an_hour_clear_of_the_scrape_slots():
    """Every 30 minutes, so a dead server is noticed within one in-session
    scrape interval, and never at :00 or :30, when the scrape itself fires."""
    schedule = dw.load_schedule()
    fired = [
        minute
        for minute in range(60)
        if "uptime.yml" in [j.workflow for j in schedule.due(at(f"2027-01-05T14:{minute:02d}"))]
    ]
    assert len(fired) == 2
    assert fired[1] - fired[0] == 30
    assert not {0, 30} & set(fired)


def test_every_job_targets_a_dispatchable_workflow():
    """A missing file or trigger makes GitHub answer 404/422, which the
    dispatcher treats as a config error and exits on."""
    for job in dw.load_schedule().jobs:
        assert (WORKFLOWS / job.workflow).exists(), job.workflow
        assert "workflow_dispatch" in _triggers(job.workflow), f"{job.workflow} has no workflow_dispatch trigger"


HEARTBEAT = "dispatcher-heartbeat.yml"


def test_no_workflow_is_on_githubs_schedule_except_the_heartbeat():
    """GitHub's ``schedule:`` trigger fires five to nine hours late on this
    repository; the blocks were removed on 2026-10-17 and the dispatcher is
    the only clock. A workflow that wants a cadence goes in the table.

    The one exception is the heartbeat that watches the dispatcher. It has
    to run on a clock the dispatcher does not control, and for "did anything
    fire in the last couple of hours?", asked several times a day, a late
    clock is fine."""
    for path in sorted(WORKFLOWS.glob("*.yml")):
        if path.name == HEARTBEAT:
            continue
        assert "schedule" not in _triggers(path.name), f"{path.name} has a GitHub schedule: block"
    assert "schedule" in _triggers(HEARTBEAT), "the heartbeat must stay on GitHub's own clock"


def test_heartbeat_is_not_dispatched_by_the_dispatcher_it_watches():
    """A heartbeat the dispatcher fires would stop with it and never notice."""
    assert HEARTBEAT not in {j.workflow for j in dw.load_schedule().jobs}


def test_exactly_one_scrape_cadence_is_enabled():
    """Daily canary, in-session, post-session (RUNBOOK section 2): one at a time."""
    scrape = [j for j in dw.load_schedule().jobs if j.workflow == "scrape.yml"]
    assert {j.cron for j in scrape} == {"17 12 * * *", "*/30 * * * *", "0 * * * *"}
    assert [j.cron for j in scrape if j.enabled] == ["*/30 * * * *"]


@pytest.mark.parametrize(
    "moment",
    [
        "2027-01-04T03:00",  # Sunday 20:00 Mountain
        "2027-01-10T03:30",  # Saturday 20:30 Mountain, already Sunday in UTC
        "2027-01-05T09:30",  # Tuesday 02:30 Mountain
    ],
)
def test_the_in_session_scrape_has_no_evening_or_weekend_gap(moment):
    """The cron's day and hour fields are UTC, so a window written for the
    Mountain working week skips Saturday evening and runs on Sunday evening."""
    assert "scrape.yml" in [j.workflow for j in dw.load_schedule().due(at(moment))]


def test_dispatcher_fly_toml_is_a_single_small_machine_without_a_volume():
    fly_toml = tomllib.loads((ROOT / "deploy" / "dispatch" / "fly.toml").read_text())
    (vm,) = fly_toml["vm"]
    assert (vm["size"], vm["memory"].lower()) == ("shared-cpu-1x", "256mb")
    assert "mounts" not in fly_toml and "http_service" not in fly_toml
    assert fly_toml["restart"][0]["policy"] == "on-failure"
    assert fly_toml["env"]["GH_DISPATCH_REPO"] == dw.DEFAULT_REPO


def test_dispatcher_dockerfile_copies_the_module_and_schedule():
    text = (ROOT / "deploy" / "dispatch" / "Dockerfile").read_text()
    assert "pipeline/jobs/dispatch_workflows.py" in text
    assert "pipeline/config/dispatch_schedule.json" in text
    assert "dispatch_workflows" in text.splitlines()[-1]
