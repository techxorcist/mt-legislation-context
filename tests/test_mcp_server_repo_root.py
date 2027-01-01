"""Unit tests for the `MT_LEG_REPO_ROOT` override in `mcp_server.server`.

Covers `repo_root()`, `data_root()`, and `_db_path()`: honoring the env var
when set, and defaulting to the code checkout root when unset.
"""

from __future__ import annotations

from pathlib import Path

from mcp_server import server


def test_repo_root_defaults_to_code_root(monkeypatch):
    monkeypatch.delenv("MT_LEG_REPO_ROOT", raising=False)
    assert server.repo_root() == server._CODE_ROOT


def test_data_root_defaults_to_code_root_data(monkeypatch):
    monkeypatch.delenv("MT_LEG_REPO_ROOT", raising=False)
    assert server.data_root() == server._CODE_ROOT / "data"


def test_db_path_defaults_under_code_root_data(monkeypatch):
    monkeypatch.delenv("MT_LEG_REPO_ROOT", raising=False)
    monkeypatch.delenv("MT_LEG_DB_PATH", raising=False)
    assert server._db_path() == server._CODE_ROOT / "data" / "db" / "mt_legislation.db"


def test_repo_root_honors_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("MT_LEG_REPO_ROOT", str(tmp_path))
    assert server.repo_root() == tmp_path.resolve()


def test_data_root_honors_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("MT_LEG_REPO_ROOT", str(tmp_path))
    assert server.data_root() == tmp_path.resolve() / "data"


def test_db_path_honors_repo_root_override(monkeypatch, tmp_path):
    monkeypatch.setenv("MT_LEG_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("MT_LEG_DB_PATH", raising=False)
    assert server._db_path() == tmp_path.resolve() / "data" / "db" / "mt_legislation.db"


def test_db_path_env_still_overrides_repo_root(monkeypatch, tmp_path):
    """MT_LEG_DB_PATH remains the higher-priority override, per existing behavior."""
    monkeypatch.setenv("MT_LEG_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("MT_LEG_DB_PATH", "/custom/db/path.db")
    assert server._db_path() == Path("/custom/db/path.db")
