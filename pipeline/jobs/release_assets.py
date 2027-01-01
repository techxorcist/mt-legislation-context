"""Read assets published on a GitHub Release (or any directory-style URL).

Shared by the two artifact consumers -- ``pipeline.jobs.fetch_text_packs``
(historical text, one tar.xz per session) and ``pipeline.jobs.db_artifact``
(the prebuilt derived DB, one asset per commit). Both resolve a base URL the
same way, both need the API path when the repository is private, and both
must follow GitHub's redirect to S3 without the Authorization header. Stdlib only, so the deploy entrypoint can import it
before anything else is installed.

URL resolution: a per-consumer override (a directory-style URL prefix, which
is how the tests point at ``file://`` fixtures and how a mirror would be
used) wins; otherwise ``<repo-url>/releases/download/<release_tag>`` derived
from ``MT_LEG_REPO_URL`` (the deploy entrypoint's variable) or its default.

A public repository needs no token, and assets come from the browser-style
download URL. That URL 404s for anonymous requests to a private repository,
so when ``GIT_TOKEN``/``GITHUB_TOKEN`` is set (the same secret the entrypoint
clones with) assets are fetched through the GitHub API instead:
resolve the asset under the release tag, then request it as
``application/octet-stream``. GitHub answers that with a 302 to short-lived
S3 storage; the Authorization header must NOT follow the redirect (S3 rejects
it), so the redirect is caught and the storage URL fetched bare.

"Not published" is a distinct outcome from "unreachable": :class:`AssetNotFound`
is raised for a 404, for a name absent from the release's asset list, and for
a missing file under a ``file://`` base. The DB consumer relies on that to
tell "CI has not published this commit yet" (wait) from "the download broke"
(report), so keep the distinction when editing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_REPO_URL = "https://github.com/techxorcist/mt-legislation-context.git"
DOWNLOAD_TIMEOUT = 300  # seconds per request; assets are tens to hundreds of MB

_GITHUB_RELEASE_BASE = re.compile(
    r"https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)$"
)


class AssetNotFound(Exception):
    """The asset is not published under the base URL (not an I/O failure)."""


def github_token() -> str | None:
    return os.environ.get("GIT_TOKEN") or os.environ.get("GITHUB_TOKEN")


def release_download_base(release_tag: str, *, override: str | None = None) -> str:
    """Directory-style base URL under which the release's assets live."""
    if override:
        return override.rstrip("/")
    repo_url = os.environ.get("MT_LEG_REPO_URL", DEFAULT_REPO_URL)
    repo_url = repo_url.removesuffix(".git").rstrip("/")
    return f"{repo_url}/releases/download/{release_tag}"


def is_github_release_base(base_url: str) -> bool:
    return _GITHUB_RELEASE_BASE.match(base_url) is not None


def api_asset_url(base_url: str, asset: str, token: str) -> str | None:
    """Resolve a private-repo asset to its API url, or None if not resolvable.

    Only applies to github.com ``releases/download`` base URLs; mirrors and
    file:// overrides never take this path. A release tag that does not exist
    surfaces as ``urllib.error.HTTPError`` 404 from the API, which callers
    should read as "nothing published" (see :func:`open_asset`).
    """
    m = _GITHUB_RELEASE_BASE.match(base_url)
    if not m:
        return None
    owner, repo, tag = m.groups()
    req = urllib.request.Request(
        f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp:
        release = json.load(resp)
    for a in release.get("assets", []):
        if a.get("name") == asset:
            return a["url"]
    return None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def open_url(url: str, token: str | None = None) -> Any:
    """Open ``url`` for streaming reads; returns the response object.

    With ``token``, the first request is authenticated and asks for the raw
    asset; a 302 is followed manually WITHOUT the Authorization header
    (GitHub redirects asset downloads to S3, which rejects it).
    """
    if not token:
        return urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT)
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/octet-stream",
        },
    )
    opener = urllib.request.build_opener(NoRedirect)
    try:
        return opener.open(req, timeout=DOWNLOAD_TIMEOUT)
    except urllib.error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            raise
        location = exc.headers.get("Location")
        exc.close()
        if not location:
            raise
        return urllib.request.urlopen(location, timeout=DOWNLOAD_TIMEOUT)


def open_asset(base_url: str, asset: str, token: str | None = None) -> Any:
    """Open release asset ``asset`` under ``base_url`` for streaming reads.

    Raises :class:`AssetNotFound` when the asset is not published; every
    other failure (network, auth, server errors) propagates as the
    ``urllib``/``OSError`` it is, so callers can report it as such.
    """
    if token and is_github_release_base(base_url):
        try:
            api_url = api_asset_url(base_url, asset, token)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:  # the release tag itself does not exist yet
                raise AssetNotFound(asset) from exc
            raise
        if api_url is None:
            raise AssetNotFound(asset)
        return open_url(api_url, token)

    url = f"{base_url}/{asset}"
    try:
        return open_url(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise AssetNotFound(asset) from exc
        raise
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, FileNotFoundError):
            raise AssetNotFound(asset) from exc
        raise


def download(url: str, dest: Path, token: str | None = None) -> str:
    """Stream ``url`` to ``dest``; return the sha256 hex digest."""
    resp = open_url(url, token)
    digest = hashlib.sha256()
    with resp, dest.open("wb") as out:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest()
