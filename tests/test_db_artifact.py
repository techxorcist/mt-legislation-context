"""Tests for pipeline.jobs.db_artifact: pack a built DB, fetch and install it.

A git repo with the one-bill fixture tree is built into a DB, packed into a
directory that stands in for the GitHub Release (``file://`` base URL), and
fetched into a separate "server" directory. No network.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from pipeline.db import build as build_mod
from pipeline.db.build import build, build_tmp_path, clean_stale_build_files
from pipeline.jobs import db_artifact as da
from pipeline.jobs import release_assets
from tests.remote_helpers import run_git, write_data_tree


@pytest.fixture
def repo(tmp_path: Path) -> dict:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-b", "main", ".")
    write_data_tree(repo / "data")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-m", "seed data")
    db = repo / "data" / "db" / "mt.db"
    build(db, repo / "data")
    return {"repo": repo, "db": db, "head": run_git(repo, "rev-parse", "HEAD")}


@pytest.fixture
def published(repo: dict, tmp_path: Path) -> dict:
    out = tmp_path / "release"
    descriptor = da.pack(repo["db"], out, run_url="https://example.test/run/1")
    return {**repo, "out": out, "base": out.as_uri(), "descriptor": descriptor}


def _server_db(tmp_path: Path) -> Path:
    path = tmp_path / "server" / "data" / "db" / "mt.db"
    path.parent.mkdir(parents=True)
    return path


def test_asset_names_and_cli(capsys):
    sha = "0123456789abcdef" * 2 + "01234567"
    assert da.asset_names(sha) == (
        "mt_legislation-0123456789ab.db.zst",
        "mt_legislation-0123456789ab.json",
    )
    with pytest.raises(ValueError):
        da.asset_names("not-a-sha")
    assert da.main(["names", "--commit", sha]) == 0
    out = capsys.readouterr().out
    assert "sha12=0123456789ab\n" in out
    assert "asset=mt_legislation-0123456789ab.db.zst\n" in out
    assert "descriptor=mt_legislation-0123456789ab.json\n" in out


def test_pack_writes_asset_descriptor_and_latest(published):
    out, head, desc = published["out"], published["head"], published["descriptor"]
    db_asset, descriptor_name = da.asset_names(head)
    asset = out / db_asset
    assert asset.is_file() and (out / descriptor_name).is_file()
    assert json.loads((out / da.LATEST_NAME).read_text()) == desc
    assert json.loads((out / descriptor_name).read_text()) == desc
    # The descriptor describes the file: values come from the DB's meta and
    # the bytes actually written, not from the environment.
    assert desc["format"] == da.DESCRIPTOR_FORMAT
    assert desc["git_commit"] == head and desc["schema_version"] == build_mod.SCHEMA_VERSION
    assert desc["asset"] == db_asset
    assert desc["sha256"] == hashlib.sha256(asset.read_bytes()).hexdigest()
    assert desc["bytes"] == asset.stat().st_size
    assert desc["db_bytes"] == published["db"].stat().st_size
    assert desc["built_at"] and desc["run_url"] == "https://example.test/run/1"
    assert not list(out.glob("*.tmp-*"))


def test_pack_refuses_a_db_built_outside_git(tmp_path: Path):
    data = tmp_path / "data"
    write_data_tree(data)
    db = data / "db" / "mt.db"
    build(db, data)  # no git repo around it -> meta.git_commit == "unknown"
    with pytest.raises(ValueError, match="unknown"):
        da.pack(db, tmp_path / "out")


def test_fetch_installs_and_verifies(published, tmp_path: Path):
    target = _server_db(tmp_path)
    result = da.fetch_db(target, published["head"], base_url=published["base"])
    assert result.status == da.STATUS_INSTALLED, result.error
    assert result.bytes == published["descriptor"]["bytes"]
    assert result.descriptor == published["descriptor"]
    meta = da._read_meta(target)
    assert meta["git_commit"] == published["head"]
    assert meta["schema_version"] == build_mod.SCHEMA_VERSION
    assert not list(target.parent.glob(".mt.db.building-*"))
    # The installed DB is the same rows the local build produced.
    assert target.stat().st_size == published["db"].stat().st_size


def test_fetch_is_pending_when_nothing_is_published(published, tmp_path: Path):
    target = _server_db(tmp_path)
    result = da.fetch_db(target, "f" * 40, base_url=published["base"])
    assert result.status == da.STATUS_PENDING
    assert not target.exists() and not list(target.parent.iterdir())
    # A release that does not exist at all is also "pending", not an error.
    result = da.fetch_db(target, published["head"], base_url=(tmp_path / "nowhere").as_uri())
    assert result.status == da.STATUS_PENDING


def test_fetch_reports_schema_mismatch_without_downloading(published, tmp_path, monkeypatch):
    out, head = published["out"], published["head"]
    db_asset, descriptor_name = da.asset_names(head)
    desc = json.loads((out / descriptor_name).read_text())
    desc["schema_version"] = "0"
    (out / descriptor_name).write_text(json.dumps(desc))
    opened: list[str] = []
    real = release_assets.open_asset

    def spy(base, asset, token=None):
        opened.append(asset)
        return real(base, asset, token)

    monkeypatch.setattr(release_assets, "open_asset", spy)
    target = _server_db(tmp_path)
    result = da.fetch_db(target, head, base_url=published["base"])
    assert result.status == da.STATUS_SCHEMA_MISMATCH
    assert "expects" in result.error
    assert opened == [descriptor_name]  # the 300 MB asset was never requested
    assert not target.exists()


def test_fetch_rejects_a_tampered_asset_and_leaves_the_db_alone(published, tmp_path):
    out, head = published["out"], published["head"]
    db_asset, _ = da.asset_names(head)
    with (out / db_asset).open("ab") as f:
        f.write(b"\x00trailing garbage")
    target = _server_db(tmp_path)
    target.write_bytes(b"the DB currently served")
    result = da.fetch_db(target, head, base_url=published["base"])
    assert result.status == da.STATUS_FAILED
    assert target.read_bytes() == b"the DB currently served"
    assert not list(target.parent.glob(".mt.db.building-*"))


def test_fetch_rejects_a_db_whose_meta_disagrees(published, tmp_path):
    """A descriptor and asset republished under another commit's names must
    not install: the DB's own meta is the last word."""
    out, head = published["out"], published["head"]
    other = "a" * 40
    src_asset, src_desc = da.asset_names(head)
    dst_asset, dst_desc = da.asset_names(other)
    (out / dst_asset).write_bytes((out / src_asset).read_bytes())
    desc = json.loads((out / src_desc).read_text())
    desc.update(git_commit=other, asset=dst_asset)
    (out / dst_desc).write_text(json.dumps(desc))
    target = _server_db(tmp_path)
    result = da.fetch_db(target, other, base_url=published["base"])
    assert result.status == da.STATUS_FAILED
    assert "meta says" in result.error
    assert not target.exists()


def test_fetch_rejects_a_descriptor_for_a_different_commit(published, tmp_path):
    out, head = published["out"], published["head"]
    _, descriptor_name = da.asset_names(head)
    desc = json.loads((out / descriptor_name).read_text())
    desc["git_commit"] = "b" * 40
    (out / descriptor_name).write_text(json.dumps(desc))
    result = da.fetch_db(_server_db(tmp_path), head, base_url=published["base"])
    assert result.status == da.STATUS_FAILED and "not" in result.error


def test_fetch_cli_exit_codes(published, tmp_path):
    target = _server_db(tmp_path)
    args = ["fetch", "--db-path", str(target), "--base-url", published["base"]]
    assert da.main([*args, "--commit", published["head"]]) == 0
    assert da.main([*args, "--commit", "e" * 40]) == 3


def test_clean_stale_build_files_removes_dead_writers_only(tmp_path: Path):
    db = tmp_path / "mt.db"
    dead = subprocess.Popen(["true"])
    dead.wait()
    live = os.getppid()
    names = {
        "dead": f".mt.db.building-{dead.pid}.tmp",
        "dead_journal": f".mt.db.building-{dead.pid}.tmp-journal",
        "live": f".mt.db.building-{live}.tmp",
        "live_journal": f".mt.db.building-{live}.tmp-journal",
        "mine": build_tmp_path(db).name,
        "other": ".other.db.building-1.tmp",
        "unrelated": "mt.db",
    }
    for name in names.values():
        (tmp_path / name).write_bytes(b"x")
    removed = {p.name for p in clean_stale_build_files(db)}
    assert removed == {names["dead"], names["dead_journal"], names["mine"]}
    assert (tmp_path / names["live"]).exists() and (tmp_path / names["live_journal"]).exists()
    assert (tmp_path / names["other"]).exists() and (tmp_path / names["unrelated"]).exists()


def test_clean_stale_build_files_ignores_a_reused_pid_once_the_file_is_old(tmp_path: Path):
    """The container's server gets the same low pid every boot, so a leftover
    from a previous container's process looks 'in use' forever by pid alone
    (2026-10-20: a two-day-old 520 MB temp file survived the first cleanup).
    Age settles it: nothing here writes a temp file for hours."""
    db = tmp_path / "mt.db"
    live = os.getppid()
    old = tmp_path / f".mt.db.building-{live}.tmp"
    old_journal = tmp_path / f".mt.db.building-{live}.tmp-journal"
    fresh = tmp_path / f".mt.db.building-{live + 1}.tmp"  # may or may not be alive; fresh anyway
    for p in (old, old_journal, fresh):
        p.write_bytes(b"x")
    two_days_ago = time.time() - 2 * 86400
    os.utime(old, (two_days_ago, two_days_ago))
    os.utime(old_journal, (two_days_ago, two_days_ago))
    removed = {p.name for p in clean_stale_build_files(db)}
    assert {old.name, old_journal.name} <= removed
    # The age rule is a parameter: with no age limit, a live pid still protects its file.
    (tmp_path / f".mt.db.building-{live}.tmp").write_bytes(b"x")
    os.utime(tmp_path / f".mt.db.building-{live}.tmp", (two_days_ago, two_days_ago))
    assert clean_stale_build_files(db, max_age=float("inf")) == []


def test_build_cleans_stale_files_first(tmp_path: Path):
    data = tmp_path / "data"
    write_data_tree(data)
    db = data / "db" / "mt.db"
    db.parent.mkdir(parents=True)
    dead = subprocess.Popen(["true"])
    dead.wait()
    junk = db.parent / f".mt.db.building-{dead.pid}.tmp"
    junk.write_bytes(b"x" * 10)
    build(db, data)
    assert db.exists() and not junk.exists()
