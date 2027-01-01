"""Pure unit tests for mcp_server.auth (no DB, no git)."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from mcp_server.auth import (
    BearerAuthMiddleware,
    FailureLimiter,
    describe_tokens,
    parse_tokens,
    rate_limit_key,
    redact_path,
    token_fingerprint,
)

TOKEN = "a" * 32
OTHER = "b" * 32


# --- parse_tokens --------------------------------------------------------


def test_single_entry():
    assert parse_tokens(f"{TOKEN}:jason") == {TOKEN: "jason"}


def test_multiple_entries_with_whitespace():
    raw = f" {TOKEN} : jason , {OTHER}:github-actions "
    assert parse_tokens(raw) == {TOKEN: "jason", OTHER: "github-actions"}


def test_missing_separator():
    with pytest.raises(ValueError, match="entry 1"):
        parse_tokens("justatokennoseparator")


def test_empty_token():
    with pytest.raises(ValueError, match="entry 1"):
        parse_tokens(":jason")


def test_empty_name():
    with pytest.raises(ValueError, match="entry 2"):
        parse_tokens(f"{TOKEN}:jason,{OTHER}:")


def test_duplicate_token():
    with pytest.raises(ValueError, match="entry 2"):
        parse_tokens(f"{TOKEN}:jason,{TOKEN}:other")


def test_error_references_index_not_token_value():
    secret = "supersecrettokenvalue1234567890ab"
    with pytest.raises(ValueError) as exc:
        parse_tokens(f"{secret}:jason,{secret}:other")
    assert "entry 2" in str(exc.value)
    assert secret not in str(exc.value)


def test_short_token_logs_warning(caplog):
    with caplog.at_level("WARNING", logger="mcp_server.auth"):
        parse_tokens("short:jason")
    assert any("16 chars" in r.message for r in caplog.records)
    # Even the warning must not include the token value.
    assert all("short:" not in r.getMessage() for r in caplog.records)


# --- BearerAuthMiddleware ------------------------------------------------


async def _echo_app(scope, receive, send):
    assert scope["type"] == "http"
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/plain")],
        }
    )
    # Echo the (possibly rewritten) path so tests can assert on it.
    await send(
        {"type": "http.response.body", "body": scope["path"].encode()}
    )


@pytest.fixture
def client() -> TestClient:
    app = BearerAuthMiddleware(
        _echo_app, tokens={TOKEN: "jason", OTHER: "gha"}
    )
    return TestClient(app)


def test_no_header_401(client):
    r = client.get("/anything")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json() == {"error": "unauthorized"}


def test_wrong_scheme_401(client):
    r = client.get("/x", headers={"Authorization": f"Basic {TOKEN}"})
    assert r.status_code == 401


def test_wrong_token_401(client):
    r = client.get("/x", headers={"Authorization": "Bearer " + "c" * 32})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def test_valid_token_200(client):
    r = client.get("/x", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    assert r.text == "/x"


def test_second_configured_token_200(client):
    r = client.get("/x", headers={"Authorization": f"Bearer {OTHER}"})
    assert r.status_code == 200


def test_healthz_exempt(client):
    assert client.get("/healthz").status_code == 200


def test_oauth_discovery_exempt_not_401(client):
    # RFC 9728 discovery must be answerable without credentials. The app
    # behind us has no such route, so the client sees a 404 ("no OAuth
    # here") rather than a 401 ("OAuth required, metadata unreadable").
    for path in (
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
    ):
        r = client.get(path)
        assert r.status_code != 401, path
        assert r.text == path


def test_discovery_exemption_is_prefix_scoped(client):
    # Only the discovery namespace is open; a lookalike must still 401.
    assert client.get("/.well-knownx/oauth-protected-resource").status_code == 401
    assert client.get("/mcp/.well-known/oauth-protected-resource").status_code == 401


def test_dcr_register_exempt_not_401(client):
    # Clients probe RFC 7591 dynamic client registration after discovery.
    r = client.post("/register", json={})
    assert r.status_code != 401


def test_discovery_probe_carrying_path_token_never_logs_it(client, caplog):
    # The exact production probe: exempt, so it must not 401 — and even the
    # request line must not carry the token into the log.
    with caplog.at_level("DEBUG", logger="mcp_server.auth"):
        r = client.get(
            f"/.well-known/oauth-protected-resource/t/{TOKEN}/mcp"
        )
    assert r.status_code != 401
    assert all(TOKEN not in rec.getMessage() for rec in caplog.records)


def test_discovery_exemption_logs_no_warning(client, caplog):
    with caplog.at_level("WARNING", logger="mcp_server.auth"):
        client.get("/.well-known/oauth-protected-resource")
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_case_insensitive_scheme(client):
    r = client.get("/x", headers={"Authorization": f"bEaReR {TOKEN}"})
    assert r.status_code == 200


def test_token_fingerprint_is_stable_and_not_the_token():
    fp = token_fingerprint(TOKEN)
    assert fp == token_fingerprint(TOKEN)
    assert len(fp) == 8
    assert fp not in TOKEN
    assert TOKEN not in fp
    assert fp != token_fingerprint(OTHER)


def test_describe_tokens_names_and_fingerprints_only():
    desc = describe_tokens({TOKEN: "jason", OTHER: "gha"})
    assert "jason" in desc and "gha" in desc
    assert token_fingerprint(TOKEN) in desc
    assert TOKEN not in desc and OTHER not in desc


# --- rejection logging ----------------------------------------------------


def test_missing_header_logs_reason(client, caplog):
    with caplog.at_level("WARNING", logger="mcp_server.auth"):
        client.get("/mcp")
    warnings = [r.getMessage() for r in caplog.records]
    assert any("no Authorization header" in m for m in warnings)
    assert any("/mcp" in m for m in warnings)


def test_wrong_scheme_logs_scheme_not_credentials(client, caplog):
    with caplog.at_level("WARNING", logger="mcp_server.auth"):
        client.get("/mcp", headers={"Authorization": f"Basic {TOKEN}"})
    warnings = [r.getMessage() for r in caplog.records]
    assert any("Basic" in m for m in warnings)
    assert all(TOKEN not in m for m in warnings)


def test_unknown_token_logs_fingerprint_not_value(client, caplog):
    bad = "c" * 32
    with caplog.at_level("WARNING", logger="mcp_server.auth"):
        client.get("/mcp", headers={"Authorization": f"Bearer {bad}"})
    warnings = [r.getMessage() for r in caplog.records]
    assert any(token_fingerprint(bad) in m for m in warnings)
    assert all(bad not in m for m in warnings)


def test_valid_token_logs_no_warning(client, caplog):
    with caplog.at_level("WARNING", logger="mcp_server.auth"):
        client.get("/x", headers={"Authorization": f"Bearer {TOKEN}"})
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


# --- path-embedded tokens (/t/<token>/...) --------------------------------


def test_path_token_valid_rewrites_path(client):
    r = client.post(f"/t/{TOKEN}/mcp")
    assert r.status_code == 200
    assert r.text == "/mcp"


def test_path_token_deep_path(client):
    r = client.post(f"/t/{OTHER}/refresh")
    assert r.status_code == 200
    assert r.text == "/refresh"


def test_path_token_unknown_401_with_fingerprint(client, caplog):
    bad = "d" * 32
    with caplog.at_level("WARNING", logger="mcp_server.auth"):
        r = client.post(f"/t/{bad}/mcp")
    assert r.status_code == 401
    messages = [rec.getMessage() for rec in caplog.records]
    assert any(token_fingerprint(bad) in m for m in messages)
    # Neither the bad token nor any raw path containing it may be logged.
    assert all(bad not in m for m in messages)


def test_path_token_valid_never_logged(client, caplog):
    with caplog.at_level("DEBUG", logger="mcp_server.auth"):
        client.post(f"/t/{TOKEN}/mcp")
    assert all(
        TOKEN not in rec.getMessage() for rec in caplog.records
    )


def test_path_token_bare_no_rest_is_root(client):
    r = client.get(f"/t/{TOKEN}")
    assert r.status_code == 200
    assert r.text == "/"


def test_path_prefix_without_token_401(client):
    assert client.post("/t//mcp").status_code == 401
    assert client.post("/t/").status_code == 401


def test_header_beats_path_when_both_present(client):
    # Valid header + garbage path token: header wins, path NOT rewritten
    # (the /t/ URL is only meaningful as an auth vehicle).
    r = client.post(
        f"/t/{'e' * 32}/mcp", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert r.status_code == 200
    assert r.text == "/mcp"


def test_redact_path():
    assert redact_path(f"/t/{TOKEN}/mcp") == "/t/<redacted>/mcp"
    assert redact_path(f"/t/{TOKEN}") == "/t/<redacted>"
    assert redact_path(f"/t/{TOKEN}/mcp?x=1") == "/t/<redacted>/mcp?x=1"
    assert redact_path("/mcp") == "/mcp"
    assert redact_path("/healthz") == "/healthz"


def test_redact_path_token_not_at_start():
    # Regression: OAuth discovery appends the resource path to a well-known
    # prefix, so the token lands mid-path. An anchored pattern logged it in
    # the clear. Observed in production 2026-07-30.
    probe = f"/.well-known/oauth-protected-resource/t/{TOKEN}/mcp"
    redacted = redact_path(probe)
    assert TOKEN not in redacted
    assert redacted == "/.well-known/oauth-protected-resource/t/<redacted>/mcp"


def test_redact_path_leaves_non_token_segments_alone():
    # "t" must be a whole path segment, not any segment starting with t.
    assert redact_path("/tools/list") == "/tools/list"
    assert redact_path("/mcp/text/HB-2") == "/mcp/text/HB-2"


def test_first_connect_logged_info_then_debug(client, caplog):
    with caplog.at_level("DEBUG", logger="mcp_server.auth"):
        client.get("/x", headers={"Authorization": f"Bearer {TOKEN}"})
        client.get("/x", headers={"Authorization": f"Bearer {TOKEN}"})
    infos = [r for r in caplog.records if r.levelname == "INFO"]
    assert len(infos) == 1
    assert "jason" in infos[0].getMessage()
    # Token values never appear in logs.
    assert all(TOKEN not in r.getMessage() for r in caplog.records)


# --- FailureLimiter ------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_limiter_allows_the_burst_then_says_how_long_to_wait():
    clock = _Clock()
    limiter = FailureLimiter(burst=3, per_minute=6, clock=clock)
    assert [limiter.check("a") for _ in range(3)] == [None, None, None]
    assert limiter.check("a") == pytest.approx(10.0)  # one token per 10 s
    assert limiter.throttled("a") == 1
    assert limiter.check("b") is None  # another client is unaffected


def test_limiter_refills_with_time_but_never_past_the_burst():
    clock = _Clock()
    limiter = FailureLimiter(burst=2, per_minute=6, clock=clock)
    limiter.check("a"), limiter.check("a")
    assert limiter.check("a") is not None
    clock.now += 10
    assert limiter.check("a") is None
    clock.now += 3600
    assert [limiter.check("a") for _ in range(3)][:2] == [None, None]
    assert limiter.check("a") is not None


def test_limiter_table_is_bounded_and_drops_the_least_recent_client():
    limiter = FailureLimiter(burst=1, per_minute=1, max_clients=2, clock=_Clock())
    limiter.check("a"), limiter.check("b")
    limiter.check("a")  # a is now the most recent
    limiter.check("c")  # evicts b
    assert limiter.check("a") is not None  # a kept its empty bucket
    assert limiter.check("b") is None  # b starts over
    assert len(limiter._clients) == 2


def test_limiter_unknown_client_has_no_throttled_count():
    limiter = FailureLimiter(clock=_Clock())
    assert limiter.throttled("never-seen") == 0
    assert limiter.reports() == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"burst": 0},
        {"per_minute": 0},
        {"max_clients": 0},
        {"quiet_after": 0},
        {"report_every": 0},
    ],
)
def test_limiter_rejects_settings_that_could_never_allow(kwargs):
    with pytest.raises(ValueError):
        FailureLimiter(**kwargs)


# --- rate limiting in the middleware --------------------------------------


@pytest.fixture
def limited():
    clock = _Clock()
    app = BearerAuthMiddleware(
        _echo_app,
        tokens={TOKEN: "jason"},
        failure_limiter=FailureLimiter(burst=2, per_minute=6, clock=clock),
    )
    return TestClient(app), clock


BAD = {"Authorization": f"Bearer {OTHER}"}
GOOD = {"Authorization": f"Bearer {TOKEN}"}


def test_failures_past_the_burst_get_429_with_retry_after(limited):
    client, _ = limited
    assert [client.get("/mcp", headers=BAD).status_code for _ in range(2)] == [401, 401]
    response = client.get("/mcp", headers=BAD)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "10"
    assert "www-authenticate" not in response.headers


def test_a_valid_token_is_never_limited(limited):
    client, _ = limited
    for _ in range(5):
        client.get("/mcp", headers=BAD)
    assert client.get("/mcp", headers=BAD).status_code == 429
    assert client.get("/mcp", headers=GOOD).status_code == 200
    assert client.get(f"/t/{TOKEN}/mcp").status_code == 200


def test_exempt_paths_are_never_limited(limited):
    client, _ = limited
    for _ in range(5):
        client.get("/mcp")
    assert client.get("/healthz").status_code == 200
    assert client.get("/.well-known/oauth-protected-resource").status_code == 200
    assert client.post("/register").status_code == 200


def test_the_allowance_comes_back_with_time(limited):
    client, clock = limited
    for _ in range(3):
        client.get("/mcp", headers=BAD)
    clock.now += 10
    assert client.get("/mcp", headers=BAD).status_code == 401
    assert client.get("/mcp", headers=BAD).status_code == 429


def test_clients_are_told_apart_by_fly_client_ip(limited):
    client, _ = limited
    one = {**BAD, "Fly-Client-IP": "203.0.113.1"}
    two = {**BAD, "Fly-Client-IP": "203.0.113.2"}
    for _ in range(3):
        client.get("/mcp", headers=one)
    assert client.get("/mcp", headers=one).status_code == 429
    assert client.get("/mcp", headers=two).status_code == 401


def _auth_messages(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "mcp_server.auth"]


def test_a_nonstop_retrier_logs_one_start_and_one_end(limited, caplog):
    client, clock = limited
    with caplog.at_level("WARNING", logger="mcp_server.auth"):
        statuses = []
        for _ in range(60):  # one a second: a 401 is earned back every 10 s
            statuses.append(client.get(f"/t/{OTHER}/mcp").status_code)
            clock.now += 1
        assert statuses.count(401) > 2  # refills happened mid-storm...
        messages = _auth_messages(caplog)
        assert sum(m.startswith("401 ") for m in messages) == 2  # ...unlogged
        assert sum(m.startswith("429 started") for m in messages) == 1
        assert not any(m.startswith("429 ended") for m in messages)

        clock.now += 60
        client.get("/healthz")  # the client never returns; a probe notices
        client.get("/healthz")
    messages = _auth_messages(caplog)
    ended = [m for m in messages if m.startswith("429 ended")]
    assert ended == [
        "429 ended for testclient: 58 request(s) rejected while throttled"
    ]
    assert all(OTHER not in m for m in messages)


def test_rejections_are_logged_again_after_an_episode_ends(limited, caplog):
    client, clock = limited
    for _ in range(3):
        client.get("/mcp", headers=BAD)
    clock.now += 60
    caplog.clear()
    with caplog.at_level("WARNING", logger="mcp_server.auth"):
        client.get("/mcp", headers=BAD)
    messages = _auth_messages(caplog)
    assert [m[:9] for m in messages] == ["429 ended", "401 GET /"]


def test_limiter_reports_a_long_episode_periodically():
    clock = _Clock()
    limiter = FailureLimiter(burst=1, per_minute=1, clock=clock, report_every=100)
    lines = []
    for _ in range(250):
        limiter.check("a")
        lines += limiter.reports()
        clock.now += 1
    assert len(lines) == 2
    assert all(line.startswith("429 ongoing for a: ") for line in lines)


def test_limiter_eviction_drops_the_episode_too():
    limiter = FailureLimiter(burst=1, per_minute=1, max_clients=1, clock=_Clock())
    limiter.check("a"), limiter.check("a")
    assert limiter.throttled("a") == 1
    limiter.check("b")
    assert limiter.throttled("a") == 0
    assert not limiter._episodes


@pytest.mark.parametrize(
    "address, key",
    [
        ("203.0.113.1", "203.0.113.1"),
        ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
        ("2001:db8:1:2::", "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.1", "203.0.113.1"),
        ("fe80::1%eth0", "fe80::/64"),
        ("testclient", "testclient"),
        ("?", "?"),
        ("", ""),
    ],
)
def test_rate_limit_key(address, key):
    assert rate_limit_key(address) == key


def test_ipv6_addresses_in_one_64_share_an_allowance(limited):
    client, _ = limited

    def get(ip):
        return client.get("/mcp", headers={**BAD, "Fly-Client-IP": ip}).status_code

    assert [get(f"2001:db8::{i}") for i in range(1, 4)] == [401, 401, 429]
    assert get("2001:db8:0:1::1") == 401  # the next /64 over
