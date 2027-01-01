"""Pack a closed session's extracted text into a release-asset artifact.

CLI::

    uv run python -m pipeline.jobs.pack_text --session-ordinal 20052 [20051 ...] \
        [--out-dir dist/text-packs] [--force]

Historical text corpora (pre-2023 sessions) are distributed as **text packs** --
one deterministic ``text-<ordinal>.tar.xz`` per session, published as GitHub
Release assets -- instead of being committed to git (the full 2001-2021 corpus
is ~2 GB of markdown; see the "Historical text packs" section of the README).
Git keeps the small, honest records: ``data/raw/<ordinal>/documents-index.json``
and the checksummed pack manifest ``data/text-packs.json``.

For each requested session this job:

1. refuses to pack if any file under ``data/text/<ordinal>/`` is git-tracked
   (a committed corpus, e.g. 20231/20251, must never be double-stored; ``--force``
   overrides for migration scenarios);
2. writes ``<out-dir>/text-<ordinal>.tar.xz`` -- a normalized tar (sorted
   members, zeroed mtimes/owners, fixed modes) so identical input trees produce
   identical archives *on the same machine*. The xz bytes also depend on the
   system liblzma (not pinned by uv.lock), so don't expect cross-machine sha256
   reproduction; the manifest pins the published artifact, which is what
   consumers verify;
3. records ``{asset, sha256, bytes, files}`` under ``packs.<ordinal>`` in
   ``data/text-packs.json``.

Publishing the artifact is a separate, deliberate operator step (printed at the
end): upload to the release tag named in the manifest with ``gh release upload``.
``pipeline.jobs.fetch_text_packs`` is the consumer.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_ROOT = _REPO_ROOT / "data"
DEFAULT_OUT_DIR = _REPO_ROOT / "dist" / "text-packs"

MANIFEST_NAME = "text-packs.json"
DEFAULT_RELEASE_TAG = "text-packs"

_MANIFEST_COMMENT = (
    "Historical text packs: per-session tar.xz snapshots of data/text/<ordinal>/, "
    "published as GitHub Release assets under release_tag. Built by "
    "pipeline/jobs/pack_text.py (deterministic tar; sha256 pins the exact "
    "published artifact); downloaded, verified, and unpacked by "
    "pipeline/jobs/fetch_text_packs.py. Packs are immutable once published."
)


def load_manifest(data_root: Path) -> dict:
    path = data_root / MANIFEST_NAME
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "_comment": _MANIFEST_COMMENT,
        "release_tag": DEFAULT_RELEASE_TAG,
        "packs": {},
    }


def write_manifest(data_root: Path, manifest: dict) -> Path:
    path = data_root / MANIFEST_NAME
    manifest["packs"] = {k: manifest["packs"][k] for k in sorted(manifest["packs"])}
    path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return path


def _tracked_files(repo_root: Path, rel_dir: Path) -> list[str]:
    """Git-tracked files under rel_dir, [] if not a git repo / git missing."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--", str(rel_dir)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return [line for line in out.splitlines() if line.strip()]


def build_pack(text_dir: Path, ordinal: int, out_path: Path) -> dict:
    """Write a deterministic tar.xz of ``text_dir`` rooted at ``<ordinal>/``.

    Returns the manifest entry {asset, sha256, bytes, files}.
    """
    files = sorted(p for p in text_dir.rglob("*") if p.is_file())
    if not files:
        raise SystemExit(f"nothing to pack: {text_dir} has no files")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Directory members are omitted (extraction recreates directories); file
    # metadata is normalized so the archive bytes depend only on file contents.
    with tarfile.open(out_path, "w:xz", preset=9) as tar:
        for path in files:
            info = tarfile.TarInfo(
                name=f"{ordinal}/{path.relative_to(text_dir).as_posix()}"
            )
            data = path.read_bytes()
            info.size = len(data)
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))

    digest = hashlib.sha256(out_path.read_bytes()).hexdigest()
    return {
        "asset": out_path.name,
        "sha256": digest,
        "bytes": out_path.stat().st_size,
        "files": len(files),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pack data/text/<ordinal>/ into a release-asset tar.xz."
    )
    parser.add_argument("--session-ordinal", type=int, nargs="+", required=True)
    parser.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument(
        "--force",
        action="store_true",
        help="pack even if the session's text files are git-tracked",
    )
    args = parser.parse_args(argv)

    data_root: Path = args.data_root
    manifest = load_manifest(data_root)
    packed: list[tuple[int, dict]] = []

    for ordinal in args.session_ordinal:
        text_dir = data_root / "text" / str(ordinal)
        if not text_dir.is_dir():
            raise SystemExit(f"no text directory for session {ordinal}: {text_dir}")

        tracked = _tracked_files(data_root.parent, text_dir.relative_to(data_root.parent))
        if tracked and not args.force:
            raise SystemExit(
                f"refusing to pack session {ordinal}: {len(tracked)} file(s) under "
                f"{text_dir} are git-tracked (a committed corpus is never "
                "double-stored as a pack). Pass --force only for a deliberate "
                "migration."
            )

        out_path = args.out_dir / f"text-{ordinal}.tar.xz"
        entry = build_pack(text_dir, ordinal, out_path)
        manifest["packs"][str(ordinal)] = entry
        packed.append((ordinal, entry))
        print(
            f"packed {ordinal}: {entry['files']} files -> {out_path} "
            f"({entry['bytes']:,} bytes, sha256 {entry['sha256'][:12]}...)"
        )

    manifest_path = write_manifest(data_root, manifest)
    tag = manifest.get("release_tag", DEFAULT_RELEASE_TAG)
    print(f"manifest updated: {manifest_path}")
    print("\nTo publish (operator step -- packs are immutable once published):")
    print(f"  gh release create {tag} --notes 'Historical text packs' # first time only")
    for ordinal, entry in packed:
        print(f"  gh release upload {tag} {args.out_dir / entry['asset']}")
    print("Then commit the manifest (and documents-index/changelog) -- not the text.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
