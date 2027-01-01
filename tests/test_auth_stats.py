"""Rejected-request counts: RejectionStats, and GET /auth-stats end to end."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from mcp_server import server
from mcp_server.auth import FailureLimiter
from mcp_server.auth_stats import RejectionStats
from mcp_server.refresh import Refresher
from mcp_server.remote import build_app, parse_stats_clients

ADMIN = "admintoken0123456789abcdef012345"
USER = "usertoken0123456789abcdef0123456"
RETIRED = "retiredtoken0123456789abcdef0123"


class _Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_snapshot_with_nothing_rejected():
    snap = RejectionStats(clock=_Clock()).snapshot(FailureLimiter())
    assert snap["rejected"] == 0
    assert snap["by_status"] == snap["by_reason"] == {}
    assert snap["throttled"] == snap["top_clients"] == []
    assert snap["since"] == snap["now"] == "2027-01-15T08:00:00Z"


def test_snapshot_counts_and_orders_by_volume():
    clock = _Clock()
    stats = RejectionStats(clock=clock)
    stats.record("quiet", 401, "no Authorization header", None)
    clock.now += 5
    stats.record("busy", 401, "unknown token", "aaaa1111")
    stats.record("busy", 429, "unknown token", "bbbb2222")
    snap = stats.snapshot(FailureLimiter())
    assert snap["rejected"] == 3
    assert snap["by_status"] == {"401": 2, "429": 1}
    assert snap["by_reason"] == {"unknown token": 2, "no Authorization header": 1}
    assert [c["client"] for c in snap["top_clients"]] == ["busy", "quiet"]
    assert snap["top_clients"][0]["last_fingerprint"] == "bbbb2222"
    assert snap["top_clients"][1]["last_fingerprint"] is None
    assert snap["top_clients"][1]["last_seen"] == "2027-01-15T08:00:00Z"
    json.dumps(snap)


def test_detail_is_bounded_but_totals_are_not():
    stats = RejectionStats(max_clients=2, clock=_Clock())
    for client in "abca":
        stats.record(client, 401, "unknown token", None)
    snap = stats.snapshot(FailureLimiter(), top=1)
    assert snap["rejected"] == 4
    assert snap["clients_tracked"] == 2
    assert len(snap["top_clients"]) == 1


def test_stats_reject_an_empty_table():
    with pytest.raises(ValueError):
        RejectionStats(max_clients=0)


def test_episodes_are_longest_first_and_skip_quiet_ones():
    clock = _Clock()
    limiter = FailureLimiter(burst=1, per_minute=1, clock=clock, quiet_after=60)
    limiter.check("gone"), limiter.check("gone")
    clock.now += 50
    limiter.check("old"), limiter.check("old")
    clock.now += 20
    limiter.check("new"), limiter.check("new")
    assert limiter.episodes() == [("old", 20.0, 1), ("new", 0.0, 1)]


@pytest.mark.parametrize(
    "raw, names", [("", set()), (" , ", set()), ("a, b,", {"a", "b"})]
)
def test_parse_stats_clients(raw, names):
    assert parse_stats_clients(raw) == names


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    # No DB: the stats must be readable while one is being built, too.
    monkeypatch.setattr(server, "_CONN", None)

    def make(**kwargs):
        return TestClient(
            build_app(
                tokens={ADMIN: "admin", USER: "friend"},
                refresher=Refresher(tmp_path, tmp_path / "none.db"),
                poll_interval=0,
                **kwargs,
            )
        )

    return make


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_auth_stats_reports_rejections_without_token_values(make_client):
    client = make_client(stats_clients=frozenset({"admin"}))
    for _ in range(11):
        client.post("/mcp", headers={**_bearer(RETIRED), "Fly-Client-IP": "203.0.113.7"})
    client.post(f"/t/{RETIRED}/mcp", headers={"Fly-Client-IP": "203.0.113.8"})
    client.post("/mcp", headers={"Authorization": "Zzz x", "Fly-Client-IP": "203.0.113.9"})
    response = client.get("/auth-stats", headers=_bearer(ADMIN))
    assert response.status_code == 200
    snap = response.json()
    assert snap["by_status"] == {"401": 12, "429": 1}
    assert snap["by_reason"] == {
        "unknown token": 11,
        "unknown path token": 1,
        "unsupported auth scheme": 1,  # the caller's own text is not echoed
    }
    assert [t["client"] for t in snap["throttled"]] == ["203.0.113.7"]
    assert snap["top_clients"][0]["client"] == "203.0.113.7"
    assert all(t not in response.text for t in (RETIRED, ADMIN, USER))


def test_auth_stats_is_not_for_every_token(make_client):
    client = make_client(stats_clients=frozenset({"admin"}))
    assert client.get("/auth-stats").status_code == 401
    assert client.get("/auth-stats", headers=_bearer(USER)).status_code == 403
    assert client.get(f"/t/{USER}/auth-stats").status_code == 403


def test_auth_stats_is_closed_unless_configured(make_client):
    assert make_client().get("/auth-stats", headers=_bearer(ADMIN)).status_code == 403
