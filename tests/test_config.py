"""Tests for pipeline.config.load_session_config and the live-session helpers."""

import pytest

from pipeline.config import live_session_id, live_sessions, load_session_config


def test_load_session_config_returns_expected_active_session():
    """2027 (the 70th Legislature) is the active session: live sessionId 3,
    provisioned upstream in September 2026, convening 2027-01-04."""
    config = load_session_config()

    assert config["active"] == {
        "sessionId": 3,
        "sessionOrdinal": 20271,
        "legislatureOrdinal": 70,
    }
    assert config["watch"] is True
    entry = config["sessions"]["20271"]
    assert entry["plane"] == "live" and entry["sessionId"] == 3
    assert entry["legislatureOrdinal"] == 70 and entry["houseBlastThreshold"] == 55
    # 2025 stays on the live plane, with its own API id, until it moves to
    # the archive API (RUNBOOK section 8); the scheduled scrape covers both.
    assert config["sessions"]["20251"]["plane"] == "live"
    assert config["sessions"]["20251"]["sessionId"] == 2


def test_load_session_config_is_independent_of_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    config = load_session_config()

    assert config["active"]["sessionId"] == 3


def test_committed_config_has_two_live_sessions_during_the_interim():
    """--all-live is 2025 and 2027 until 2025 reaches the archive plane; the
    archive sessions have no API id and never qualify."""
    config = load_session_config()
    assert [s["sessionOrdinal"] for s in live_sessions(config)] == [20251, 20271]
    assert live_session_id(config, 20251) == 2
    assert live_session_id(config, 20271) == 3
    with pytest.raises(KeyError, match="20231 has no sessionId"):
        live_session_id(config, 20231)


def _config(**overrides) -> dict:
    base = {
        "active": {"sessionId": 3, "sessionOrdinal": 20271, "legislatureOrdinal": 70},
        "sessions": {
            "20231": {"sessionOrdinal": 20231, "plane": "archive"},
            "20251": {"sessionOrdinal": 20251, "plane": "live", "sessionId": 2},
            "20271": {"sessionOrdinal": 20271, "plane": "live", "sessionId": 3},
        },
    }
    return {**base, **overrides}


def test_live_sessions_is_every_live_plane_entry_with_an_id_in_order():
    """The interim shape after provisioning: 2025 stays scraped beside 2027
    until it moves to the archive plane, which is the one thing that removes
    it from the list."""
    assert [s["sessionOrdinal"] for s in live_sessions(_config())] == [20251, 20271]
    archived = _config()
    archived["sessions"]["20251"]["plane"] = "archive"
    assert [s["sessionOrdinal"] for s in live_sessions(archived)] == [20271]
    # A live entry without an id is not scrapeable and is not listed.
    unprovisioned = _config()
    del unprovisioned["sessions"]["20271"]["sessionId"]
    assert [s["sessionOrdinal"] for s in live_sessions(unprovisioned)] == [20251]


def test_live_session_id_prefers_the_entry_and_falls_back_to_active():
    config = _config()
    assert live_session_id(config, 20251) == 2
    assert live_session_id(config, 20271) == 3
    # A config that predates per-session ids still resolves the active one.
    del config["sessions"]["20271"]["sessionId"]
    assert live_session_id(config, 20271) == 3
    # ...but never guesses for anything else: that wrote one session's bills
    # under another's directory.
    with pytest.raises(KeyError):
        live_session_id(config, 20231)
