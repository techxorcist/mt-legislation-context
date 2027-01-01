"""Tests for pipeline.jobs.release_assets: the shared release-asset client.

A local HTTP server stands in for GitHub: an "API" asset URL that demands a
token and answers 302, and "storage" that rejects the token. No network.
"""

from __future__ import annotations

import hashlib
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pipeline.jobs import release_assets as ra

PAYLOAD = b"compressed bytes"


class _GitHubLike(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        auth = self.headers.get("Authorization")
        port = self.server.server_address[1]
        if self.path == "/asset-api":
            if not auth:
                self.send_error(401)
                return
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{port}/storage")
            self.end_headers()
            return
        if self.path == "/storage":
            if auth:  # S3 rejects a forwarded Authorization header
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(PAYLOAD)))
            self.end_headers()
            self.wfile.write(PAYLOAD)
            return
        self.send_error(404)

    def log_message(self, *args):  # noqa: D102
        pass


@pytest.fixture
def http_base():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GitHubLike)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_release_download_base_override_and_repo_url(monkeypatch):
    assert ra.release_download_base("db", override="file:///x/") == "file:///x"
    monkeypatch.setenv("MT_LEG_REPO_URL", "https://github.com/o/r.git")
    assert ra.release_download_base("db") == "https://github.com/o/r/releases/download/db"
    assert ra.is_github_release_base("https://github.com/o/r/releases/download/db")
    assert not ra.is_github_release_base("file:///x")


def test_api_asset_url_only_for_github_release_bases():
    # Mirrors and file:// fixtures never go through the API.
    assert ra.api_asset_url("file:///x", "a", "tok") is None
    assert ra.api_asset_url("https://example.com/releases/download/db", "a", "tok") is None


def test_open_asset_file_base_reads_and_reports_missing(tmp_path: Path):
    (tmp_path / "a.txt").write_bytes(b"hello")
    with ra.open_asset(tmp_path.as_uri(), "a.txt") as resp:
        assert resp.read() == b"hello"
    with pytest.raises(ra.AssetNotFound):
        ra.open_asset(tmp_path.as_uri(), "missing.txt")


def test_download_follows_redirect_without_forwarding_the_token(http_base, tmp_path):
    dest = tmp_path / "out.bin"
    sha = ra.download(f"{http_base}/asset-api", dest, token="tok")
    assert dest.read_bytes() == PAYLOAD
    assert sha == hashlib.sha256(PAYLOAD).hexdigest()


def test_open_url_without_token_is_a_plain_get(http_base):
    with ra.open_url(f"{http_base}/storage") as resp:
        assert resp.read() == PAYLOAD
    # The API endpoint wants a token; without one it is an error, not a 404.
    with pytest.raises(urllib.error.HTTPError) as info:
        ra.open_url(f"{http_base}/asset-api")
    assert info.value.code == 401


def test_open_asset_http_404_is_not_found(http_base):
    with pytest.raises(ra.AssetNotFound):
        ra.open_asset(http_base, "nope")
    with ra.open_asset(http_base, "storage") as resp:
        assert resp.read() == PAYLOAD
