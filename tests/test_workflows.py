"""Structural lint of the GitHub Actions workflow YAML files.

Parses each workflow with PyYAML and asserts the keys the task contract requires
(triggers, permissions, concurrency on scrape). Note the YAML 1.1 gotcha: an
unquoted ``on:`` key parses to the Python boolean ``True``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

TRIGGER_KEY_TRUE = True  # `on:` unquoted parses to boolean True under YAML 1.1


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _triggers(doc: dict) -> dict:
    # Accept either the boolean-True key (unquoted `on:`) or a literal "on".
    return doc.get(TRIGGER_KEY_TRUE, doc.get("on"))


ALL_WORKFLOWS = sorted(p.name for p in WORKFLOWS.glob("*.yml"))


def test_there_are_workflows_to_check():
    assert ALL_WORKFLOWS, "no workflow files found; the glob or the directory moved"


@pytest.mark.parametrize("name", ALL_WORKFLOWS)
def test_every_workflow_file_parses(name: str):
    """GitHub validates the whole workflows directory before starting any run,
    so one unparseable file fails every workflow in the repository at startup
    (tests, scrape, tag placement) with no job log to read. That happened on
    2026-10-13: a multi-line commit message in a ``run: |`` block of
    spec-watch.yml had an unindented line, and the daily scrape and the
    junction-tag run for #50 failed with it. The per-file tests below name
    specific workflows; this one covers whatever is in the directory."""
    try:
        doc = _load(name)
    except yaml.YAMLError as exc:
        pytest.fail(f"{name} is not valid YAML; GitHub will fail every workflow:\n{exc}")
    assert isinstance(doc, dict) and doc.get("jobs"), f"{name} parsed but defines no jobs"
    assert _triggers(doc) is not None, f"{name} has no `on:` trigger block"


@pytest.mark.parametrize("name", ALL_WORKFLOWS)
def test_shell_blocks_keep_their_indentation(name: str):
    """The exact shape that broke spec-watch.yml: a line that belongs to a
    shell string but sits at or left of the ``run: |`` indent, which ends the
    block. PyYAML rejects most such files, but a YAML parser's message does
    not say which shell line fell out; this does."""
    in_block, block_indent = False, 0
    for lineno, line in enumerate((WORKFLOWS / name).read_text().splitlines(), 1):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if stripped.startswith("run: |"):
            in_block, block_indent = True, indent
            continue
        if in_block and stripped and indent <= block_indent:
            in_block = False
            assert stripped.startswith(("-", "#")) or ":" in stripped, (
                f"{name}:{lineno}: a shell line fell out of its `run: |` block"
            )


# gh subcommands that pick their repository from the local git clone. `gh api`
# is not one: callers name the repo in the URL path.
_REPO_INFERRING_GH = re.compile(r"\bgh (issue|pr|release|label|run)\b")


@pytest.mark.parametrize("name", ALL_WORKFLOWS)
def test_gh_has_a_repository_without_a_checkout(name: str):
    """uptime.yml and dispatcher-heartbeat.yml never check out the repo, so
    every `gh issue` call failed with "not a git repository" and their alert
    issues were never opened (found 2026-10-23). A job that runs such a gh
    command must either check out the repo or set GH_REPO at workflow, job or
    step level."""
    doc = _load(name)
    for job_id, job in doc["jobs"].items():
        steps = job.get("steps") or []
        if any(str(s.get("uses", "")).startswith("actions/checkout@") for s in steps):
            continue
        for step in steps:
            if not _REPO_INFERRING_GH.search(step.get("run") or ""):
                continue
            envs = (doc.get("env") or {}, job.get("env") or {}, step.get("env") or {})
            assert any("GH_REPO" in e for e in envs), (
                f"{name}: job {job_id!r} step {step.get('name')!r} runs gh without a "
                "checkout or GH_REPO; it will fail with 'not a git repository'"
            )


@pytest.mark.parametrize(
    "name", ["scrape.yml", "watch-session.yml", "backfill.yml"]
)
def test_workflow_parses_and_has_core_keys(name: str):
    doc = _load(name)
    assert "jobs" in doc
    assert _triggers(doc) is not None
    for job in doc["jobs"].values():
        assert job["runs-on"] == "ubuntu-latest"


def test_scrape_triggers_and_concurrency():
    doc = _load("scrape.yml")
    triggers = _triggers(doc)
    assert "workflow_dispatch" in triggers
    # The Fly dispatcher is the only clock (RUNBOOK section 12); GitHub's
    # schedule: trigger fires hours late here and must not come back.
    assert "schedule" not in triggers
    assert "inject_test_action" in triggers["workflow_dispatch"]["inputs"]
    assert doc["concurrency"]["group"] == "scrape"
    assert doc["concurrency"]["cancel-in-progress"] is False
    assert doc["permissions"]["contents"] == "write"
    assert doc["permissions"]["issues"] == "write"


def test_watch_session_triggers_and_permissions():
    doc = _load("watch-session.yml")
    triggers = _triggers(doc)
    assert "workflow_dispatch" in triggers
    # The Fly dispatcher is the only clock (RUNBOOK section 12); GitHub's
    # schedule: trigger fires hours late here and must not come back.
    assert "schedule" not in triggers
    assert doc["permissions"]["issues"] == "write"


def _step_run(doc: dict, job: str, step_name: str) -> str:
    steps = doc["jobs"][job]["steps"]
    matches = [s for s in steps if s.get("name") == step_name]
    assert matches, f"step {step_name!r} not found in job {job!r}"
    return matches[0]["run"]


def test_scrape_monitor_step_fails_on_unexpected_exit_code():
    # `set +e` + captured rc must not swallow a monitor crash: only 0 and 20
    # are expected; anything else must fail the step (dark-alert guard).
    run = _step_run(_load("scrape.yml"), "scrape", "Unmatched-action monitor")
    assert 'if [ "$rc" != "0" ] && [ "$rc" != "20" ]' in run
    assert 'exit "$rc"' in run


# The document step runs its job under coreutils timeout(1), which a GitHub
# runner has and a bare macOS does not.
needs_timeout = pytest.mark.skipif(shutil.which("timeout") is None, reason="timeout(1) not installed")

DOCUMENT_STEP = "Sync documents (incremental)"


def _run_scrape_job_step(tmp_path, step: str, uv_body: str, edit=lambda run: run):
    """Runs the step's real shell (as Actions does, with -e) on a stub uv."""
    uv = tmp_path / "uv"
    uv.write_text(f"#!/bin/sh\n{uv_body}\n")
    uv.chmod(0o755)
    out = tmp_path / "out"
    out.write_text("")
    done = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", edit(_step_run(_load("scrape.yml"), "scrape", step))],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out)},
        capture_output=True,
        text=True,
    )
    return done, out.read_text()


@pytest.mark.parametrize(
    "step",
    ["Scrape live session (incremental)", pytest.param(DOCUMENT_STEP, marks=needs_timeout)],
)
@pytest.mark.parametrize("job_rc, step_rc", [(0, 0), (40, 0), (1, 1), (3, 3)])
def test_scrape_steps_let_only_a_partial_run_through(tmp_path, step, job_rc, step_rc):
    done, output = _run_scrape_job_step(tmp_path, step, f"exit {job_rc}")
    assert done.returncode == step_rc
    assert output == f"exit_code={job_rc}\n"


@needs_timeout
def test_document_sync_that_runs_out_of_time_is_a_partial_run(tmp_path):
    """timeout(1) exits 124 when it had to stop the sync. That is a partial
    run (40): what was indexed is committed and the last step turns the run
    red. Any other exit code, 124 from the scrape step included, is still a
    crash."""
    done, output = _run_scrape_job_step(tmp_path, DOCUMENT_STEP, "exit 124")
    assert (done.returncode, output) == (0, "exit_code=40\n")
    assert "::warning::" in done.stdout
    done, output = _run_scrape_job_step(tmp_path, "Scrape live session (incremental)", "exit 124")
    assert (done.returncode, output) == (124, "exit_code=124\n")

    # The limit for real, shortened from 25 minutes to one second.
    run = _step_run(_load("scrape.yml"), "scrape", DOCUMENT_STEP)
    assert run.count("timeout 1500 uv run") == 1
    done, output = _run_scrape_job_step(
        tmp_path, DOCUMENT_STEP, "sleep 30", lambda run: run.replace("timeout 1500", "timeout 1")
    )
    assert (done.returncode, output) == (0, "exit_code=40\n")


def test_partial_scrape_is_committed_then_fails_the_run():
    from pipeline.jobs.scrape_live import EXIT_PARTIAL

    assert EXIT_PARTIAL == 40  # hard-coded in scrape.yml
    steps = _load("scrape.yml")["jobs"]["scrape"]["steps"]
    by_id = {s["id"]: s for s in steps if "id" in s}
    last = steps[-1]
    # always(): the README step's failure, reported just before, must not
    # hide a partial scrape.
    assert last["if"] == (
        "always() && (steps.scrape.outputs.exit_code == '40' "
        "|| steps.documents.outputs.exit_code == '40')"
    )
    assert {"scrape", "documents", "commit"} <= set(by_id)
    assert "exit 1" in last["run"]
    assert "if" not in by_id["commit"]
    # A partial scrape must not vouch that upstream matches the data.
    report = next(s for s in steps if s.get("name", "").startswith("Report the upstream"))
    assert report["if"] == "steps.scrape.outputs.exit_code == '0'"
    # build-db.yml must not skip a run that ended red.
    build = _load("build-db.yml")
    assert _triggers(build)["workflow_run"]["types"] == ["completed"]
    assert "if" not in build["jobs"]["build"]


def test_watch_session_step_fails_on_unexpected_exit_code():
    run = _step_run(_load("watch-session.yml"), "watch", "Watch session")
    assert 'if [ "$rc" != "0" ] && [ "$rc" != "10" ]' in run
    assert 'exit "$rc"' in run


def test_dispatcher_heartbeat_runs_on_githubs_clock_and_watches_dispatched_runs():
    """The dispatcher's liveness alert. It is the one workflow allowed a
    GitHub ``schedule:`` block (a day late is fine for it), it counts only
    ``workflow_dispatch`` runs of its witness (a manual run must not vouch
    for a dead dispatcher), and it goes red while the dispatcher is silent."""
    doc = _load("dispatcher-heartbeat.yml")
    triggers = _triggers(doc)
    assert "schedule" in triggers and "workflow_dispatch" in triggers
    assert "pull_request" not in triggers and "pull_request_target" not in triggers
    assert doc["permissions"] == {"actions": "read", "issues": "write"}
    assert doc["env"]["WITNESS_WORKFLOW"] == "uptime.yml"
    look = _step_run(doc, "heartbeat", "Look for a recent dispatched run of the witness workflow")
    assert "-f event=workflow_dispatch" in look
    assert "created=" in look and "LOOKBACK_HOURS" in look
    fail = _step_run(doc, "heartbeat", "Fail the run while the dispatcher is silent")
    assert "exit 1" in fail


def test_backfill_requires_session_ordinal_input():
    doc = _load("backfill.yml")
    triggers = _triggers(doc)
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert "session_ordinal" in inputs
    assert inputs["session_ordinal"]["required"] is True
    assert doc["permissions"]["contents"] == "write"


def _step(doc: dict, job: str, step_name: str) -> dict:
    matches = [s for s in doc["jobs"][job]["steps"] if s.get("name") == step_name]
    assert matches, f"step {step_name!r} not found in job {job!r}"
    return matches[0]


def test_build_db_triggers_cover_token_pushes():
    """Merges arrive as `push`; the scrape's and backfill's data commits do
    NOT (they push with the workflow token, which starts no workflows), so
    the build must also run when those workflows complete. The names are
    read from the workflow files: renaming one would otherwise silently
    stop every data commit from being built."""
    doc = _load("build-db.yml")
    triggers = _triggers(doc)
    assert triggers["push"]["branches"] == ["main"]
    producers = {_load(name)["name"] for name in ("scrape.yml", "backfill.yml")}
    assert set(triggers["workflow_run"]["workflows"]) == producers
    assert triggers["workflow_run"]["types"] == ["completed"]
    assert triggers["workflow_run"]["branches"] == ["main"]
    assert "workflow_dispatch" in triggers
    assert "schedule" not in triggers  # event-driven; not the dispatcher's business
    assert doc["concurrency"] == {"group": "build-db", "cancel-in-progress": True}
    assert doc["permissions"] == {"contents": "write"}
    checkout = doc["jobs"]["build"]["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == "main"


def test_build_db_publishes_db_before_descriptor_and_pings_after():
    doc = _load("build-db.yml")
    publish = _step_run(doc, "build", "Publish the artifact")
    assert publish.index("outputs.asset") < publish.index("outputs.descriptor") < publish.index(
        "latest.json"
    )
    # A partial-corpus DB must never be published as fresh: the text-pack
    # fetch fails the job, unlike the deploy entrypoint's best-effort fetch.
    packs = _step(doc, "build", "Fetch text packs")
    assert "||" not in packs["run"] and "GITHUB_TOKEN" in packs["env"]
    ping = _step(doc, "build", "Ping MCP server to refresh")
    assert ping["if"] == "steps.publish.outcome == 'success'"
    assert "MCP_REFRESH_URL" in ping["env"]["URL"]
    skip = _step_run(doc, "build", "Skip if this commit is already published")
    assert "published=true" in skip and "published=false" in skip
    prune = _step_run(doc, "build", "Prune old artifacts")
    assert 'select(.name != "latest.json")' in prune


def test_scrape_no_longer_pings_the_server_itself():
    """The ping moved to build-db.yml so the server is only told to refresh
    once the artifact for the new commit exists (issue #4). The scrape still
    reports its upstream check, to /checked, never to /refresh itself."""
    doc = _load("scrape.yml")
    steps = doc["jobs"]["scrape"]["steps"]
    names = [s.get("name") for s in steps]
    assert "Ping MCP server to refresh" not in names
    for step in steps:
        if "MCP_REFRESH_URL" in str(step):
            assert step["name"] == "Report the upstream check to the MCP server"
            assert '"${URL%/refresh}/checked"' in step["run"]
            assert '"$URL"' not in step["run"].replace('case "$URL"', "")
    assert "Ping MCP server to refresh" in [
        s.get("name") for s in _load("build-db.yml")["jobs"]["build"]["steps"]
    ]


def test_scrape_reports_the_upstream_check_last():
    """The /checked report names the data tree left on main, so it must run
    after the commit-and-push step, and the time it reports is captured
    before the scrape reads upstream."""
    names = [s.get("name") for s in _load("scrape.yml")["jobs"]["scrape"]["steps"]]
    report = names.index("Report the upstream check to the MCP server")
    assert report > names.index("Commit and push data changes")
    assert names.index("Note when upstream was read") < names.index(
        "Scrape live session (incremental)"
    )


def test_parity_carries_its_divergence_report_to_the_next_run():
    """The undated-field lag rule (tests/parity/confirm.py) needs the previous
    run's report: restored before the comparison, saved after it even when the
    comparison fails, from the path the test reads and writes."""
    steps = _load("parity.yml")["jobs"]["parity"]["steps"]
    names = [s.get("name") for s in steps]
    restore = steps[names.index("Restore the previous run's divergence report")]
    compare = steps[names.index("Compare upstream with the MCP server")]
    save = steps[names.index("Keep this run's divergence report for the next run")]
    assert steps.index(restore) < steps.index(compare) < steps.index(save)

    assert restore["uses"].startswith("actions/cache/restore@")
    assert save["uses"].startswith("actions/cache/save@")
    assert restore["with"]["path"] == save["with"]["path"]
    # A cache key is write-once: unique per run to save, prefix-matched to
    # restore the newest one.
    assert "github.run_id" in save["with"]["key"]
    assert save["with"]["key"].startswith(restore["with"]["restore-keys"])
    assert "always()" in save["if"]

    state_dir = restore["with"]["path"]
    env = compare["env"]
    assert env["MT_LEG_PARITY_PREVIOUS"] == env["MT_LEG_PARITY_REPORT"]
    assert env["MT_LEG_PARITY_REPORT"].startswith(f"{state_dir}/")
    assert "UNCONFIRMED" in compare["run"]


def test_uptime_alerts_on_the_artifact_fallback():
    """How an operator learns the artifact path degraded: a second issue from
    the same off-box probe, keyed on the provenance /healthz reports."""
    doc = _load("uptime.yml")
    assert doc["env"]["FALLBACK_ISSUE_TITLE"] == "DB artifact path fell back to a local rebuild"
    probe = _step_run(doc, "probe", "Probe /healthz")
    for key in ("last_refresh.status", "last_local_build.at", "last_local_build.reason", "db_source"):
        assert key in probe
    decide = _step_run(doc, "probe", "Decide on the artifact path")
    assert "FALLBACK_WINDOW_SECONDS" in decide
    assert "artifact_pending|artifact_failed|pull_failed|head_unknown)" in decide
    assert "ARTIFACT_GRACE_SECONDS" in decide
    assert "artifact_schema_mismatch" in decide
    opener = _step(doc, "probe", "Open or append the fallback issue")
    assert opener["if"] == "steps.artifact.outputs.fallback == 'true'"
    assert "build-db.yml" in opener["run"]
    closer = _step(doc, "probe", "Close the fallback issue on recovery")
    assert closer["if"] == "steps.artifact.outputs.fallback == 'false'"
    fail = _step(doc, "probe", "Fail the run when unhealthy")
    assert "steps.artifact.outputs.fallback == 'true'" in fail["if"]


# --- uptime.yml: stuck clients -------------------------------------------
# The shell is executed against stub `curl` and `gh`: a failing gh call once
# left these runs green, which no string check on the YAML would show.

needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")


@pytest.fixture
def run_uptime_step(tmp_path):
    doc = _load("uptime.yml")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def stub(name, body):
        path = bin_dir / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n")
        path.chmod(0o755)

    def run(step, *, code="200", stats=None, open_issue="", token="t", **env):
        (tmp_path / "canned.json").write_text(
            stats if isinstance(stats, str) else json.dumps(stats)
        )
        stub("curl", f"cp canned.json auth-stats.json; printf '%s' {code}")
        stub("gh", f'echo "$*" >> gh.log; [ "$2" = list ] && echo "{open_issue}"; exit 0')
        output = tmp_path / "output"
        output.write_text("")
        gh_log = tmp_path / "gh.log"
        gh_log.write_text("")
        script = re.sub(r"\$\{\{.*?\}\}", "X", _step_run(doc, "probe", step))
        done = subprocess.run(
            ["bash", "-e", "-c", script],
            cwd=tmp_path,
            env={
                **{k: str(v) for k, v in doc["env"].items()},
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "GITHUB_OUTPUT": str(output),
                "TOKEN": token,
                **env,
            },
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return outputs, done.stdout, gh_log.read_text()

    return run


def _stats(*throttled):
    return {
        "since": "2027-01-01T00:00:00Z",
        "rejected": 99,
        "throttled": [
            {"client": "203.0.113.7", "for_seconds": s, "rejected": r} for s, r in throttled
        ],
    }


@needs_jq
@pytest.mark.parametrize(
    "throttled, stuck, longest, rejected",
    [
        ([], "0", "0", "0"),
        ([(3600, 5)], "0", "0", "0"),
        ([(9000, 40), (3601, 2), (10, 7)], "2", "9000", "42"),
    ],
)
def test_uptime_counts_stuck_clients_without_naming_them(
    run_uptime_step, throttled, stuck, longest, rejected
):
    out, log, _ = run_uptime_step("Check for stuck clients", stats=_stats(*throttled))
    assert (out["stuck"], out["longest"], out["stuck_rejected"]) == (stuck, longest, rejected)
    assert "203.0.113.7" not in log


@needs_jq
@pytest.mark.parametrize(
    "kwargs, misconfigured",
    [
        ({"code": "403"}, True),
        ({"code": "401"}, True),
        ({"code": "404"}, False),  # image from before the endpoint
        ({"code": "503"}, False),
        ({"code": "200", "stats": "not json"}, False),
        ({"code": "200", "stats": {}}, False),
        ({"token": ""}, False),
    ],
)
def test_uptime_stuck_client_check_never_concludes_from_a_bad_answer(
    run_uptime_step, kwargs, misconfigured
):
    out, log, _ = run_uptime_step("Check for stuck clients", **kwargs)
    assert "stuck" not in out  # so neither the open nor the close step runs
    assert (out.get("misconfigured") == "true") is misconfigured
    assert ("::error::" if misconfigured else "::warning::") in log


def test_uptime_opens_the_stuck_client_issue_once(run_uptime_step, tmp_path):
    env = {"STUCK": "1", "LONGEST": "9000", "STUCK_REJECTED": "40"}
    _, _, gh = run_uptime_step("Open the stuck-client issue", **env)
    assert "issue create" in gh
    body = (tmp_path / "throttle-body.md").read_text()
    assert "1 client(s)" in body and "9000s" in body and "`/auth-stats`" in body
    _, _, gh = run_uptime_step("Open the stuck-client issue", open_issue="12", **env)
    assert "issue list" in gh
    assert "issue create" not in gh and "issue comment" not in gh


def test_uptime_closes_the_stuck_client_issue(run_uptime_step):
    _, _, gh = run_uptime_step("Close the stuck-client issue", open_issue="12")
    assert "issue close 12" in gh
    _, _, gh = run_uptime_step("Close the stuck-client issue")
    assert "issue list" in gh and "issue close" not in gh


def test_uptime_stuck_client_wiring():
    doc = _load("uptime.yml")
    assert _step(doc, "probe", "Open the stuck-client issue")["if"] == (
        "steps.throttle.outputs.stuck != '' && steps.throttle.outputs.stuck != '0'"
    )
    assert _step(doc, "probe", "Close the stuck-client issue")["if"] == (
        "steps.throttle.outputs.stuck == '0'"
    )
    verdict = _step(doc, "probe", "Fail the run when unhealthy")["if"]
    assert "steps.throttle.outputs.misconfigured == 'true'" in verdict
    assert "stuck" not in verdict  # a stranger must not be able to fail the run
    # The probe's token must be allowed to read the endpoint it calls.
    fly = (WORKFLOWS.parents[1] / "fly.toml").read_text()
    assert re.search(r'MT_LEG_AUTH_STATS_CLIENTS = ".*\bgithub-actions\b.*"', fly)


# --- uptime.yml: the probe, run offline -------------------------------------
# Every step of the job is run in order against a stub `curl` and a stub `gh`
# that answers from canned JSON through the step's own --jq program, with each
# step's outputs handed to the next and each `if:` evaluated, the way the
# runner does it. The decisions depend on how four steps fit together (an
# output renamed in one and not in the other reads as empty, not as an
# error), which no test of one step alone would show.

needs_probe_tools = pytest.mark.skipif(
    shutil.which("jq") is None
    or subprocess.run(
        ["date", "-u", "-d", "2027-01-04T00:00:00Z", "+%s"], capture_output=True
    ).returncode
    != 0,
    reason="jq or GNU date not installed",
)

SERVED = "a" * 40  # the commit /healthz reports
MAIN = "b" * 40
HEALTH_TITLE = "MCP server health check failing"
FALLBACK_TITLE = "DB artifact path fell back to a local rebuild"
HEALTH_ISSUE, FALLBACK_ISSUE = 9, 12
VERDICT_STEP = "Fail the run when unhealthy"

_UPTIME_CURL = r"""#!/usr/bin/env bash
# The /healthz probe: the body, then the status code its -w asks for.
if [ ! -f healthz.json ]; then
  echo "curl: (7) Failed to connect" >&2
  printf '\n000'
  exit 7
fi
cat healthz.json
printf '\n200'
"""

_UPTIME_GH = r"""#!/usr/bin/env bash
echo "$*" >> gh.log
prog=.
prev=
for arg in "$@"; do
  if [ "$prev" = "--jq" ]; then prog="$arg"; fi
  prev="$arg"
done
answer() {
  # A missing file is the API failing, the way gh does it: the error body on
  # stdout, a message on stderr, exit 1.
  if [ ! -f "$1" ]; then
    echo '{"message":"Not Found","status":"404"}'
    echo "gh: Not Found (HTTP 404)" >&2
    exit 1
  fi
  jq -r "$prog" "$1"
}
case "$1 $2" in
  "issue list") jq -r "$prog" issues.json ;;
  "issue view") jq -r "$prog" "issue-$3.json" ;;
  api\ *)
    case "$*" in
      *"/commits/main "*) answer main.json ;;
      *"/compare/"*) answer compare.json ;;
      *"/actions/workflows/scrape.yml/runs "*) answer runs.json ;;
      *) echo "unexpected gh api call: $*" >&2; exit 64 ;;
    esac ;;
  *) exit "${GH_WRITE_RC:-0}" ;;
esac
"""


def _ago(**delta) -> str:
    moment = datetime.now(timezone.utc) - timedelta(**delta)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _healthz(commit=SERVED, built=None, **last_refresh) -> dict:
    """``built``: how long ago the served DB was built (default 5 minutes)."""
    built_at = datetime.now(timezone.utc) - (built or timedelta(minutes=5))
    return {
        "status": "ok",
        "git_commit": commit,
        "built_at": built_at.isoformat(),  # as pipeline.db.build writes it
        "rebuilding": False,
        "db_source": "auto",
        "last_refresh": {"status": "installed", "commit": commit, **last_refresh},
        "last_local_build": None,
    }


def _main(tip=None) -> dict:
    """main's tip, ``tip`` old (default 5 minutes: a data commit just landed)."""
    date = _ago(seconds=(tip or timedelta(minutes=5)).total_seconds())
    return {"sha": MAIN, "commit": {"committer": {"date": date}}}


def _compare(ahead_by: int, oldest: timedelta) -> dict:
    """GitHub's answer for SERVED...MAIN with per_page=1: the number of
    commits main is ahead by, and the oldest of them only."""
    date = _ago(seconds=oldest.total_seconds())
    return {
        "status": "ahead",
        "ahead_by": ahead_by,
        "behind_by": 0,
        "commits": [{"sha": "c" * 40, "commit": {"committer": {"date": date}}}],
    }


def _runs(*runs: tuple[str, int]) -> dict:
    """Completed scrape runs, newest first: (conclusion, minutes since start)."""
    return {
        "workflow_runs": [
            {
                "status": "completed",
                "conclusion": conclusion,
                "created_at": _ago(minutes=minutes),
                "run_started_at": _ago(minutes=minutes),
            }
            for conclusion, minutes in runs
        ]
    }


GREEN_RUNS = (("success", 7), ("success", 37), ("success", 67), ("success", 97))


def _if(cond: str, outputs: dict) -> bool:
    """The only `if:` shape uptime.yml uses: comparisons of a step output
    with a literal, joined by && within ||."""

    def term(text: str) -> bool:
        step, key, op, want = re.fullmatch(
            r"steps\.(\w+)\.outputs\.(\w+) (==|!=) '(.*)'", text.strip()
        ).groups()
        return (outputs.get(step, {}).get(key, "") == want) == (op == "==")

    return any(all(term(t) for t in alt.split("&&")) for alt in cond.split("||"))


def _read_outputs(text: str) -> dict:
    """$GITHUB_OUTPUT as the runner reads it: `key=value` lines and
    `key<<DELIMITER` blocks. Any other line fails the step there."""
    out: dict[str, str] = {}
    lines = iter(text.splitlines())
    for line in lines:
        key, heredoc, delimiter = line.partition("<<")
        if heredoc and "=" not in key:
            block = []
            for more in lines:
                if more == delimiter:
                    break
                block.append(more)
            out[key] = "\n".join(block)
            continue
        assert "=" in line, f"Invalid format {line!r}"
        key, _, value = line.partition("=")
        out[key] = value
    return out


class _Probe:
    def __init__(self, tmp_path, outputs, ran, failed, log):
        self.outputs, self.ran, self.failed, self.log = outputs, ran, failed, log
        self.gh = (tmp_path / "gh.log").read_text()
        self._dir = tmp_path

    def body(self, name: str) -> str:
        return (self._dir / name).read_text()

    @property
    def reasons(self) -> str:
        return self.outputs["decide"].get("reasons", "")

    @property
    def issue_calls(self) -> list[str]:
        """The gh calls that change an issue."""
        return [
            line
            for line in self.gh.splitlines()
            if line.startswith("issue ") and line.split()[1] in ("create", "comment", "close")
        ]


@pytest.fixture
def uptime(tmp_path):
    doc = _load("uptime.yml")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("curl", _UPTIME_CURL), ("gh", _UPTIME_GH)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)

    def run(
        *,
        healthz=None,
        main=None,
        compare=None,
        runs=GREEN_RUNS,
        issues=None,
        unreadable=(),
        **env,
    ) -> _Probe:
        """``healthz``: the body, or False for a server that does not answer.
        ``main``, ``compare``, ``runs``: the API's answers, or False for a
        call that fails. ``issues``: the open alert issues by number, each as
        ``gh issue view --json body,comments`` returns it."""
        answers = {
            "healthz.json": _healthz() if healthz is None else healthz,
            "main.json": _main() if main is None else main,
            "compare.json": False if compare is None else compare,
            "runs.json": _runs(*runs) if runs is not False else False,
        }
        for name, answer in answers.items():
            path = tmp_path / name
            path.unlink(missing_ok=True)
            if answer is not False:
                path.write_text(answer if isinstance(answer, str) else json.dumps(answer))
        # Same-titled issues from someone else are always there to be ignored.
        listed = [
            {"number": 7, "title": HEALTH_TITLE, "author": {"login": "stranger"}},
            {"number": 8, "title": FALLBACK_TITLE, "author": {"login": "stranger"}},
        ]
        titles = {HEALTH_ISSUE: HEALTH_TITLE, FALLBACK_ISSUE: FALLBACK_TITLE}
        for number, issue in (issues or {}).items():
            listed.append({"number": number, "title": titles[number], "author": {"login": BOT}})
            (tmp_path / f"issue-{number}.json").write_text(
                "not json" if number in unreadable else json.dumps(issue)
            )
        (tmp_path / "issues.json").write_text(json.dumps(listed))
        (tmp_path / "gh.log").write_text("")

        def expr(text: str, outputs: dict) -> str:
            def value(match: re.Match) -> str:
                step = re.fullmatch(r"steps\.(\w+)\.outputs\.(\w+)", match.group(1))
                if step:
                    return outputs.get(step.group(1), {}).get(step.group(2), "")
                return "" if match.group(1).startswith("secrets.") else "X"

            return re.sub(r"\$\{\{\s*(.*?)\s*\}\}", value, text)

        outputs: dict[str, dict] = {}
        ran, failed, log = [], None, ""
        output = tmp_path / "output"
        for step in doc["jobs"]["probe"]["steps"]:
            if "if" in step and not _if(step["if"], outputs):
                continue
            output.write_text("")
            done = subprocess.run(
                ["bash", "-e", "-c", expr(step["run"], outputs)],  # the runner's default shell
                cwd=tmp_path,
                env={
                    **{k: expr(str(v), outputs) for k, v in doc["env"].items()},
                    **{k: expr(str(v), outputs) for k, v in (step.get("env") or {}).items()},
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "GITHUB_OUTPUT": str(output),
                    **env,
                },
                capture_output=True,
                text=True,
            )
            ran.append(step["name"])
            log += done.stdout
            if "id" in step:
                outputs[step["id"]] = _read_outputs(output.read_text())
            if done.returncode != 0:
                failed = step["name"]  # no later step has always() or failure()
                break
        return _Probe(tmp_path, outputs, ran, failed, log)

    return run


@needs_probe_tools
def test_uptime_is_quiet_when_the_server_is_on_mains_tip(uptime):
    probe = uptime(healthz=_healthz(commit=MAIN))
    assert probe.failed is None
    assert probe.outputs["fresh"] == {"main_sha": MAIN, "behind_by": "0", "behind_age": "0"}
    assert probe.outputs["decide"] == {"healthy": "true"}
    assert probe.outputs["artifact"] == {"fallback": "false"}
    assert "/compare/" not in probe.gh  # main is read once and that is all
    assert probe.gh.count("/commits/main ") == 1
    assert probe.issue_calls == []

    # The same probe is what closes an alert that is open.
    old = {"body": "from before there were markers", "comments": []}
    probe = uptime(
        healthz=_healthz(commit=MAIN), issues={HEALTH_ISSUE: old, FALLBACK_ISSUE: old}
    )
    assert probe.failed is None
    assert [c.split("--body")[0].strip() for c in probe.issue_calls] == [
        f"issue comment {HEALTH_ISSUE}",
        f"issue close {HEALTH_ISSUE}",
        f"issue comment {FALLBACK_ISSUE}",
        f"issue close {FALLBACK_ISSUE}",
    ]


@needs_probe_tools
def test_uptime_measures_how_long_the_server_has_been_behind(uptime):
    """With a data commit every 30 minutes main's tip is never old, so the
    age of the tip says nothing. The clock is the oldest commit on main that
    the server lacks."""
    # One commit behind for 20 minutes: a build and an install in progress,
    # or one lost build that the next commit's artifact repairs.
    probe = uptime(compare=_compare(1, timedelta(minutes=20)))
    assert probe.failed is None and probe.outputs["decide"] == {"healthy": "true"}
    assert probe.outputs["fresh"]["behind_by"] == "1"
    assert 1190 <= int(probe.outputs["fresh"]["behind_age"]) <= 1260
    assert f"/compare/{SERVED}...{MAIN}?per_page=1" in probe.gh
    assert probe.issue_calls == []

    # Six commits and three hours behind while main's tip is five minutes
    # old: the case the tip's age could never report.
    probe = uptime(main=_main(tip=timedelta(minutes=5)), compare=_compare(6, timedelta(hours=3)))
    assert probe.failed == VERDICT_STEP
    assert probe.outputs["decide"]["healthy"] == "false"
    assert probe.outputs["decide"]["kinds"] == "behind"
    assert f"server is on {SERVED}, 6 commit(s) behind main {MAIN}" in probe.reasons
    assert "(> 4500s)" in probe.reasons
    assert probe.issue_calls == [f"issue create --title {HEALTH_TITLE} --body-file issue-body.md"]
    body = probe.body("issue-body.md")
    assert probe.reasons.strip() in body
    assert body.rstrip().endswith("<!-- reasons:behind -->")
    # Installed and merely behind: nothing to say about the artifact path.
    assert probe.outputs["artifact"] == {"fallback": "false"}


@needs_probe_tools
def test_uptime_survives_a_compare_that_has_no_answer(uptime):
    """GitHub does not know the served commit (a rewritten history), or the
    call failed. The step must not fail, because the steps after it are the
    alert; the age of the served DB stands in for the time behind."""
    # A server a few minutes behind and one failed call: quiet.
    probe = uptime(healthz=_healthz(built=timedelta(minutes=20)), compare=False)
    assert probe.failed is None and probe.outputs["decide"] == {"healthy": "true"}
    assert probe.outputs["fresh"]["behind_by"] == "unknown"
    assert 1190 <= int(probe.outputs["fresh"]["behind_age"]) <= 1260
    assert "::warning::could not compare the served commit with main" in probe.log
    assert probe.issue_calls == []

    # The same for three hours: reported, and it says what could not be done.
    probe = uptime(healthz=_healthz(built=timedelta(hours=3)), compare=False)
    assert probe.failed == VERDICT_STEP
    assert probe.outputs["decide"]["kinds"] == "behind"
    assert "could not be compared with main" in probe.reasons
    assert "the DB it serves was built" in probe.reasons
    assert len(probe.issue_calls) == 1 and probe.issue_calls[0].startswith("issue create")

    # A commit that is not a commit id never reaches the URL.
    probe = uptime(
        healthz=_healthz(commit="main/../../x", built=timedelta(hours=3)),
        compare=_compare(1, timedelta(minutes=1)),
    )
    assert "/compare/" not in probe.gh
    assert probe.outputs["decide"]["kinds"] == "behind"

    # An answer that is no measure (the server is ahead of main, or on a
    # branch with nothing of main's missing) is no answer either.
    odd = {"status": "behind", "ahead_by": 0, "behind_by": 4, "commits": []}
    probe = uptime(healthz=_healthz(built=timedelta(hours=3)), compare=odd)
    assert probe.outputs["fresh"]["behind_by"] == "unknown"
    assert probe.outputs["decide"]["kinds"] == "behind"


@needs_probe_tools
def test_uptime_neither_opens_nor_closes_on_what_it_could_not_check(uptime):
    """main could not be read, or the Actions API did not answer. That is no
    reason for an alert and no proof of recovery: the run is red, so that a
    lookup which never works is noticed, and the issue is left alone."""
    open_issue = {HEALTH_ISSUE: {"body": "x\n<!-- reasons:behind -->", "comments": []}}
    for broken in ({"main": False}, {"runs": False}):
        probe = uptime(issues=open_issue, compare=_compare(1, timedelta(minutes=5)), **broken)
        assert probe.failed == VERDICT_STEP, broken
        assert probe.outputs["decide"] == {"inconclusive": "true", "healthy": "unknown"}, broken
        assert "::error::could not check whether the" in probe.log, broken
        assert probe.issue_calls == [], broken
        # Every step still ran: the ones that alert were skipped by their
        # own `if:`, not by a step that failed before them.
        assert "Decide on the artifact path" in probe.ran and "Check for stuck clients" in probe.ran

    # What could be checked is still reported.
    probe = uptime(healthz=False, main=False, runs=False)
    assert probe.failed == VERDICT_STEP
    assert probe.outputs["decide"]["healthy"] == "false"
    assert probe.outputs["decide"]["kinds"] == "unreachable,status"
    assert probe.outputs["decide"]["inconclusive"] == "true"
    assert len(probe.issue_calls) == 1 and probe.issue_calls[0].startswith("issue create")


@needs_probe_tools
@pytest.mark.parametrize(
    "runs, kinds",
    [
        (GREEN_RUNS, None),
        # Dispatches stopped, or runs no longer finish.
        ((("success", 180), ("success", 210), ("success", 240), ("success", 270)), "scrape-stale"),
        # One run at its 60-minute timeout with the next queued behind it.
        ((("success", 67), ("success", 97), ("success", 127), ("success", 157)), None),
        # Red on purpose: data committed, then something reported.
        ((("failure", 7), ("failure", 37), ("success", 67), ("success", 97)), None),
        ((("failure", 7), ("failure", 37), ("failure", 67), ("success", 97)), None),
        ((("failure", 7), ("cancelled", 37), ("failure", 67), ("failure", 97)), "scrape-failing"),
        # Too few runs to call it a pattern.
        ((("failure", 7), ("failure", 37), ("failure", 67)), None),
        (
            (("failure", 180), ("failure", 210), ("failure", 240), ("failure", 270)),
            "scrape-stale,scrape-failing",
        ),
        ((), "scrape-stale"),
    ],
)
def test_uptime_watches_the_scrape(uptime, runs, kinds):
    probe = uptime(healthz=_healthz(commit=MAIN), runs=runs)
    assert "-f branch=main -f status=completed -F per_page=4" in probe.gh
    assert probe.outputs["scrape"]["runs"] == str(len(runs))
    if kinds is None:
        assert probe.failed is None and probe.outputs["decide"] == {"healthy": "true"}
        assert probe.issue_calls == []
        return
    assert probe.failed == VERDICT_STEP
    assert probe.outputs["decide"]["kinds"] == kinds
    if "scrape-stale" in kinds and runs:
        assert "no recent scrape" in probe.reasons and "(> 5400s)" in probe.reasons
    if "scrape-failing" in kinds:
        listed = ",".join(conclusion for conclusion, _ in runs)
        assert f"the last four scrape runs all failed ({listed}, newest first)" in probe.reasons
    assert probe.issue_calls == [f"issue create --title {HEALTH_TITLE} --body-file issue-body.md"]
    assert "/actions/workflows/scrape.yml" in probe.body("issue-body.md")


@needs_probe_tools
@pytest.mark.parametrize(
    "status, says",
    [
        ("artifact_pending", "no usable artifact has been published"),
        ("artifact_failed", "no usable artifact has been published"),
        ("pull_failed", "it cannot pull main"),
        ("head_unknown", "it cannot read its own checkout"),
    ],
)
def test_uptime_reports_a_refresh_that_gets_nowhere(uptime, status, says):
    """pull_failed and head_unknown used to match no case at all, and the
    two artifact statuses were gated on the age of main's tip."""
    stuck = _healthz(
        built=timedelta(hours=3), status=status, error="HTTP 503\nfrom the release API"
    )
    # Normal for a few minutes after a commit, or after one failed pull.
    probe = uptime(healthz=stuck, compare=_compare(1, timedelta(minutes=20)))
    assert probe.failed is None and probe.outputs["artifact"] == {"fallback": "false"}
    assert probe.issue_calls == []

    probe = uptime(healthz=stuck, compare=_compare(6, timedelta(hours=3)))
    assert probe.failed == VERDICT_STEP
    assert probe.outputs["artifact"]["fallback"] == "true"
    assert probe.outputs["artifact"]["kinds"] == status
    reasons = probe.outputs["artifact"]["reasons"]
    assert f"last refresh is `{status}` and the server has been behind main" in reasons
    assert says in reasons
    assert "(> 4500s)" in reasons and "(HTTP 503 from the release API)" in reasons
    # Both issues, from one probe: that it is stuck, and why.
    assert probe.issue_calls == [
        f"issue create --title {HEALTH_TITLE} --body-file issue-body.md",
        f"issue create --title {FALLBACK_TITLE} --body-file fallback-body.md",
    ]
    assert probe.body("fallback-body.md").rstrip().endswith(f"<!-- reasons:{status} -->")

    # How long it has been behind is not known: leave the issue alone.
    open_issue = {FALLBACK_ISSUE: {"body": f"x\n<!-- reasons:{status} -->", "comments": []}}
    probe = uptime(healthz=stuck, main=False, issues=open_issue)
    assert probe.outputs["artifact"] == {"fallback": "unknown"}
    assert probe.failed == VERDICT_STEP and probe.issue_calls == []


@needs_probe_tools
def test_uptime_reports_a_server_with_no_db_that_waits_for_an_artifact(uptime):
    """Nothing is served, so there is no commit to compare. What the server
    lacks is at least main's tip, and the age of that is the clock, as it
    was before."""
    waiting = {
        "status": "building",
        "rebuilding": False,
        "db_source": "artifact",
        "last_refresh": {"status": "artifact_pending", "commit": MAIN, "head_age": 10800},
        "last_local_build": None,
    }
    probe = uptime(healthz=waiting, main=_main(tip=timedelta(minutes=5)))
    assert probe.failed is None
    assert probe.outputs["decide"] == {"healthy": "true"}  # the honest first-build state
    assert probe.outputs["artifact"] == {"fallback": "false"}
    assert "/compare/" not in probe.gh

    probe = uptime(healthz=waiting, main=_main(tip=timedelta(hours=3)))
    assert probe.failed == VERDICT_STEP
    assert probe.outputs["decide"] == {"healthy": "true"}
    assert probe.outputs["artifact"]["kinds"] == "artifact_pending"
    assert "the server serves no DB while main's tip" in probe.outputs["artifact"]["reasons"]
    assert probe.issue_calls == [
        f"issue create --title {FALLBACK_TITLE} --body-file fallback-body.md"
    ]


@needs_probe_tools
def test_uptime_still_reports_a_fallback_build_and_a_schema_mismatch(uptime):
    built_here = _healthz(commit=MAIN)
    built_here["last_local_build"] = {
        "at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        "commit": MAIN,
        "reason": "artifact_overdue",
    }
    probe = uptime(healthz=built_here)
    assert probe.failed == VERDICT_STEP
    assert probe.outputs["decide"] == {"healthy": "true"}
    assert probe.outputs["artifact"]["kinds"] == "local-build"
    assert "reason: `artifact_overdue`" in probe.outputs["artifact"]["reasons"]

    # A time that cannot be read is a warning, not a failed step.
    built_here["last_local_build"]["at"] = "yesterday-ish?"
    probe = uptime(healthz=built_here)
    assert probe.failed is None and "::warning::last_local_build.at" in probe.log

    mismatch = _healthz(
        commit=MAIN, status="artifact_schema_mismatch", error="schema 9, image expects 8"
    )
    probe = uptime(healthz=mismatch)
    assert probe.failed == VERDICT_STEP
    assert probe.outputs["artifact"]["kinds"] == "artifact_schema_mismatch"
    assert "(schema 9, image expects 8)" in probe.outputs["artifact"]["reasons"]


@needs_probe_tools
def test_uptime_comments_once_per_distinct_set_of_reasons(uptime):
    """An open alert used to take a comment from every probe, 48 a day."""
    behind = {"compare": _compare(6, timedelta(hours=3))}
    stale = (("success", 180), ("success", 210), ("success", 240), ("success", 270))

    # The probe that opens the issue leaves the marker in its body.
    probe = uptime(**behind)
    assert probe.issue_calls == [f"issue create --title {HEALTH_TITLE} --body-file issue-body.md"]
    opened = {"body": probe.body("issue-body.md"), "comments": []}
    assert opened["body"].rstrip().endswith("<!-- reasons:behind -->")

    # The same reasons half an hour later, with other numbers in them: quiet.
    later = _compare(7, timedelta(hours=3, minutes=30))
    probe = uptime(compare=later, issues={HEALTH_ISSUE: opened})
    assert probe.failed == VERDICT_STEP  # still red
    assert f"issue view {HEALTH_ISSUE}" in probe.gh and probe.issue_calls == []
    assert "already reports these reasons" in probe.log

    # A reason is added: one comment.
    probe = uptime(**behind, runs=stale, issues={HEALTH_ISSUE: opened})
    assert probe.issue_calls == [f"issue comment {HEALTH_ISSUE} --body-file issue-body.md"]
    both = probe.body("issue-body.md")
    assert both.rstrip().endswith("<!-- reasons:behind,scrape-stale -->")
    commented = {**opened, "comments": [_comment(both)]}
    probe = uptime(**behind, runs=stale, issues={HEALTH_ISSUE: commented})
    assert probe.issue_calls == []

    # Back to the first set: the newest marker decides, not any marker.
    probe = uptime(**behind, issues={HEALTH_ISSUE: commented})
    assert probe.issue_calls == [f"issue comment {HEALTH_ISSUE} --body-file issue-body.md"]

    # Anyone can comment on a public repository; a pasted marker is not read.
    pasted = {**opened, "comments": [_comment("<!-- reasons:behind,scrape-stale -->", "stranger")]}
    probe = uptime(**behind, runs=stale, issues={HEALTH_ISSUE: pasted})
    assert probe.issue_calls == [f"issue comment {HEALTH_ISSUE} --body-file issue-body.md"]

    # An issue that cannot be read, or one from before there were markers,
    # gets the comment.
    probe = uptime(**behind, issues={HEALTH_ISSUE: opened}, unreadable={HEALTH_ISSUE})
    assert probe.issue_calls == [f"issue comment {HEALTH_ISSUE} --body-file issue-body.md"]
    probe = uptime(**behind, issues={HEALTH_ISSUE: {"body": "no marker here", "comments": []}})
    assert probe.issue_calls == [f"issue comment {HEALTH_ISSUE} --body-file issue-body.md"]

    # The artifact issue works the same way.
    pending = _healthz(built=timedelta(hours=3), status="artifact_pending")
    seen = {"body": "x\n<!-- reasons:behind -->", "comments": []}
    waiting = {"body": "x\n<!-- reasons:artifact_pending -->", "comments": []}
    probe = uptime(healthz=pending, **behind, issues={HEALTH_ISSUE: seen, FALLBACK_ISSUE: waiting})
    assert probe.issue_calls == []
    failed = _healthz(built=timedelta(hours=3), status="artifact_failed", error="sha256 mismatch")
    probe = uptime(healthz=failed, **behind, issues={HEALTH_ISSUE: seen, FALLBACK_ISSUE: waiting})
    assert probe.issue_calls == [f"issue comment {FALLBACK_ISSUE} --body-file fallback-body.md"]
    assert probe.body("fallback-body.md").rstrip().endswith("<!-- reasons:artifact_failed -->")


@needs_probe_tools
def test_uptime_alert_that_cannot_be_posted_fails_the_run(uptime):
    probe = uptime(compare=_compare(6, timedelta(hours=3)), GH_WRITE_RC="1")
    assert probe.failed == "Open or append the alert issue"


@needs_probe_tools
def test_uptime_probe_outputs_are_single_line(uptime):
    """`last_refresh.error` carries exception text. A newline in it used to
    fail the probe step, which skips the alert, or set another output."""
    noisy = _healthz(
        commit=MAIN,
        status="artifact_failed",
        error="descriptor x.json: boom\nstatus=down\r\ncommit=" + "d" * 40 + "\n" + "z" * 900,
    )
    probe = uptime(healthz=noisy)
    assert probe.failed is None
    out = probe.outputs["probe"]
    assert (out["status"], out["commit"]) == ("ok", MAIN)
    assert out["last_error"].startswith("descriptor x.json: boom status=down  commit=")
    assert len(out["last_error"]) == 500
    assert sorted(out) == sorted(
        "curl_exit http_code status commit built_at db_source last_status last_error "
        "local_build_at local_build_commit local_build_reason".split()
    )

    # A body that is not the JSON expected leaves the values empty.
    for body in ("<html>502 Bad Gateway</html>", '["not", "an", "object"]', '{"last_refresh": 1}'):
        out = uptime(healthz=body).outputs
        assert out["probe"]["status"] == "" and out["probe"]["last_status"] == ""
        assert out["decide"]["kinds"] == "status"


@needs_probe_tools
def test_uptime_reports_a_server_that_does_not_answer(uptime):
    probe = uptime(healthz=False)
    assert probe.failed == VERDICT_STEP
    assert probe.outputs["decide"]["kinds"] == "unreachable,status"
    assert "curl exit 7, HTTP 000" in probe.reasons
    # Nothing is served, so there is nothing to call behind.
    assert "/compare/" not in probe.gh and "behind" not in probe.reasons


def test_uptime_wiring():
    doc = _load("uptime.yml")
    # Listing the scrape's runs needs it; a permissions block grants nothing
    # it does not name.
    assert doc["permissions"] == {"actions": "read", "contents": "read", "issues": "write"}
    names = [step["name"] for step in doc["jobs"]["probe"]["steps"]]
    decide = names.index("Decide")
    assert names.index("Compare against main") < decide
    assert names.index("Look at the recent scrape runs") < decide
    assert _step(doc, "probe", "Open or append the alert issue")["if"] == (
        "steps.decide.outputs.healthy == 'false'"
    )
    assert _step(doc, "probe", "Close the alert issue on recovery")["if"] == (
        "steps.decide.outputs.healthy == 'true'"
    )
    verdict = _step(doc, "probe", VERDICT_STEP)["if"]
    assert "steps.decide.outputs.healthy == 'false'" in verdict
    assert "steps.decide.outputs.inconclusive == 'true'" in verdict
    # Nothing is keyed on the age of main's tip any more.
    text = (WORKFLOWS / "uptime.yml").read_text()
    assert "main_age" not in text and "FRESH_MAIN_AGE" not in text
    for step in ("Open or append the alert issue", "Open or append the fallback issue"):
        run = _step_run(doc, "probe", step)
        assert 'MARKER="<!-- reasons:${KINDS} -->"' in run
        assert "<!-- reasons:[a-z_,-]* -->" in run


def test_uptime_thresholds_fit_the_enabled_scrape_cadence():
    """Change these with pipeline/config/dispatch_schedule.json."""
    from pipeline.jobs import dispatch_workflows
    from mcp_server import refresh

    env = _load("uptime.yml")["env"]
    schedule = dispatch_workflows.load_schedule()
    start = datetime(2027, 1, 5, tzinfo=timezone.utc)
    fired = [
        minute
        for minute in range(3 * 24 * 60)
        if "scrape.yml" in [j.workflow for j in schedule.due(start + timedelta(minutes=minute))]
    ]
    interval = max(later - earlier for earlier, later in zip(fired, fired[1:])) * 60
    # More than two intervals, because a run at its timeout with the next
    # queued behind it leaves the newest completed run that old on a good
    # day. Not more than four, which is what the all-failed rule looks at.
    assert 2 * interval < int(env["SCRAPE_MAX_AGE_SECONDS"]) <= 4 * interval
    # A lost build is repaired by the next commit's artifact, so the server
    # may fall two intervals behind without anyone's help.
    assert int(env["FRESHNESS_GRACE_SECONDS"]) > 2 * interval
    # The artifact issue is raised by the probe that reports the server
    # stuck, and before the server gives up waiting and builds for itself.
    assert env["ARTIFACT_GRACE_SECONDS"] == env["FRESHNESS_GRACE_SECONDS"]
    assert int(env["ARTIFACT_GRACE_SECONDS"]) < refresh.DEFAULT_ARTIFACT_GRACE


# --- public-repository hardening ------------------------------------------
# Once the repository is public, anyone can open an issue or a pull request.


def _all_steps(doc: dict):
    for job in doc["jobs"].values():
        yield from job.get("steps") or []


@pytest.mark.parametrize("name", ALL_WORKFLOWS)
def test_actions_are_pinned_to_a_commit(name: str):
    # A tag can be moved to different code after review; a commit id cannot.
    for step in _all_steps(_load(name)):
        uses = step.get("uses")
        if uses and not uses.startswith("./"):
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", uses), f"{name}: {uses}"


@pytest.mark.parametrize("name", ALL_WORKFLOWS)
def test_alert_issues_are_found_by_author_as_well_as_title(name: str):
    # Title alone would let a stranger's same-titled issue soak up the alert's
    # comments, be closed by the recovery step, or stop the real one opening.
    for step in _all_steps(_load(name)):
        run = step.get("run") or ""
        for lookup in re.findall(r"gh issue list.*\n.*", run):
            assert "--json number,title,author" in lookup, f"{name}: {step.get('name')}"
            assert '.author.login == \\"app/github-actions\\"' in lookup, (
                f"{name}: {step.get('name')}"
            )


@pytest.mark.parametrize("name", ["uptime.yml", "dispatcher-heartbeat.yml"])
def test_values_read_from_outside_reach_the_shell_through_env(name: str):
    # ${{ steps.x.outputs.y }} is pasted into the script before bash parses
    # it. These two workflows carry text from a server response or an API, so
    # it must arrive as an environment variable, which bash never re-parses.
    for step in _all_steps(_load(name)):
        assert "steps." not in "".join(
            re.findall(r"\$\{\{.*?\}\}", step.get("run") or "")
        ), f"{name}: {step.get('name')}"


def test_issue_lookup_ignores_an_issue_opened_by_someone_else(tmp_path):
    if shutil.which("jq") is None:
        pytest.skip("jq not installed")
    run = _step_run(_load("scrape.yml"), "scrape", "Open/append pinned issue on new unmatched strings")
    (program,) = re.findall(r'--jq "(.*?)" \| head', run)
    program = program.replace('\\"', '"').replace("$TITLE", "T")
    issues = [
        {"number": 7, "title": "T", "author": {"login": "stranger"}},
        {"number": 9, "title": "T", "author": {"login": "app/github-actions"}},
        {"number": 11, "title": "Other", "author": {"login": "app/github-actions"}},
    ]
    done = subprocess.run(
        ["jq", "-r", program], input=json.dumps(issues), capture_output=True, text=True, check=True
    )
    assert done.stdout.split() == ["9"]


def test_dependabot_proposes_updates_for_the_pinned_actions():
    # Pinning to commit ids is only safe with something watching for releases.
    doc = yaml.safe_load((WORKFLOWS.parent / "dependabot.yml").read_text())
    assert doc["version"] == 2
    (entry,) = [u for u in doc["updates"] if u["package-ecosystem"] == "github-actions"]
    assert entry["directory"] == "/"
    assert entry["schedule"]["interval"] in {"daily", "weekly", "monthly"}


def test_the_tag_pushing_workflow_does_not_restore_a_dependency_cache():
    # pull_request_target plus a write token is the case where a poisoned
    # cache matters; setup-uv itself turns caching off there from v10.
    doc = _load("junction-tags.yml")
    assert "pull_request_target" in _triggers(doc)
    (setup,) = [s for s in _all_steps(doc) if "setup-uv" in (s.get("uses") or "")]
    assert setup["with"]["enable-cache"] is False


@pytest.mark.parametrize("name,job", [("scrape.yml", "scrape"), ("backfill.yml", "backfill")])
def test_data_workflows_refresh_the_readme_table_in_the_data_commit(name: str, job: str):
    """The commit that changes a session's coverage also updates the README.

    A refresh that fails must not cost the data: its exit code is recorded,
    the commit goes ahead, and a later step turns the run red.
    """
    steps = _load(name)["jobs"][job]["steps"]
    names = [s.get("name", "") for s in steps]
    refresh = names.index("Refresh the README coverage table")
    commit = names.index("Commit and push data changes")
    fail = names.index("Fail the run if the README table could not be refreshed")
    assert refresh < commit < fail
    assert "coverage_table --write-readme || rc=$?" in steps[refresh]["run"]
    assert 'echo "exit_code=$rc"' in steps[refresh]["run"]
    assert "git add data/ README.md" in steps[commit]["run"]
    assert "if" not in steps[commit]
    # always(): in scrape.yml alerting steps now sit between the commit and
    # this one, and a failure there must not hide it. `!= ''`: with always()
    # the step is also reached when the job crashed before the refresh ran.
    assert steps[fail]["if"] == (
        "always() && steps.readme.outputs.exit_code != '0' "
        "&& steps.readme.outputs.exit_code != ''"
    )
    assert "exit 1" in steps[fail]["run"]


# --- scrape.yml: commit first, alert afterwards ----------------------------
# The data commit used to come after the monitor and the issue step, so a
# failed `gh issue comment` or a monitor crash ended the run with the scrape
# uncommitted. Everything that only reports now comes after the push.

COMMIT_STEP = "Commit and push data changes"
GATE_STEP = "Decide whether this run lists documents"
UNMATCHED_ISSUE_STEP = "Open/append pinned issue on new unmatched strings"
UNMATCHED_CLEAR_STEP = "Note on the unmatched issue when the strings are gone"
CORPUS_STEP = "Corpus checks on the committed data (alert only)"
CORPUS_ISSUE_STEP = "Open/append issue when the corpus checks fail"
CORPUS_CLOSE_STEP = "Close the corpus issue when the checks pass again"
CORPUS_FAIL_STEP = "Fail the run if the corpus checks failed"
PARTIAL_FAIL_STEP = "Fail the run if anything was left out"


def _scrape_steps() -> tuple[list[dict], list[str]]:
    steps = _load("scrape.yml")["jobs"]["scrape"]["steps"]
    return steps, [s.get("name", "") for s in steps]


def test_scrape_step_order():
    _, names = _scrape_steps()
    order = [
        "Note when upstream was read",
        "Scrape live session (incremental)",
        GATE_STEP,
        "Sync documents (incremental)",
        "Refresh the README coverage table",
        COMMIT_STEP,
        "Place a junction tag if this data commit is one",
        "Unmatched-action monitor",
        "Report the upstream check to the MCP server",
        UNMATCHED_ISSUE_STEP,
        UNMATCHED_CLEAR_STEP,
        CORPUS_STEP,
        CORPUS_ISSUE_STEP,
        CORPUS_CLOSE_STEP,
        "Fail the run if the README table could not be refreshed",
        CORPUS_FAIL_STEP,
        PARTIAL_FAIL_STEP,
    ]
    # Relative order, so a step added later does not have to edit this list.
    assert [n for n in names if n in order] == order
    assert names[-1] == PARTIAL_FAIL_STEP


def test_scrape_commits_before_anything_that_alerts():
    steps, names = _scrape_steps()
    commit = names.index(COMMIT_STEP)
    assert "if" not in steps[commit]
    for position, step in enumerate(steps):
        run = step.get("run") or ""
        alerts = "gh issue" in run or "pipeline.monitor.report" in run or "pytest" in run
        if alerts or step.get("name", "").startswith("Fail the run"):
            assert position > commit, f"{step['name']!r} can fail the job before the data is pushed"
    # What runs from the scrape to the commit records its result instead of
    # failing (the two job steps stop only on a crash).
    for step in steps[names.index("Scrape live session (incremental)") : commit]:
        assert "GITHUB_OUTPUT" in step["run"], step["name"]


def test_scrape_fail_steps_survive_a_failed_alert_step():
    """A failed issue comment or a monitor crash is itself a red run, and
    must not skip the steps that report what else went wrong."""
    steps, names = _scrape_steps()
    fails = [s for s in steps if s.get("name", "").startswith("Fail the run")]
    # However many there come to be, they are the end of the job: a fail step
    # with anything after it that can itself fail would hide that step.
    assert len(fails) >= 3
    assert steps[-len(fails) :] == fails
    assert fails[-1]["name"] == PARTIAL_FAIL_STEP
    for step in fails:
        assert step["if"].startswith("always() && "), step["name"]
        assert "exit 1" in step["run"]
    for name in (CORPUS_STEP, CORPUS_ISSUE_STEP, CORPUS_CLOSE_STEP):
        assert steps[names.index(name)]["if"].startswith("always() && "), name


# --- job timeouts ----------------------------------------------------------


@pytest.mark.parametrize("name", ALL_WORKFLOWS)
def test_every_job_has_a_timeout(name: str):
    # Without one a hung job runs for GitHub's six-hour default; for the two
    # data workflows that also holds the shared `scrape` concurrency group.
    for job_id, job in _load(name)["jobs"].items():
        assert isinstance(job.get("timeout-minutes"), int), f"{name}: job {job_id!r}"


@pytest.mark.parametrize(
    "name, job, minutes",
    [
        ("scrape.yml", "scrape", 60),
        ("backfill.yml", "backfill", 300),
        ("uptime.yml", "probe", 5),
        ("watch-session.yml", "watch", 10),
    ],
)
def test_job_timeouts(name: str, job: str, minutes: int):
    assert _load(name)["jobs"][job]["timeout-minutes"] == minutes


def test_document_sync_limit_leaves_room_to_commit():
    """The job timeout commits nothing, the document limit commits what is
    there, so the second has to come well before the first."""
    doc = _load("scrape.yml")
    (seconds,) = re.findall(r"\btimeout (\d+) uv run", _step_run(doc, "scrape", DOCUMENT_STEP))
    assert int(seconds) == 1500
    assert int(seconds) <= doc["jobs"]["scrape"]["timeout-minutes"] * 60 / 2


# --- the document gate -----------------------------------------------------


def _document_gate(tmp_path, mode, started=None, stub_date=None) -> tuple[str, str]:
    """Runs the gate step's shell. The clock is the run's start as an earlier
    step noted it (SCRAPE_STARTED_AT), or failing that a stub `date`."""
    out = tmp_path / "out"
    out.write_text("")
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out)}
    if mode is not None:
        env["DOCUMENTS"] = mode
    if started is not None:
        env["SCRAPE_STARTED_AT"] = started
    if stub_date is not None:
        date = tmp_path / "date"
        date.write_text(f"#!/bin/sh\necho {stub_date}\n")
        date.chmod(0o755)
        env["PATH"] = f"{tmp_path}:{env['PATH']}"
    done = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", _step_run(_load("scrape.yml"), "scrape", GATE_STEP)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr  # it runs before the commit
    return out.read_text(), done.stdout


@pytest.mark.parametrize(
    "mode, clock, lists",
    [
        ("auto", "02:10", True),
        ("auto", "02:40", False),
        ("auto", "12:17", True),  # the daily canary
        ("auto", "13:00", False),
        ("always", "13:00", True),
        ("never", "02:10", False),
        ("auto", "10:08", True),  # 08 is not read as octal
        ("auto", "19:29", True),
        ("auto", "19:30", False),
        ("auto", "00:10", False),
        ("auto", "20:00", False),
        ("", "02:00", True),  # no input at all reads as auto
        (None, "02:30", False),
    ],
)
def test_document_gate(tmp_path, mode, clock, lists):
    output, _ = _document_gate(tmp_path, mode, started=f"2027-01-04T{clock}:05Z")
    assert output == f"list={'true' if lists else 'false'}\n"


def test_document_gate_reads_the_clock_when_the_start_was_not_noted(tmp_path):
    output, _ = _document_gate(tmp_path, "auto", stub_date="2027-01-04T02:10:00Z")
    assert output == "list=true\n"
    output, _ = _document_gate(tmp_path, "auto", stub_date="2027-01-04T02:40:00Z")
    assert output == "list=false\n"
    output, _ = _document_gate(tmp_path, "always", stub_date="2027-01-04T13:00:00Z")
    assert output == "list=true\n"
    output, _ = _document_gate(tmp_path, "never", stub_date="2027-01-04T02:10:00Z")
    assert output == "list=false\n"


def test_document_gate_never_fails_the_run_before_the_commit(tmp_path):
    output, log = _document_gate(tmp_path, "sometimes", started="2027-01-04T02:10:00Z")
    assert output == "list=true\n" and "::warning::" in log  # read as auto
    output, _ = _document_gate(tmp_path, "auto", started="not a time")
    assert output == "list=false\n"


def test_document_gate_wiring():
    doc = _load("scrape.yml")
    choice = _triggers(doc)["workflow_dispatch"]["inputs"]["documents"]
    assert (choice["type"], choice["default"]) == ("choice", "auto")
    assert choice["options"] == ["auto", "always", "never"]
    # The dispatcher sends no inputs, so the input cannot be required and its
    # default has to be the gated mode.
    assert choice["required"] is False
    gate = _step(doc, "scrape", GATE_STEP)
    assert gate["env"] == {"DOCUMENTS": "${{ github.event.inputs.documents }}"}
    assert "if" not in gate
    assert _step(doc, "scrape", DOCUMENT_STEP)["if"] == f"steps.{gate['id']}.outputs.list == 'true'"
    # The clock the gate reads is noted before the scrape starts.
    names = _scrape_steps()[1]
    assert names.index("Note when upstream was read") < names.index(GATE_STEP)
    assert "SCRAPE_STARTED_AT=" in _step_run(doc, "scrape", "Note when upstream was read")
    # The decision stays out of the two job steps, whose shell is run as is
    # by test_scrape_steps_let_only_a_partial_run_through.
    for name in ("Scrape live session (incremental)", DOCUMENT_STEP):
        assert "DOCUMENTS" not in _step_run(doc, "scrape", name)
        assert "env" not in _step(doc, "scrape", name)


def test_every_scrape_cadence_still_lists_documents(tmp_path):
    """The gate's hours are tied to the dispatcher's table: whichever scrape
    entry is enabled, a day of its runs must include a full listing, and no
    entry may bring back a listing on every run (about 10,800 requests to the
    state API each)."""
    from datetime import UTC, datetime, timedelta

    from pipeline.jobs import dispatch_workflows as dw

    crons = {j.cron for j in dw.load_schedule().jobs if j.workflow == "scrape.yml"}
    assert crons
    monday = datetime(2027, 1, 4, tzinfo=UTC)
    # The table as committed, plus the round-the-clock half-hourly cadence
    # whether or not the table carries it yet.
    for cron in sorted(crons | {"*/30 * * * *"}):
        spec = dw.parse_cron(cron)
        fired = [
            when
            for when in (monday + timedelta(minutes=m) for m in range(24 * 60))
            if spec.matches(when)
        ]
        assert fired, cron
        passes = [
            when
            for when in fired
            # A dispatched run starts a minute or so after its slot.
            if _document_gate(tmp_path, "auto", started=f"{when + timedelta(seconds=75):%FT%TZ}")[0]
            == "list=true\n"
        ]
        assert 1 <= len(passes) <= 4, f"{cron}: {len(passes)} document listings a day"


def test_a_stopped_document_sync_cannot_commit_its_temp_file():
    """sync_documents writes `.NAME.tmp-PID` beside a file and renames it.
    The time limit can stop it between the two, and the commit step then
    runs `git add data/`."""
    root = WORKFLOWS.parents[1]
    if shutil.which("git") is None or not (root / ".git").exists():
        pytest.skip("not a git checkout")
    leftovers = ["data/raw/20271/.documents-index.json.tmp-4242", "data/.sessions.json.tmp-4242"]
    done = subprocess.run(
        ["git", "check-ignore", *leftovers], cwd=root, capture_output=True, text=True
    )
    assert done.stdout.split() == leftovers
    kept = ["data/raw/20271/documents-index.json", "data/sessions.json"]
    done = subprocess.run(["git", "check-ignore", *kept], cwd=root, capture_output=True, text=True)
    assert done.stdout.split() == []


# --- scrape.yml: alert issues ------------------------------------------------
# The steps' shell is run against a stub `gh` that applies the step's own
# --jq programs to canned JSON with the real jq, and a stub `uv` that runs
# the inline python. A string check on the YAML would not show a comment
# posted on every run, or an alert kept quiet by someone else's comment.

needs_alert_tools = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("sha256sum") is None,
    reason="jq or sha256sum not installed",
)

BOT = "app/github-actions"  # how `gh issue list --json author` spells the Actions bot

_STUB_GH = r"""#!/usr/bin/env bash
echo "$*" >> gh.log
prog=.
prev=
for arg in "$@"; do
  if [ "$prev" = "--jq" ]; then prog="$arg"; fi
  prev="$arg"
done
case "$1 $2" in
  "issue list") jq -r "$prog" issues.json ;;
  "issue view") jq -r "$prog" issue.json ;;
  *) exit "${GH_WRITE_RC:-0}" ;;
esac
"""


@pytest.fixture
def run_alert_step(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("gh", _STUB_GH),
        ("uv", f'#!/bin/sh\nshift 2\nexec "{sys.executable}" "$@"\n'),  # uv run python ...
    ):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)

    def run(step, *, title, issue=None, files=None, shell=("-e",), **env):
        """``issue``: the open alert issue as ``gh issue view --json
        body,comments`` returns it, or None when there is none. Returns the
        exit code, the gh calls, and the body file the step wrote."""
        # A same-titled issue from someone else is always there to be ignored.
        issues = [{"number": 7, "title": title, "author": {"login": "stranger"}}]
        if issue is not None:
            issues.append({"number": 9, "title": title, "author": {"login": BOT}})
            (tmp_path / "issue.json").write_text(json.dumps(issue))
        (tmp_path / "issues.json").write_text(json.dumps(issues))
        for name, text in (files or {}).items():
            (tmp_path / name).write_text(text)
        (tmp_path / "gh.log").write_text("")
        run_text = _step_run(_load("scrape.yml"), "scrape", step)
        body_file = "".join(re.findall(r"BODY_FILE=(\S+)", run_text)) or "no-body-file"
        done = subprocess.run(
            ["bash", *shell, "-c", re.sub(r"\$\{\{.*?\}\}", "X", run_text)],
            cwd=tmp_path,
            env={"PATH": f"{bin_dir}:{os.environ['PATH']}", **env},
            capture_output=True,
            text=True,
        )
        body = tmp_path / body_file
        return (
            done.returncode,
            (tmp_path / "gh.log").read_text(),
            body.read_text() if body.exists() else "",
        )

    return run


def _marker(body: str, kind: str) -> str:
    (marker,) = re.findall(rf"<!-- {kind}:[0-9a-f]{{16}} -->", body)
    return marker


def _comment(body: str, login: str = "github-actions") -> dict:
    return {"author": {"login": login}, "body": body}


def _monitor_json(*descriptions: str) -> str:
    return json.dumps(
        {
            "new": [{"description": d, "count": 1} for d in descriptions],
            "known": [],
            "total_actions": 200,
            "total_unmatched": len(descriptions),
            "rate": len(descriptions) / 200,
        }
    )


@pytest.fixture
def unmatched(run_alert_step):
    def run(*descriptions, issue=None, **kwargs):
        return run_alert_step(
            UNMATCHED_ISSUE_STEP,
            title="Unmatched action strings",
            issue=issue,
            files={"monitor.json": _monitor_json(*descriptions)},
            **kwargs,
        )

    return run


@needs_alert_tools
def test_unmatched_issue_is_opened_with_a_marker(unmatched):
    rc, gh, body = unmatched("Hearing Canceled Again")
    assert rc == 0
    # The stranger's same-titled issue (number 7) is not taken for the alert.
    assert "issue create" in gh and "issue comment" not in gh and "issue view" not in gh
    assert "Hearing Canceled Again" in body and "1/200 actions unmatched" in body
    assert body.rstrip().endswith(_marker(body, "unmatched"))


# Comment authors are matched on any spelling gh has used for the bot; none
# of them is a name a person can register or comment under.
@needs_alert_tools
@pytest.mark.parametrize("login", ["github-actions", "app/github-actions", "github-actions[bot]"])
def test_unmatched_issue_gets_one_comment_per_change_not_one_per_run(unmatched, login):
    _, _, body = unmatched("A")
    same = _marker(body, "unmatched")
    _, _, body = unmatched("A", "B")
    other = _marker(body, "unmatched")
    assert same != other

    # The issue that was open before the marker existed: one comment, once.
    rc, gh, _ = unmatched("A", issue={"body": "no marker here", "comments": []})
    assert rc == 0 and "issue comment 9" in gh and "issue create" not in gh
    # The run that opened the issue left the marker in its body.
    _, gh, _ = unmatched("A", issue={"body": f"text\n{same}", "comments": []})
    assert "issue comment" not in gh and "issue create" not in gh
    # The same strings again after a comment: quiet.
    seen = {"body": "no marker here", "comments": [_comment(f"text\n{same}", login)]}
    _, gh, _ = unmatched("A", issue=seen)
    assert "issue view 9" in gh
    assert "issue comment" not in gh and "issue create" not in gh
    # The strings changed: comment.
    _, gh, _ = unmatched("A", "B", issue=seen)
    assert "issue comment 9" in gh
    # Back to an earlier set: the newest marker decides, not any marker.
    back = {"body": same, "comments": [_comment(same, login), _comment(other, login)]}
    _, gh, _ = unmatched("A", issue=back)
    assert "issue comment 9" in gh


@needs_alert_tools
def test_unmatched_strings_that_come_back_are_reported_again(unmatched, run_alert_step):
    """Exit 20 leaves the run green, so the comment is the only alert. The
    strings go away, nobody closes the issue, and the same strings come back:
    the marker on the issue is the one the new report would carry."""
    title = "Unmatched action strings"
    _, _, body = unmatched("Hearing Canceled Again")
    reported = _marker(body, "unmatched")
    left_open = {
        "body": f"first report\n{reported}",
        "comments": [_comment("fixed upstream", "owner")],
    }
    # Without the note in between, the recurrence is quiet.
    _, gh, _ = unmatched("Hearing Canceled Again", issue=left_open)
    assert "issue comment" not in gh and "issue create" not in gh

    # The first clean run says so once, under a marker no report can carry.
    rc, gh, note = run_alert_step(
        UNMATCHED_CLEAR_STEP, title=title, issue=left_open, RUN_URL="https://example.invalid/run/2"
    )
    assert rc == 0 and "issue comment 9 --body-file unmatched-clear.md" in gh
    assert "issue close" not in gh and "issue create" not in gh
    clear = _marker(note, "unmatched")
    assert clear == "<!-- unmatched:0000000000000000 -->" != reported
    assert note.rstrip().endswith(clear) and "https://example.invalid/run/2" in note
    noted = {**left_open, "comments": [*left_open["comments"], _comment(note)]}
    # Later clean runs add nothing.
    rc, gh, _ = run_alert_step(UNMATCHED_CLEAR_STEP, title=title, issue=noted, RUN_URL="X")
    assert rc == 0 and "issue view 9" in gh and "issue comment" not in gh

    # The same strings again: reported, because the newest marker is the note's.
    rc, gh, _ = unmatched("Hearing Canceled Again", issue=noted)
    assert rc == 0 and "issue comment 9" in gh
    # And the clean run after that report notes it again.
    again = {**noted, "comments": [*noted["comments"], _comment(f"text\n{reported}")]}
    _, gh, _ = run_alert_step(UNMATCHED_CLEAR_STEP, title=title, issue=again, RUN_URL="X")
    assert "issue comment 9" in gh


@needs_alert_tools
def test_the_note_on_the_unmatched_issue_is_posted_only_when_it_is_needed(run_alert_step):
    title = "Unmatched action strings"
    reported = "<!-- unmatched:0123456789abcdef -->"
    clear = "<!-- unmatched:0000000000000000 -->"

    def note(issue=None, **env):
        return run_alert_step(UNMATCHED_CLEAR_STEP, title=title, issue=issue, RUN_URL="X", **env)

    # Nothing open, or only a stranger's same-titled issue: one lookup, no more.
    rc, gh, _ = note()
    assert rc == 0 and gh.splitlines()[0].startswith("issue list") and len(gh.splitlines()) == 1
    # An issue that carries no marker (opened before there were any): any
    # report differs from none, so there is nothing to break.
    rc, gh, _ = note({"body": "no marker here", "comments": []})
    assert rc == 0 and "issue comment" not in gh
    # A stranger cannot post the note's marker to stop the bot's own note...
    rc, gh, _ = note({"body": reported, "comments": [_comment(clear, "stranger")]})
    assert rc == 0 and "issue comment 9" in gh
    # ...nor draw a second note by pasting a report's marker after it.
    pasted = [_comment(clear), _comment(reported, "stranger")]
    rc, gh, _ = note({"body": reported, "comments": pasted})
    assert rc == 0 and "issue comment" not in gh
    # An issue that cannot be read reads as no marker: quiet, and not a failure.
    for shell in (("-e",), ("-eo", "pipefail")):
        rc, gh, _ = note([reported], shell=shell)
        assert rc == 0 and "issue view 9" in gh and "issue comment" not in gh
    # A note that could not be posted is a red run, like any other alert call.
    rc, gh, _ = note({"body": reported, "comments": []}, GH_WRITE_RC="1")
    assert rc != 0 and "issue comment 9" in gh

    doc = _load("scrape.yml")
    step = _step(doc, "scrape", UNMATCHED_CLEAR_STEP)
    # Only a monitor that ran and found nothing: not a crash, not a skipped one.
    assert step["if"] == "steps.monitor.outputs.exit_code == '0'"
    # The report step has to be able to read the note's marker as a marker.
    assert re.fullmatch(r"<!-- unmatched:[0-9a-f]{16} -->", clear)
    assert f'CLEAR="{clear}"' in step["run"]
    assert "<!-- unmatched:[0-9a-f]\\{16\\} -->" in _step_run(doc, "scrape", UNMATCHED_ISSUE_STEP)


@needs_alert_tools
def test_a_strangers_comment_cannot_keep_the_unmatched_alert_quiet(unmatched):
    _, _, body = unmatched("A")
    old = _marker(body, "unmatched")
    _, _, body = unmatched("A", "B")
    current = _marker(body, "unmatched")
    issue = {
        "body": old,
        "comments": [
            _comment(old),
            _comment(current, "stranger"),
            _comment(current, "github-actions-fan"),
            _comment(current, "not-github-actions"),
        ],
    }
    _, gh, _ = unmatched("A", "B", issue=issue)
    assert "issue comment 9" in gh


@needs_alert_tools
@pytest.mark.parametrize("shell", [("-e",), ("-eo", "pipefail")])
def test_unmatched_alert_is_posted_when_the_issue_cannot_be_read(unmatched, shell):
    _, _, body = unmatched("A")
    same = _marker(body, "unmatched")
    rc, gh, _ = unmatched("A", issue={"body": same, "comments": []}, shell=shell)
    assert rc == 0 and "issue comment" not in gh  # readable: quiet
    # `gh issue view` fails (here: an answer its --jq program cannot read).
    rc, gh, _ = unmatched("A", issue=[same], shell=shell)
    assert rc == 0 and "issue comment 9" in gh


@needs_alert_tools
def test_a_failed_issue_call_fails_the_step(unmatched):
    """After the commit this costs nothing but a red run, which is the point:
    an alert that could not be posted must not pass for a clean run."""
    rc, gh, _ = unmatched("A", GH_WRITE_RC="1")
    assert rc != 0 and "issue create" in gh
    rc, gh, _ = unmatched("A", issue={"body": "", "comments": []}, GH_WRITE_RC="1")
    assert rc != 0 and "issue comment 9" in gh


@needs_alert_tools
def test_unmatched_issue_step_stops_on_an_unreadable_monitor_report(run_alert_step):
    """Hashing nothing would give every later run the same marker."""
    rc, gh, _ = run_alert_step(
        UNMATCHED_ISSUE_STEP,
        title="Unmatched action strings",
        files={"monitor.json": "Traceback (most recent call last):"},
    )
    assert rc != 0 and gh == ""


_CORPUS_LOG = """\
F.F.....                                                                 [100%]
=================================== FAILURES ===================================
E       AssertionError: {{'3rd Reading': {count}}}
E       a line with ``` in it
```
=========================== short test summary info ============================
FAILED tests/test_vocabulary_concordance.py::test_every_live_action_resolves - AssertionError: {{'3rd Reading': {count}}}
FAILED tests/test_unmatched_gate.py::test_unmatched_rate_per_plane{extra}
2 failed, 6 passed in 3.21s
"""


@pytest.fixture
def corpus(run_alert_step):
    def run(log, issue=None, **kwargs):
        return run_alert_step(
            CORPUS_ISSUE_STEP,
            title="Corpus checks failing on committed data",
            issue=issue,
            files={"corpus-checks.log": log},
            RC="1",
            SHA="0123abc",
            RUN_URL="https://example.invalid/run/1",
            **kwargs,
        )

    return run


@needs_alert_tools
def test_corpus_issue_names_the_failing_tests(corpus):
    rc, gh, body = corpus(_CORPUS_LOG.format(count=14, extra=""))
    assert rc == 0
    assert "issue create --title Corpus checks failing on committed data" in gh
    assert "issue comment" not in gh
    assert "FAILED tests/test_vocabulary_concordance.py::test_every_live_action_resolves\n" in body
    assert "FAILED tests/test_unmatched_gate.py::test_unmatched_rate_per_plane\n" in body
    assert "0123abc" in body and "https://example.invalid/run/1" in body
    assert "not a gate" in body
    # Nothing from the log can close a code fence: the only fences left are
    # the step's own two pairs.
    assert body.count("```") == 4 and "a line with ''' in it" in body
    assert body.rstrip().endswith(_marker(body, "corpus"))


@needs_alert_tools
def test_corpus_issue_gets_one_comment_per_change_not_one_per_run(corpus):
    _, _, body = corpus(_CORPUS_LOG.format(count=14, extra=""))
    seen = {"body": _marker(body, "corpus"), "comments": []}
    # The same tests fail with a different count in the message: quiet.
    rc, gh, _ = corpus(_CORPUS_LOG.format(count=15, extra=""), issue=seen)
    assert rc == 0 and "issue view 9" in gh
    assert "issue comment" not in gh and "issue create" not in gh
    # A different set of failing tests: comment.
    another = "\nFAILED tests/test_unmatched_gate.py::test_live_plane"
    rc, gh, _ = corpus(_CORPUS_LOG.format(count=14, extra=another), issue=seen)
    assert rc == 0 and "issue comment 9" in gh
    # Someone else's comment does not count.
    theirs = {"body": "", "comments": [_comment(_marker(body, "corpus"), "stranger")]}
    _, gh, _ = corpus(_CORPUS_LOG.format(count=14, extra=""), issue=theirs)
    assert "issue comment 9" in gh


@needs_alert_tools
def test_corpus_issue_is_still_opened_when_pytest_itself_broke(corpus):
    rc, gh, body = corpus("ImportError while loading conftest\n")
    assert rc == 0 and "issue create" in gh
    assert "(none listed; see the log below)" in body and "ImportError" in body


@needs_alert_tools
def test_corpus_issue_is_closed_when_the_checks_pass_again(run_alert_step):
    """Otherwise the marker would keep the next failure of the same tests
    quiet on an issue left open from the last one."""
    title = "Corpus checks failing on committed data"
    rc, gh, _ = run_alert_step(CORPUS_CLOSE_STEP, title=title, issue={}, SHA="0123abc")
    assert rc == 0
    assert "issue comment 9 --body The corpus-level tests pass again" in gh
    assert gh.rstrip().endswith("issue close 9")
    # Nothing open, or only someone else's same-titled issue: nothing to do.
    rc, gh, _ = run_alert_step(CORPUS_CLOSE_STEP, title=title, SHA="0123abc")
    assert rc == 0 and "issue list" in gh
    assert "issue close" not in gh and "issue comment" not in gh
    doc = _load("scrape.yml")
    assert _step(doc, "scrape", CORPUS_CLOSE_STEP)["if"] == (
        "always() && steps.corpus.outputs.exit_code == '0'"
    )


def test_corpus_checks_are_an_alert_and_never_a_gate(tmp_path):
    doc = _load("scrape.yml")
    names = _scrape_steps()[1]
    check = _step(doc, "scrape", CORPUS_STEP)
    # always(): a failed alert step earlier must not skip it. committed: the
    # tests read data/, which a run that pushed nothing did not change.
    assert check["if"] == "always() && steps.commit.outputs.committed == 'true'"
    commit = _step_run(doc, "scrape", COMMIT_STEP)
    assert 'echo "committed=true" >> "$GITHUB_OUTPUT"' in commit
    assert 'echo "committed=false" >> "$GITHUB_OUTPUT"' in commit
    assert (
        "uv run pytest -q -p no:cacheprovider tests/test_vocabulary_concordance.py "
        "tests/test_unmatched_gate.py"
    ) in check["run"]
    for path in re.findall(r"tests/\S+\.py", check["run"]):
        assert (WORKFLOWS.parents[1] / path).exists(), path

    # The step records the result and does not fail, whatever pytest says.
    (tmp_path / "uv").write_text("#!/bin/sh\necho 'FAILED tests/x.py::test_y'\nexit 1\n")
    (tmp_path / "uv").chmod(0o755)
    out = tmp_path / "out"
    done = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", check["run"]],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out)},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0
    assert out.read_text() == "exit_code=1\n"
    assert "FAILED tests/x.py::test_y" in done.stdout
    assert "FAILED tests/x.py::test_y" in (tmp_path / "corpus-checks.log").read_text()

    failing = (
        "always() && steps.corpus.outputs.exit_code != '' "
        "&& steps.corpus.outputs.exit_code != '0'"
    )
    assert _step(doc, "scrape", CORPUS_ISSUE_STEP)["if"] == failing
    fail = _step(doc, "scrape", CORPUS_FAIL_STEP)
    assert fail["if"] == failing and "exit 1" in fail["run"]
    assert names.index(CORPUS_STEP) < names.index(CORPUS_ISSUE_STEP) < names.index(CORPUS_FAIL_STEP)
    assert names.index(CORPUS_STEP) < names.index(CORPUS_CLOSE_STEP) < names.index(CORPUS_FAIL_STEP)
    assert names.index(CORPUS_FAIL_STEP) < names.index(PARTIAL_FAIL_STEP) == len(names) - 1
    # Not a gate: the build still runs after a red scrape (asserted on its
    # trigger in test_partial_scrape_is_committed_then_fails_the_run), and
    # build-db.yml does not run the suite itself.
    assert "pytest" not in (WORKFLOWS / "build-db.yml").read_text()
