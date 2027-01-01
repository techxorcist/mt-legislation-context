"""The prebuilt DB artifact: pack a built DB for publication, fetch and install one.

CLI::

    uv run python -m pipeline.jobs.db_artifact pack  --db-path data/db/mt_legislation.db --out-dir dist/db [--run-url URL]
    uv run python -m pipeline.jobs.db_artifact fetch --db-path data/db/mt_legislation.db --commit <sha> [--base-url URL]
    uv run python -m pipeline.jobs.db_artifact names --commit <sha>

Why. The derived DB is a pure function of the committed data and the code,
so it can be built once, off the serving machine, and shipped. The Fly
server's own rebuild took ~13 minutes on its throttled vCPU and left the
machine too starved to answer queries for minutes afterwards (issue #4,
measurements in #12); in session that would happen after every 30-minute
scrape. ``build-db.yml`` builds the DB on a GitHub runner after each push to
``main`` and publishes it with :func:`pack`; the server installs it with
:func:`fetch_db` in about a minute of I/O.

The contract (one build per commit, on the rolling GitHub Release ``db``):

* ``mt_legislation-<sha12>.db.zst`` -- the DB, zstd-compressed.
* ``mt_legislation-<sha12>.json`` -- its descriptor, uploaded AFTER the DB
  asset, so the descriptor's presence means the DB asset is complete.
* ``latest.json`` -- a copy of the newest descriptor, for people.

Descriptor (``format`` 1)::

    {"format": 1, "git_commit": "<40 hex>", "schema_version": "1",
     "asset": "mt_legislation-<sha12>.db.zst", "sha256": "<of the asset>",
     "bytes": <asset size>, "db_bytes": <DB size>, "built_at": "<meta.built_at>",
     "run_url": "<the Actions run that built it>"}

``git_commit`` and ``schema_version`` are read from the DB's own ``meta``
table (``pipeline.db.build._load_meta``), never from the environment, so a
descriptor cannot disagree with the file it describes. The installer checks
the descriptor's ``schema_version`` BEFORE downloading -- an artifact built
by newer code than the image is reported, not fetched -- and after the
download verifies the asset's sha256 and the installed DB's own ``meta``
against the commit it was asked for.

Disk: the download is decompressed straight into the same
``.building-<pid>.tmp`` file a local build would write (``build_tmp_path``),
then renamed over the DB, so the peak is two copies of the DB, as it is for a
build, and no compressed copy ever touches the volume.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import zstandard

from pipeline.db.build import (
    DEFAULT_DB_PATH,
    SCHEMA_VERSION,
    build_tmp_path,
    clean_stale_build_files,
)
from pipeline.jobs import release_assets

DEFAULT_RELEASE_TAG = "db"
ASSET_PREFIX = "mt_legislation-"
LATEST_NAME = "latest.json"
DESCRIPTOR_FORMAT = 1
BASE_URL_ENV = "MT_LEG_DB_ARTIFACT_BASE_URL"
DEFAULT_LEVEL = 3
_CHUNK = 1 << 20
_HEX = re.compile(r"^[0-9a-f]{12,40}$")

STATUS_INSTALLED = "installed"
STATUS_PENDING = "pending"
STATUS_SCHEMA_MISMATCH = "schema_mismatch"
STATUS_FAILED = "failed"


def short_commit(git_commit: str) -> str:
    commit = git_commit.strip().lower()
    if not _HEX.match(commit):
        raise ValueError(f"not a git commit sha: {git_commit!r}")
    return commit[:12]


def asset_names(git_commit: str) -> tuple[str, str]:
    """``(db asset, descriptor)`` names for a commit."""
    sha12 = short_commit(git_commit)
    return f"{ASSET_PREFIX}{sha12}.db.zst", f"{ASSET_PREFIX}{sha12}.json"


def base_url() -> str:
    return release_assets.release_download_base(
        DEFAULT_RELEASE_TAG, override=os.environ.get(BASE_URL_ENV)
    )


def _read_meta(db_path: Path) -> dict[str, str]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT key, value FROM meta"
            " WHERE key IN ('git_commit', 'schema_version', 'built_at')"
        ).fetchall()
    finally:
        conn.close()
    return {k: v for k, v in rows}


# --- producer -----------------------------------------------------------------


class _HashingWriter:
    """File-like sink that hashes and counts what it writes."""

    def __init__(self, out: Any) -> None:
        self._out = out
        self.digest = hashlib.sha256()
        self.bytes = 0

    def write(self, data: bytes) -> int:
        self.digest.update(data)
        self.bytes += len(data)
        return self._out.write(data)

    def flush(self) -> None:
        self._out.flush()


def pack(
    db_path: Path,
    out_dir: Path,
    *,
    level: int = DEFAULT_LEVEL,
    run_url: str | None = None,
) -> dict[str, Any]:
    """Compress ``db_path`` into ``out_dir`` and write its descriptor.

    Returns the descriptor. Refuses a DB whose ``meta.git_commit`` is
    ``unknown`` (built outside a git checkout): nothing could ever ask for it.
    """
    db_path = Path(db_path)
    out_dir = Path(out_dir)
    meta = _read_meta(db_path)
    commit = meta.get("git_commit") or "unknown"
    if commit == "unknown":
        raise ValueError(f"{db_path}: meta.git_commit is unknown; refusing to pack")
    db_asset, descriptor_name = asset_names(commit)
    out_dir.mkdir(parents=True, exist_ok=True)

    tmp = out_dir / f"{db_asset}.tmp-{os.getpid()}"
    compressor = zstandard.ZstdCompressor(level=level, threads=-1, write_checksum=True)
    try:
        with db_path.open("rb") as src, tmp.open("wb") as raw:
            sink = _HashingWriter(raw)
            with compressor.stream_writer(sink, closefd=False) as writer:
                while True:
                    chunk = src.read(_CHUNK)
                    if not chunk:
                        break
                    writer.write(chunk)
        os.replace(tmp, out_dir / db_asset)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    descriptor = {
        "_comment": (
            "Prebuilt derived DB for one commit; produced by "
            "pipeline/jobs/db_artifact.py in .github/workflows/build-db.yml and "
            "installed by the MCP server. Immutable once published."
        ),
        "format": DESCRIPTOR_FORMAT,
        "git_commit": commit,
        "schema_version": meta.get("schema_version"),
        "asset": db_asset,
        "sha256": sink.digest.hexdigest(),
        "bytes": sink.bytes,
        "db_bytes": db_path.stat().st_size,
        "built_at": meta.get("built_at"),
        "run_url": run_url,
    }
    text = json.dumps(descriptor, indent=2, sort_keys=True) + "\n"
    (out_dir / descriptor_name).write_text(text, encoding="utf-8")
    (out_dir / LATEST_NAME).write_text(text, encoding="utf-8")
    return descriptor


# --- consumer -----------------------------------------------------------------


class _HashingReader:
    """File-like source that hashes and counts what the decompressor reads."""

    def __init__(self, resp: Any) -> None:
        self._resp = resp
        self.digest = hashlib.sha256()
        self.bytes = 0

    def read(self, n: int = -1) -> bytes:
        data = self._resp.read(n)
        if data:
            self.digest.update(data)
            self.bytes += len(data)
        return data


@dataclass
class FetchResult:
    """What :func:`fetch_db` did. ``status`` is one of the ``STATUS_*`` values."""

    status: str
    commit: str
    descriptor: dict[str, Any] | None = None
    error: str | None = None
    bytes: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _validate_descriptor(descriptor: Any, head: str, db_asset: str) -> str | None:
    """Why the descriptor is unusable, or None if it is fine."""
    if not isinstance(descriptor, dict):
        return "descriptor is not a JSON object"
    if descriptor.get("format") != DESCRIPTOR_FORMAT:
        return f"descriptor format {descriptor.get('format')!r} is not {DESCRIPTOR_FORMAT}"
    if descriptor.get("git_commit") != head:
        return f"descriptor is for {str(descriptor.get('git_commit'))[:12]}, not {head[:12]}"
    if descriptor.get("asset") != db_asset:
        return f"descriptor names asset {descriptor.get('asset')!r}, expected {db_asset!r}"
    sha = descriptor.get("sha256")
    if not isinstance(sha, str) or len(sha) != 64:
        return "descriptor has no sha256"
    return None


def fetch_db(
    db_path: Path,
    head: str,
    *,
    base_url: str | None = None,
    token: str | None = None,
    expected_schema: str = SCHEMA_VERSION,
) -> FetchResult:
    """Install the published DB for commit ``head`` at ``db_path``.

    Never raises. Outcomes:

    * ``installed`` -- downloaded, verified (asset sha256, then the DB's own
      ``meta.git_commit`` and ``meta.schema_version``), renamed into place.
    * ``pending`` -- no descriptor for ``head`` is published (CI has not
      finished, or failed). Nothing was downloaded.
    * ``schema_mismatch`` -- the descriptor says the DB was built for another
      schema version than ``expected_schema``. Nothing was downloaded; the
      caller's code is older (or newer) than the artifact and a deploy, not a
      retry, is the remedy.
    * ``failed`` -- anything else: unreachable, corrupt, a descriptor that
      does not describe ``head``, a DB whose meta disagrees. The temp file is
      removed; the DB at ``db_path`` is untouched.
    """
    start = time.monotonic()
    db_path = Path(db_path)
    base = base_url or globals()["base_url"]()
    db_asset, descriptor_name = asset_names(head)

    def failed(error: str) -> FetchResult:
        return FetchResult(
            STATUS_FAILED, head, error=error, seconds=time.monotonic() - start
        )

    try:
        with release_assets.open_asset(base, descriptor_name, token) as resp:
            descriptor = json.load(resp)
    except release_assets.AssetNotFound:
        return FetchResult(STATUS_PENDING, head, seconds=time.monotonic() - start)
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return failed(f"descriptor {descriptor_name}: {exc}")

    problem = _validate_descriptor(descriptor, head, db_asset)
    if problem:
        return failed(problem)
    if str(descriptor.get("schema_version")) != str(expected_schema):
        return FetchResult(
            STATUS_SCHEMA_MISMATCH,
            head,
            descriptor=descriptor,
            error=(
                f"artifact schema_version {descriptor.get('schema_version')!r}, "
                f"this code expects {expected_schema!r}"
            ),
            seconds=time.monotonic() - start,
        )

    db_path.parent.mkdir(parents=True, exist_ok=True)
    clean_stale_build_files(db_path)
    tmp = build_tmp_path(db_path)
    tmp.unlink(missing_ok=True)
    reader: _HashingReader | None = None
    try:
        with release_assets.open_asset(base, db_asset, token) as resp, tmp.open("wb") as out:
            reader = _HashingReader(resp)
            zstandard.ZstdDecompressor().copy_stream(
                reader, out, read_size=_CHUNK, write_size=_CHUNK
            )
    except release_assets.AssetNotFound:
        tmp.unlink(missing_ok=True)
        return failed(f"descriptor published but {db_asset} is missing")
    except (urllib.error.URLError, OSError, TimeoutError, zstandard.ZstdError) as exc:
        tmp.unlink(missing_ok=True)
        return failed(f"{db_asset}: {exc}")

    assert reader is not None
    got = reader.digest.hexdigest()
    if got != descriptor["sha256"]:
        tmp.unlink(missing_ok=True)
        return failed(
            f"{db_asset}: sha256 mismatch (descriptor {descriptor['sha256'][:12]}..., "
            f"got {got[:12]}...)"
        )
    try:
        meta = _read_meta(tmp)
    except sqlite3.Error as exc:
        tmp.unlink(missing_ok=True)
        return failed(f"{db_asset}: not a readable DB after decompression: {exc}")
    if meta.get("git_commit") != head or str(meta.get("schema_version")) != str(expected_schema):
        tmp.unlink(missing_ok=True)
        return failed(
            f"{db_asset}: meta says git_commit={str(meta.get('git_commit'))[:12]} "
            f"schema_version={meta.get('schema_version')!r}; expected {head[:12]} / "
            f"{expected_schema!r}"
        )
    try:
        os.replace(tmp, db_path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        return failed(f"could not move the DB into place: {exc}")
    return FetchResult(
        STATUS_INSTALLED,
        head,
        descriptor=descriptor,
        bytes=reader.bytes,
        seconds=time.monotonic() - start,
    )


# --- CLI ----------------------------------------------------------------------

_FETCH_EXIT = {
    STATUS_INSTALLED: 0,
    STATUS_FAILED: 1,
    STATUS_PENDING: 3,
    STATUS_SCHEMA_MISMATCH: 4,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pack or fetch the prebuilt DB artifact.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_pack = sub.add_parser("pack", help="compress a built DB and write its descriptor")
    p_pack.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    p_pack.add_argument("--out-dir", type=Path, required=True)
    p_pack.add_argument("--level", type=int, default=DEFAULT_LEVEL)
    p_pack.add_argument("--run-url", default=None)

    p_fetch = sub.add_parser("fetch", help="download, verify and install the DB for a commit")
    p_fetch.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    p_fetch.add_argument("--commit", required=True)
    p_fetch.add_argument("--base-url", default=None)

    p_names = sub.add_parser("names", help="print the asset names for a commit")
    p_names.add_argument("--commit", required=True)

    args = parser.parse_args(argv)
    if args.command == "names":
        db_asset, descriptor = asset_names(args.commit)
        print(f"sha12={short_commit(args.commit)}")
        print(f"asset={db_asset}")
        print(f"descriptor={descriptor}")
        return 0
    if args.command == "pack":
        descriptor = pack(
            args.db_path, args.out_dir, level=args.level, run_url=args.run_url
        )
        print(json.dumps(descriptor, indent=2, sort_keys=True))
        return 0
    result = fetch_db(
        args.db_path,
        args.commit,
        base_url=args.base_url,
        token=release_assets.github_token(),
    )
    print(json.dumps(result.as_dict(), indent=2, sort_keys=True), file=sys.stderr)
    return _FETCH_EXIT[result.status]


if __name__ == "__main__":
    raise SystemExit(main())
