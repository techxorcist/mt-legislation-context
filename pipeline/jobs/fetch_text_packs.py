"""Download, verify, and unpack historical text packs listed in the manifest.

CLI::

    uv run python -m pipeline.jobs.fetch_text_packs [--session-ordinal 20052 ...] \
        [--data-root data]

The counterpart to ``pipeline.jobs.pack_text``: reads ``data/text-packs.json``
and, for every listed session, downloads ``text-<ordinal>.tar.xz`` from the
GitHub Release named by the manifest's ``release_tag``, verifies its sha256
against the committed manifest, and unpacks it into ``data/text/<ordinal>/``.

**The install check is sha-based, not presence-based.** Every successful
install drops a marker beside the extracted tree --
``data/text/.pack-<ordinal>.json``, holding the sha256 of the archive it came
from -- and each run compares that marker against the manifest:

* marker matches the manifest -> up to date, skipped, no download;
* marker differs -> the pack was re-cut and re-uploaded, so it is downloaded
  again and the tree is replaced (see ``fetch_pack`` for the swap order);
* no marker but a non-empty tree -> **adopted**: the marker is written from the
  manifest without re-downloading. This is the first run after a checkout that
  predates markers, and re-downloading the whole ~0.9 GB historical corpus to
  learn what is almost certainly already true is not worth it. The cost is
  narrow and one-time: a pack re-cut *before* this code shipped, on a machine
  that never did the old ``rm -rf`` dance, is adopted as current. The remedy is
  unchanged -- delete ``data/text/<ordinal>/`` and re-run.

Markers live beside the tree rather than inside it so that ``pack_text`` (which
archives everything under ``data/text/<ordinal>/``) can never sweep one into a
pack and perturb the very sha256 it records. They are local state, never
committed (``.gitignore``).

Runs with stdlib only (urllib/lzma/tarfile) so the deploy entrypoint can call
it before serving. Failures are per-pack: one bad/missing asset never blocks
the others, and the exit code (nonzero on any failure) lets callers decide --
the Fly entrypoint warns and serves without the missing text.

URL resolution and the private-repo download path live in
``pipeline.jobs.release_assets`` (shared with the prebuilt-DB artifact):
``MT_LEG_TEXT_PACK_BASE_URL`` (a directory-style URL prefix, useful for
mirrors and file:// tests) wins; otherwise
``<repo-url>/releases/download/<release_tag>/`` derived from ``MT_LEG_REPO_URL``
(the deploy entrypoint's variable) or its default. Against a private
repository, set ``GIT_TOKEN``/``GITHUB_TOKEN`` and assets are fetched through
the GitHub API; with neither set, downloads are anonymous.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tarfile
import tempfile
import urllib.error
from pathlib import Path

from pipeline.jobs.pack_text import DEFAULT_RELEASE_TAG, MANIFEST_NAME
from pipeline.jobs.release_assets import (
    DEFAULT_REPO_URL as _DEFAULT_REPO_URL,
)
from pipeline.jobs.release_assets import (
    DOWNLOAD_TIMEOUT as _DOWNLOAD_TIMEOUT,
)
from pipeline.jobs.release_assets import (
    NoRedirect as _NoRedirect,
)
from pipeline.jobs.release_assets import (
    api_asset_url as _api_asset_url,
)
from pipeline.jobs.release_assets import (
    download as _download,
)
from pipeline.jobs.release_assets import (
    github_token as _github_token,
)
from pipeline.jobs.release_assets import (
    release_download_base,
)

__all__ = [
    "_DEFAULT_REPO_URL",
    "_DOWNLOAD_TIMEOUT",
    "_NoRedirect",
    "_api_asset_url",
    "_download",
    "_github_token",
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_ROOT = _REPO_ROOT / "data"

#: Sidecar marker recording which pack sha256 is installed at
#: ``<text_root>/<ordinal>/``. One file per pack (not one shared state file) so
#: that installs stay independent: no read-modify-write race between concurrent
#: fetchers, and one pack's failure can never corrupt another's record.
MARKER_TEMPLATE = ".pack-{ordinal}.json"


def marker_path(text_root: Path, ordinal: str) -> Path:
    return text_root / MARKER_TEMPLATE.format(ordinal=ordinal)


def read_marker(text_root: Path, ordinal: str) -> str | None:
    """The sha256 recorded for an installed pack, or None if unknown.

    Unreadable/corrupt/legacy markers read as None, i.e. "unknown", which routes
    into the adopt path rather than a spurious reinstall.
    """
    try:
        data = json.loads(marker_path(text_root, ordinal).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    sha = data.get("sha256") if isinstance(data, dict) else None
    return sha if isinstance(sha, str) and sha else None


def write_marker(text_root: Path, ordinal: str, entry: dict) -> None:
    """Record ``entry``'s sha256 as installed, atomically (write + rename)."""
    path = marker_path(text_root, ordinal)
    payload = {
        "_comment": (
            "Local state written by pipeline/jobs/fetch_text_packs.py: which "
            f"text-pack sha256 is unpacked in ./{ordinal}/. Never committed. "
            "Delete this file and that directory to force a re-download."
        ),
        "asset": entry.get("asset"),
        "sha256": entry["sha256"],
    }
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _base_url(release_tag: str) -> str:
    return release_download_base(
        release_tag, override=os.environ.get("MT_LEG_TEXT_PACK_BASE_URL")
    )


def fetch_pack(
    ordinal: str, entry: dict, base_url: str, text_root: Path
) -> tuple[bool, str]:
    """Fetch one pack into ``text_root/<ordinal>``. Returns (ok, message).

    The decision is logged in both directions -- an up-to-date skip names the
    sha it matched -- so a silent no-op is never mistaken for a real check.
    """
    dest = text_root / ordinal
    want = entry["sha256"]
    installed = dest.is_dir() and any(dest.iterdir())
    if installed:
        recorded = read_marker(text_root, ordinal)
        if recorded == want:
            return True, f"{ordinal}: up to date (sha {want[:12]}...), skipped"
        if recorded is None:
            # First run against a tree installed before markers existed (or one
            # whose marker write was interrupted). Adopt it rather than pulling
            # the whole corpus down again; see the module docstring.
            text_root.mkdir(parents=True, exist_ok=True)
            try:
                write_marker(text_root, ordinal, entry)
            except OSError as exc:
                return False, f"{ordinal}: could not record install marker: {exc}"
            return True, (
                f"{ordinal}: present without marker, adopted as sha "
                f"{want[:12]}... without re-downloading (delete "
                f"data/text/{ordinal}/ to force a refetch), skipped"
            )
        print(
            f"{ordinal}: pack changed, reinstalling "
            f"(installed {recorded[:12]}..., manifest {want[:12]}...)"
        )

    url = f"{base_url}/{entry['asset']}"
    token = _github_token()
    api_url = None
    if token:
        try:
            api_url = _api_asset_url(base_url, entry["asset"], token)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            return False, f"{ordinal}: release-asset lookup failed: {exc}"
    text_root.mkdir(parents=True, exist_ok=True)
    # Staging lives beside the destination so the final rename is atomic
    # (same filesystem); a crash leaves only a .tmp- dir, never partial text.
    with tempfile.TemporaryDirectory(prefix=f".tmp-pack-{ordinal}-", dir=text_root) as tmp:
        tmp_dir = Path(tmp)
        archive = tmp_dir / entry["asset"]
        try:
            got = _download(
                api_url or url, archive, token=token if api_url else None
            )
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            return False, f"{ordinal}: download failed ({api_url or url}): {exc}"
        if got != entry["sha256"]:
            return False, (
                f"{ordinal}: sha256 mismatch for {entry['asset']} "
                f"(expected {entry['sha256'][:12]}..., got {got[:12]}...)"
            )

        prefix = f"{ordinal}/"
        try:
            with tarfile.open(archive, "r:xz") as tar:
                bad = [m.name for m in tar.getmembers() if not m.name.startswith(prefix)]
                if bad:
                    return False, (
                        f"{ordinal}: archive contains members outside {prefix}: "
                        f"{bad[:3]}"
                    )
                # filter="data" rejects traversal, links, and device members.
                tar.extractall(tmp_dir, filter="data")
        except (tarfile.TarError, OSError) as exc:
            return False, f"{ordinal}: extraction failed: {exc}"

        unpacked = tmp_dir / ordinal
        if not unpacked.is_dir():
            return False, f"{ordinal}: archive did not produce {prefix}"
        if installed:
            # Reinstall. Order is chosen so no crash can leave a stale tree
            # looking current: the OLD marker stays in place until the NEW tree
            # has landed. Crash after the move-aside -> no tree, refetched next
            # run; crash after the swap -> new tree, old marker, mismatch
            # detected and refetched. Only the marker write, last, makes the
            # install authoritative. (POSIX has no atomic directory swap, so
            # there is a sub-millisecond window with no tree at all.)
            stale = tmp_dir / f"stale-{ordinal}"
            try:
                os.replace(dest, stale)
            except OSError as exc:
                return False, f"{ordinal}: could not move existing text aside: {exc}"
            try:
                os.replace(unpacked, dest)
            except OSError as exc:
                # NOT the fresh-install race: dest was ours a moment ago, so
                # nothing "appeared". The previous tree is sitting inside the
                # staging dir that is about to be deleted, so put it back --
                # otherwise this would report success while leaving the session
                # with no text at all, silent until the next restart.
                try:
                    os.replace(stale, dest)
                except OSError as restore_exc:
                    return False, (
                        f"{ordinal}: reinstall swap failed ({exc}) AND the "
                        f"previous text could not be put back ({restore_exc}); "
                        f"data/text/{ordinal}/ may now be missing. The next run "
                        "refetches it, but check the volume (disk full?) first"
                    )
                return False, (
                    f"{ordinal}: reinstall swap failed ({exc}); restored the "
                    f"previously installed text (sha {recorded[:12]}...)"
                )
        else:
            if dest.exists():  # racing writer; treat their copy as authoritative
                return True, f"{ordinal}: appeared during fetch, kept existing"
            try:
                os.replace(unpacked, dest)
            except OSError:  # dest created between the check and the rename
                return True, f"{ordinal}: appeared during fetch, kept existing"

    try:
        write_marker(text_root, ordinal, entry)
    except OSError as exc:
        # The text is correct and in place; only the record failed. Reporting
        # this as a failure is right -- the next run would re-download.
        return False, f"{ordinal}: unpacked, but could not record marker: {exc}"

    n = sum(1 for p in dest.rglob("*") if p.is_file())
    verb = "reinstalled" if installed else "unpacked"
    return True, (
        f"{ordinal}: {verb} {n} files (sha {want[:12]}..., "
        f"{entry['bytes']:,} archive bytes)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download + verify + unpack historical text packs."
    )
    parser.add_argument(
        "--session-ordinal",
        type=int,
        nargs="+",
        default=None,
        help="subset of sessions (default: every pack in the manifest)",
    )
    parser.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    args = parser.parse_args(argv)

    manifest_path = args.data_root / MANIFEST_NAME
    if not manifest_path.exists():
        print(f"no {MANIFEST_NAME}; nothing to fetch")
        return 0
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    packs: dict[str, dict] = manifest.get("packs", {})
    if args.session_ordinal is not None:
        wanted = {str(o) for o in args.session_ordinal}
        missing = wanted - packs.keys()
        if missing:
            print(f"not in manifest: {', '.join(sorted(missing))}", file=sys.stderr)
            return 1
        packs = {k: v for k, v in packs.items() if k in wanted}
    if not packs:
        print("manifest lists no packs; nothing to fetch")
        return 0

    base_url = _base_url(manifest.get("release_tag", DEFAULT_RELEASE_TAG))
    text_root = args.data_root / "text"
    failures = 0
    for ordinal in sorted(packs):
        ok, message = fetch_pack(ordinal, packs[ordinal], base_url, text_root)
        print(message, file=sys.stderr if not ok else sys.stdout)
        failures += 0 if ok else 1

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
