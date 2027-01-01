"""Tests for pipeline.jobs.pack_text + pipeline.jobs.fetch_text_packs.

The pack/fetch pair is the historical-text distribution mechanism: closed
sessions' extracted markdown ships as checksummed release assets rather than
committed files. These tests cover the invariants the scheme rests on:
deterministic archives, checksum enforcement on fetch, safe extraction, and
the sha-based install check (issue #18) that decides skip vs. reinstall.
"""

from __future__ import annotations

import json
import shutil
import tarfile
from pathlib import Path

import pytest

from pipeline.jobs import fetch_text_packs, pack_text


@pytest.fixture()
def data_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    text = root / "text" / "20052"
    (text / "HB-1" / "bill_text").mkdir(parents=True)
    (text / "HB-1" / "bill_text" / "HB0001.md").write_text("house bill one\n")
    (text / "SB-1" / "fiscal_note").mkdir(parents=True)
    (text / "SB-1" / "fiscal_note" / "SB0001.md").write_text("fiscal note\n")
    return root


def _pack(data_root: Path, out_dir: Path) -> dict:
    entry = pack_text.build_pack(
        data_root / "text" / "20052", 20052, out_dir / "text-20052.tar.xz"
    )
    manifest = pack_text.load_manifest(data_root)
    manifest["packs"]["20052"] = entry
    pack_text.write_manifest(data_root, manifest)
    return entry


def test_pack_is_deterministic(data_root: Path, tmp_path: Path) -> None:
    a = pack_text.build_pack(
        data_root / "text" / "20052", 20052, tmp_path / "a.tar.xz"
    )
    b = pack_text.build_pack(
        data_root / "text" / "20052", 20052, tmp_path / "b.tar.xz"
    )
    assert a["sha256"] == b["sha256"]
    assert a["files"] == 2


def test_pack_members_are_normalized(data_root: Path, tmp_path: Path) -> None:
    pack_text.build_pack(data_root / "text" / "20052", 20052, tmp_path / "p.tar.xz")
    with tarfile.open(tmp_path / "p.tar.xz") as tar:
        members = tar.getmembers()
    names = [m.name for m in members]
    assert names == sorted(names)
    assert all(m.name.startswith("20052/") for m in members)
    assert all(m.mtime == 0 and m.uid == 0 and m.mode == 0o644 for m in members)


def test_fetch_roundtrip_and_skip(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    out_dir = tmp_path / "dist"
    entry = _pack(data_root, out_dir)
    original = sorted(
        (p.relative_to(data_root), p.read_text())
        for p in (data_root / "text" / "20052").rglob("*.md")
    )

    # Simulate a fresh consumer checkout: manifest present, text absent.
    consumer = tmp_path / "consumer"
    (consumer / "data").mkdir(parents=True)
    (consumer / "data" / pack_text.MANIFEST_NAME).write_text(
        (data_root / pack_text.MANIFEST_NAME).read_text()
    )
    monkeypatch.setenv("MT_LEG_TEXT_PACK_BASE_URL", out_dir.as_uri())

    assert fetch_text_packs.main(["--data-root", str(consumer / "data")]) == 0
    fetched = sorted(
        (p.relative_to(consumer / "data"), p.read_text())
        for p in (consumer / "data" / "text" / "20052").rglob("*.md")
    )
    assert fetched == original

    # The install is recorded by sha, not merely by the tree's presence.
    marker = fetch_text_packs.marker_path(consumer / "data" / "text", "20052")
    assert json.loads(marker.read_text())["sha256"] == entry["sha256"]

    # Second run: sha matches -> skip, still success, and it says so.
    assert fetch_text_packs.main(["--data-root", str(consumer / "data")]) == 0
    out = capsys.readouterr().out
    assert "up to date" in out and entry["sha256"][:12] in out
    assert "skipped" in out


def _consumer(data_root: Path, tmp_path: Path) -> Path:
    """A fresh consumer data root holding only the manifest (no text yet)."""
    consumer = tmp_path / "consumer" / "data"
    consumer.mkdir(parents=True)
    _sync_manifest(data_root, consumer)
    return consumer


def _sync_manifest(data_root: Path, consumer: Path) -> None:
    (consumer / pack_text.MANIFEST_NAME).write_text(
        (data_root / pack_text.MANIFEST_NAME).read_text()
    )


def _recut(data_root: Path, out_dir: Path) -> dict:
    """Re-cut 20052's pack with changed content, clobbering the asset."""
    text = data_root / "text" / "20052" / "HB-1" / "bill_text" / "HB0001.md"
    text.write_text("house bill one, OCR'd\n")
    return _pack(data_root, out_dir)


def test_fetch_reinstalls_when_pack_sha_changes(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """The bite of issue #18: a re-cut, re-uploaded pack must actually land."""
    out_dir = tmp_path / "dist"
    first = _pack(data_root, out_dir)
    consumer = _consumer(data_root, tmp_path)
    monkeypatch.setenv("MT_LEG_TEXT_PACK_BASE_URL", out_dir.as_uri())
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0
    installed = consumer / "text" / "20052" / "HB-1" / "bill_text" / "HB0001.md"
    assert installed.read_text() == "house bill one\n"

    second = _recut(data_root, out_dir)
    assert second["sha256"] != first["sha256"]
    _sync_manifest(data_root, consumer)
    capsys.readouterr()

    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0
    out = capsys.readouterr().out
    assert "changed, reinstalling" in out
    assert first["sha256"][:12] in out and second["sha256"][:12] in out
    assert installed.read_text() == "house bill one, OCR'd\n"
    marker = fetch_text_packs.marker_path(consumer / "text", "20052")
    assert json.loads(marker.read_text())["sha256"] == second["sha256"]
    # The swap left no staging debris beside the tree.
    assert sorted(p.name for p in (consumer / "text").iterdir()) == [
        ".pack-20052.json",
        "20052",
    ]


def test_fetch_adopts_existing_tree_without_marker(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """First run after this change: an already-unpacked pack is adopted, not
    re-downloaded (the whole historical corpus would otherwise come down)."""
    out_dir = tmp_path / "dist"
    entry = _pack(data_root, out_dir)
    consumer = _consumer(data_root, tmp_path)
    # Pre-existing tree, no marker -- exactly a pre-#18 checkout / Fly volume.
    stale = consumer / "text" / "20052" / "HB-1" / "bill_text"
    stale.mkdir(parents=True)
    (stale / "HB0001.md").write_text("house bill one\n")

    def _no_network(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("adoption must not download")

    monkeypatch.setattr(fetch_text_packs, "_download", _no_network)
    monkeypatch.setenv("MT_LEG_TEXT_PACK_BASE_URL", out_dir.as_uri())

    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0
    out = capsys.readouterr().out
    assert "present without marker" in out and "adopted" in out
    marker = fetch_text_packs.marker_path(consumer / "text", "20052")
    assert json.loads(marker.read_text())["sha256"] == entry["sha256"]

    # Adoption is one-time: the next run is an ordinary sha match.
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0
    assert "up to date" in capsys.readouterr().out


def test_fetch_reinstalls_when_tree_is_missing(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """A marker without a tree (operator rm -rf, half-cleaned volume) must
    refetch rather than trust the marker."""
    out_dir = tmp_path / "dist"
    entry = _pack(data_root, out_dir)
    consumer = _consumer(data_root, tmp_path)
    monkeypatch.setenv("MT_LEG_TEXT_PACK_BASE_URL", out_dir.as_uri())
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0

    shutil.rmtree(consumer / "text" / "20052")
    marker = fetch_text_packs.marker_path(consumer / "text", "20052")
    assert marker.exists()  # marker survives the manual deletion
    capsys.readouterr()

    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0
    out = capsys.readouterr().out
    assert "unpacked" in out and "up to date" not in out
    assert (
        consumer / "text" / "20052" / "HB-1" / "bill_text" / "HB0001.md"
    ).read_text() == "house bill one\n"
    assert json.loads(marker.read_text())["sha256"] == entry["sha256"]


def test_marker_survives_interrupted_reinstall(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a reinstall dies before recording the new sha, the OLD marker must
    still be in place -- a mismatch that the next run retries. The failure mode
    to avoid is a stale-looking tree that reads as current."""
    out_dir = tmp_path / "dist"
    first = _pack(data_root, out_dir)
    consumer = _consumer(data_root, tmp_path)
    monkeypatch.setenv("MT_LEG_TEXT_PACK_BASE_URL", out_dir.as_uri())
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0

    second = _recut(data_root, out_dir)
    _sync_manifest(data_root, consumer)

    def _boom(*args, **kwargs):
        raise OSError("volume full")

    monkeypatch.setattr(fetch_text_packs, "write_marker", _boom)
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 1

    marker = fetch_text_packs.marker_path(consumer / "text", "20052")
    assert json.loads(marker.read_text())["sha256"] == first["sha256"]

    monkeypatch.undo()
    monkeypatch.setenv("MT_LEG_TEXT_PACK_BASE_URL", out_dir.as_uri())
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0
    assert json.loads(marker.read_text())["sha256"] == second["sha256"]


def test_failed_reinstall_swap_restores_previous_text(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """If the swap-in of the new tree fails after the old one was moved aside,
    the old tree must be put back and the run must report failure. Reporting
    "kept existing" here (the fresh-install race's wording) would be a lie: the
    previous tree is inside the staging dir and about to be deleted, so the
    session would end up with no text while the process exited 0."""
    out_dir = tmp_path / "dist"
    first = _pack(data_root, out_dir)
    consumer = _consumer(data_root, tmp_path)
    monkeypatch.setenv("MT_LEG_TEXT_PACK_BASE_URL", out_dir.as_uri())
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0

    second = _recut(data_root, out_dir)
    _sync_manifest(data_root, consumer)

    real_replace = fetch_text_packs.os.replace

    def flaky_replace(src, dst):
        # Fail only the swap-in of the freshly unpacked tree; the move-aside
        # and the restore (both rooted elsewhere) must go through.
        src_path = Path(src)
        if src_path.name == "20052" and src_path.parent.name.startswith(".tmp-pack-"):
            raise OSError("no space left on device")
        return real_replace(src, dst)

    monkeypatch.setattr(fetch_text_packs.os, "replace", flaky_replace)
    capsys.readouterr()
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 1
    err = capsys.readouterr().err
    assert "reinstall swap failed" in err and "restored" in err
    assert "kept existing" not in err

    installed = consumer / "text" / "20052" / "HB-1" / "bill_text" / "HB0001.md"
    assert installed.read_text() == "house bill one\n"  # the ORIGINAL text
    marker = fetch_text_packs.marker_path(consumer / "text", "20052")
    assert json.loads(marker.read_text())["sha256"] == first["sha256"]

    # And the retry, once the volume is healthy again, still converges.
    monkeypatch.setattr(fetch_text_packs.os, "replace", real_replace)
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0
    assert installed.read_text() == "house bill one, OCR'd\n"
    assert json.loads(marker.read_text())["sha256"] == second["sha256"]
    assert sorted(p.name for p in (consumer / "text").iterdir()) == [
        ".pack-20052.json",
        "20052",
    ]


def test_unreadable_marker_reads_as_unknown(tmp_path: Path) -> None:
    """A truncated/garbage marker must adopt-on-next-run, not crash."""
    text_root = tmp_path / "text"
    text_root.mkdir()
    fetch_text_packs.marker_path(text_root, "20052").write_text("{ not json")
    assert fetch_text_packs.read_marker(text_root, "20052") is None
    assert fetch_text_packs.read_marker(text_root, "19991") is None


def test_fetch_rejects_checksum_mismatch(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "dist"
    _pack(data_root, out_dir)
    manifest_path = data_root / pack_text.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["packs"]["20052"]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest))

    consumer_text = data_root / "text" / "20052"
    for p in sorted(consumer_text.rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()
    consumer_text.rmdir() if consumer_text.exists() else None

    monkeypatch.setenv("MT_LEG_TEXT_PACK_BASE_URL", out_dir.as_uri())
    assert fetch_text_packs.main(["--data-root", str(data_root)]) == 1
    assert not (data_root / "text" / "20052").exists()  # nothing partial


def test_fetch_racing_writer_keeps_existing(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent fetcher creating the destination between the exists()
    check and the final rename must fail only this pack's install (kept
    existing), not abort the run with an uncaught OSError."""
    out_dir = tmp_path / "dist"
    entry = _pack(data_root, out_dir)

    consumer = tmp_path / "consumer" / "data"
    consumer.mkdir(parents=True)
    text_root = consumer / "text"
    racer_file = text_root / "20052" / "racer.md"

    real_replace = fetch_text_packs.os.replace

    def racing_replace(src, dst):
        # The racing writer lands just before our rename.
        racer_file.parent.mkdir(parents=True, exist_ok=True)
        racer_file.write_text("racing writer won\n")
        return real_replace(src, dst)

    monkeypatch.setattr(fetch_text_packs.os, "replace", racing_replace)
    ok, message = fetch_text_packs.fetch_pack(
        "20052", entry, out_dir.as_uri(), text_root
    )
    assert ok
    assert "kept existing" in message
    assert racer_file.read_text() == "racing writer won\n"


def test_fetch_unknown_ordinal_and_empty_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "data"
    root.mkdir()
    # no manifest at all -> success no-op (fresh repos, CI)
    assert fetch_text_packs.main(["--data-root", str(root)]) == 0
    (root / pack_text.MANIFEST_NAME).write_text(
        json.dumps({"release_tag": "text-packs", "packs": {}})
    )
    assert fetch_text_packs.main(["--data-root", str(root)]) == 0
    assert (
        fetch_text_packs.main(
            ["--data-root", str(root), "--session-ordinal", "19991"]
        )
        == 1
    )


def test_fetch_with_token_ignores_non_github_base(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set GIT_TOKEN/GITHUB_TOKEN must not derail mirror/file:// overrides:
    the API lookup only applies to github.com releases/download bases."""
    out_dir = tmp_path / "dist"
    _pack(data_root, out_dir)
    consumer = tmp_path / "consumer" / "data"
    consumer.mkdir(parents=True)
    (consumer / pack_text.MANIFEST_NAME).write_text(
        (data_root / pack_text.MANIFEST_NAME).read_text()
    )
    monkeypatch.setenv("MT_LEG_TEXT_PACK_BASE_URL", out_dir.as_uri())
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_dummy")
    monkeypatch.delenv("GIT_TOKEN", raising=False)
    assert fetch_text_packs.main(["--data-root", str(consumer)]) == 0
    assert (consumer / "text" / "20052" / "HB-1" / "bill_text" / "HB0001.md").exists()


def test_api_asset_url_only_matches_github_release_bases() -> None:
    assert (
        fetch_text_packs._api_asset_url("file:///tmp/dist", "a.tar.xz", "t") is None
    )
    assert (
        fetch_text_packs._api_asset_url(
            "https://example.com/owner/repo/releases/download/tag", "a.tar.xz", "t"
        )
        is None
    )


def test_pack_refuses_tracked_files(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        pack_text, "_tracked_files", lambda repo_root, rel: ["data/text/20052/x.md"]
    )
    rc = None
    try:
        pack_text.main(
            ["--session-ordinal", "20052", "--data-root", str(data_root),
             "--out-dir", str(tmp_path / "dist")]
        )
    except SystemExit as exc:
        rc = str(exc.code)
    assert rc is not None and "refusing to pack" in rc
