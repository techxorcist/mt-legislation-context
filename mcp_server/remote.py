"""Remote streamable-HTTP entrypoint for the mt-legislation MCP server.

Wraps the FastMCP instance from ``mcp_server.server`` in a Starlette app with
bearer-token auth (``MCP_AUTH_TOKENS``), a ``GET /healthz`` liveness route
(auth-exempt), a ``POST /refresh`` webhook (fire-and-forget git pull + DB
rebuild), a ``POST /checked`` webhook (a scrape reporting that upstream still
matched a data tree; feeds ``_meta.upstream_checked_at``, see
``mcp_server.freshness``), ``GET /auth-stats`` (rejected-request counts, for the
token names in ``MT_LEG_AUTH_STATS_CLIENTS``), and a background poll loop (``MT_LEG_POLL_INTERVAL`` seconds,
default 3600, 0 disables). Run with ``python -m mcp_server.remote``.

Boot never blocks on obtaining a DB (a local rebuild of the full corpus took
~13 min on the shared-cpu Fly machine; a blocking boot failed `fly deploy`
health checks and served nothing for the duration). Instead the server binds
immediately: an existing DB is served as-is — even one built from an older
commit — while the Refresher, in the background, installs the prebuilt
artifact for HEAD (``pipeline.jobs.db_artifact``; a local rebuild only as a
guarded fallback, see ``mcp_server.refresh``) and swaps it in atomically.
The exception is a **schema change**: a DB whose stamped
``meta.schema_version`` differs from the running code's is not served at all,
because this code's queries were never valid against it. Until a servable DB
exists, ``/healthz`` answers 200 with ``{"status": "building"}`` (alive, not
ready) and MCP requests get 503 + Retry-After. ``/healthz`` also reports the
last refresh outcome and any fallback build, for the uptime probe.

Single process/worker only: the live SQLite connection is a module global (tool
threads clone it per thread — see ``mcp_server.server._conn``) and the refresh
lock is in-process.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys
from pathlib import Path

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from pipeline.db.build import SCHEMA_VERSION

from mcp_server import server
from mcp_server.auth import (
    BearerAuthMiddleware,
    DISCOVERY_PATHS,
    DISCOVERY_PREFIXES,
    FailureLimiter,
    describe_tokens,
    parse_tokens,
    redact_path,
)
from mcp_server.auth_stats import RejectionStats
from mcp_server.freshness import CheckError, CheckStore
from mcp_server.refresh import Refresher

logger = logging.getLogger("mcp_server.remote")

# Module-level holder so route handlers always see the CURRENT refresher,
# even when route registration is skipped on repeated build_app() calls
# (routes are registered on the shared FastMCP instance exactly once).
_refresher: Refresher | None = None
_failure_limiter = FailureLimiter()
_rejection_stats = RejectionStats()
_stats_clients: frozenset[str] = frozenset()
_routes_registered = False


class ReadinessMiddleware:
    """Pure-ASGI middleware answering 503 while no DB connection exists yet.

    Two situations reach this: a first boot on an empty volume, and a schema
    change (a merely stale DB is served, not gated). Sits inside the auth
    middleware, so unauthenticated requests still 401 and ``/t/<token>/``
    paths are already rewritten. ``/healthz`` reports the building state
    itself and ``/refresh`` must stay reachable to trigger the very rebuild
    being waited on.

    The OAuth discovery namespace is exempt for the same reason auth exempts
    it: those paths must answer 404 ("no OAuth here") whatever else is going
    on. A 503 there is just as ambiguous to a probing client as a 401, and
    would break new connector setups for the whole build — see "Why OAuth
    discovery must 404, not 401" in ``mcp_server/README.md``.
    """

    _EXEMPT = frozenset({"/healthz", "/refresh", "/checked", "/auth-stats"}) | DISCOVERY_PATHS

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if (
            scope["type"] != "http"
            or scope["path"] in self._EXEMPT
            or scope["path"].startswith(DISCOVERY_PREFIXES)
            or server._CONN is not None
        ):
            await self.app(scope, receive, send)
            return
        response = JSONResponse(
            {
                "error": "database_building",
                "detail": "first DB build in progress; retry shortly",
            },
            status_code=503,
            headers={"Retry-After": "60"},
        )
        await response(scope, receive, send)


class AccessLogTokenScrubber(logging.Filter):
    """Redact /t/<token> path segments from uvicorn access-log records.

    uvicorn.access record args are ``(client_addr, method, full_path,
    http_version, status_code)``; only the path element needs scrubbing.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            path = args[2]
            if isinstance(path, str):
                # Delegate the "is there a token here?" decision to
                # redact_path itself. A startswith("/t/") pre-check would
                # miss tokens in the middle of a path (OAuth discovery
                # appends the resource path to a well-known prefix).
                scrubbed = redact_path(path)
                if scrubbed != path:
                    record.args = (*args[:2], scrubbed, *args[3:])
        return True


class AccessLogThrottleFilter(logging.Filter):
    """Drop uvicorn access-log records for requests answered 429.

    Only ``BearerAuthMiddleware`` answers 429, and it logs throttling as a
    start, a count and an end; an access line per request would undo that.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        return not (isinstance(args, tuple) and len(args) == 5 and args[4] == 429)


def _register_routes() -> None:
    global _routes_registered
    if _routes_registered:
        return
    _routes_registered = True

    @server.mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        # Always 200 while the process is alive: Fly's HTTP check gates
        # routing and deploys on this, and a booting server with no DB yet
        # is up-but-not-ready, not dead. Readiness lives in "status".
        rebuilding = _refresher is not None and _refresher.rebuilding
        # How the DB gets here and what the last attempt did: read by the
        # uptime probe, which alerts on a fallback build or a schema
        # mismatch that only a deploy can clear (RUNBOOK section 9).
        provenance = {
            "db_source": _refresher.db_source if _refresher else None,
            "last_refresh": _refresher.last_result if _refresher else None,
            "last_local_build": _refresher.last_local_build if _refresher else None,
        }
        conn = server._CONN
        if conn is None:
            return JSONResponse(
                {"status": "building", "rebuilding": rebuilding, **provenance}
            )
        meta = dict(
            conn.execute(
                "SELECT key, value FROM meta"
                " WHERE key IN ('git_commit', 'built_at')"
            ).fetchall()
        )
        return JSONResponse(
            {
                "status": "ok",
                "git_commit": meta.get("git_commit"),
                "built_at": meta.get("built_at"),
                "rebuilding": rebuilding,
                **provenance,
            }
        )

    @server.mcp.custom_route("/auth-stats", methods=["GET"])
    async def auth_stats(request: Request) -> JSONResponse:
        # Lists client addresses, so a valid token is not enough: every user
        # of the server holds one. Nobody is allowed unless named.
        if request.scope.get("mcp_client") not in _stats_clients:
            return JSONResponse(
                {"error": "this token may not read auth stats"}, status_code=403
            )
        return JSONResponse(_rejection_stats.snapshot(_failure_limiter))

    @server.mcp.custom_route("/refresh", methods=["POST"])
    async def refresh(request: Request) -> JSONResponse:
        # Fire-and-forget by design: webhook callers (GitHub Actions) must
        # not wait on the rebuild.
        if _refresher is None:  # pragma: no cover - build_app always sets it
            return JSONResponse({"error": "not ready"}, status_code=503)
        started = _refresher.trigger()
        return JSONResponse(
            {"status": "started" if started else "already_running"},
            status_code=202,
        )

    @server.mcp.custom_route("/checked", methods=["POST"])
    async def checked(request: Request) -> JSONResponse:
        # scrape.yml reports each complete scrape: {"data_tree", "checked_at"}
        # (mcp_server.freshness). Authed like /refresh; the store is tiny.
        if server._CHECKS is None:
            return JSONResponse({"error": "no check store"}, status_code=503)
        try:
            body = await request.json()
            stored = server._CHECKS.record(body.get("data_tree"), body.get("checked_at"))
        except (CheckError, ValueError, AttributeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        served_tree = None
        if server._CONN is not None:
            row = server._CONN.execute(
                "SELECT value FROM meta WHERE key = 'data_tree'"
            ).fetchone()
            served_tree = row[0] if row else None
        logger.info("upstream check recorded: tree %s at %s", body["data_tree"][:12], stored)
        return JSONResponse(
            {
                "status": "recorded",
                "checked_at": stored,
                "serving_this_tree": served_tree == body["data_tree"],
            }
        )


def build_app(
    *,
    tokens: dict[str, str],
    refresher: Refresher,
    poll_interval: float = 3600.0,
    initial_refresh: bool = False,
    stats_clients: frozenset[str] = frozenset(),
) -> Starlette:
    global _refresher, _failure_limiter, _rejection_stats, _stats_clients
    _refresher = refresher
    _failure_limiter = FailureLimiter()
    _rejection_stats = RejectionStats()
    _stats_clients = stats_clients

    mcp = server.mcp
    mcp.settings.stateless_http = True
    mcp.settings.json_response = True
    # The FastMCP instance was constructed with host 127.0.0.1, which
    # auto-enabled DNS-rebinding protection (localhost-only Host headers).
    # Behind Fly's proxy the Host is the app hostname, so disable it; auth
    # is our bearer-token middleware, not the Host header.
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )

    _register_routes()

    # The session manager is created lazily on the first streamable_http_app()
    # call and its run() is once-per-instance; reset it so repeated
    # build_app() calls (tests) each get a fresh, runnable app that also
    # picks up the settings above.
    mcp._session_manager = None
    app = mcp.streamable_http_app()

    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(app_):
        async with inner(app_):
            if initial_refresh:
                # pull=False: the deploy entrypoint pulled seconds ago, and
                # a missing DB must still build when the origin is offline.
                refresher.trigger(pull=False)
            task: asyncio.Task | None = None
            if poll_interval > 0:
                task = asyncio.create_task(refresher.poll_loop(poll_interval))
            try:
                yield
            finally:
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    app.router.lifespan_context = lifespan
    # add_middleware wraps outermost-last: auth runs before the readiness
    # gate, so building-phase probes still 401 without a token and /t/<token>
    # paths reach the gate already rewritten.
    app.add_middleware(ReadinessMiddleware)
    app.add_middleware(
        BearerAuthMiddleware,
        tokens=tokens,
        exempt_paths=frozenset({"/healthz"}),
        failure_limiter=_failure_limiter,
        stats=_rejection_stats,
    )
    return app


def parse_stats_clients(raw: str) -> frozenset[str]:
    """Token names from a comma-separated list; blank entries are ignored."""
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def prepare_connection(db_path: Path) -> bool:
    """Open an existing DB read-only without blocking; return needs-rebuild.

    A DB built from an older commit is still served: only `data/` changed, so
    the rows are identical or nearly so and the background refresh swaps it
    out when the artifact for HEAD is installed. That trade holds only while
    the *shape* is unchanged — a DB whose stamped `meta.schema_version`
    differs from this code's `SCHEMA_VERSION` is refused, because serving it
    would answer queries written against a schema it does not have (a
    `sqlite3.OperationalError` per call, not a degraded result). Refusing
    costs the download of the new-schema artifact (already built by CI when
    the schema change merged); serving it would be hard errors for as long as
    it lasted. See "Deploying a schema change" in `docs/RUNBOOK-2027.md` §9.

    Missing, unreadable, and schema-mismatched DBs all leave the connection
    unset — ReadinessMiddleware answers 503 and /healthz reports "building"
    until the rebuild lands.
    """
    current = server._current_git_commit()
    built = server._db_git_commit(db_path)
    if built is None:
        logger.info(
            "no usable DB at %s; serving 'building' status until the first "
            "background rebuild completes",
            db_path,
        )
        return True
    db_schema = server._db_schema_version(db_path)
    if db_schema != SCHEMA_VERSION:
        logger.warning(
            "DB at %s has schema_version=%r but this build expects %r; "
            "refusing to serve it. MCP requests get 503 until the prebuilt "
            "artifact for HEAD is installed (seconds to a couple of minutes; "
            "a local rebuild only if none is published). This is a "
            "schema-change deploy, or a misconfigured MT_LEG_DB_PATH.",
            db_path,
            db_schema,
            SCHEMA_VERSION,
        )
        return True
    server.set_connection(server._open_ro(db_path))
    if built == current:
        logger.info("DB is fresh (git_commit=%s)", current[:12])
        return False
    logger.info(
        "serving existing DB (built from %s) while rebuilding for %s in "
        "the background",
        built[:12],
        current[:12],
    )
    return True


def main(argv: list[str] | None = None) -> int:
    # force=True: importing mcp_server.server constructs the FastMCP
    # instance, which installs its own root handler at import time; without
    # force this basicConfig is a silent no-op and server logs ship with no
    # timestamps or logger names.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=True,
    )
    # Path-embedded tokens (/t/<token>/...) must never reach the access log.
    logging.getLogger("uvicorn.access").addFilter(AccessLogTokenScrubber())
    logging.getLogger("uvicorn.access").addFilter(AccessLogThrottleFilter())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("PORT", "8080"))
    )
    args = parser.parse_args(argv)

    raw = os.environ.get("MCP_AUTH_TOKENS", "")
    if not raw:
        logger.error(
            "MCP_AUTH_TOKENS is not set; refusing to start an "
            "unauthenticated server"
        )
        return 2
    tokens = parse_tokens(raw)  # ValueError propagates: fatal misconfig
    # Fingerprints (sha256 prefixes), never values: lets `fly logs` show
    # whether the deployed secret matches what a client presented.
    logger.info("Auth tokens loaded: %s", describe_tokens(tokens))

    stats_clients = parse_stats_clients(
        os.environ.get("MT_LEG_AUTH_STATS_CLIENTS", "")
    )
    unknown = stats_clients - set(tokens.values())
    if unknown:
        logger.warning(
            "MT_LEG_AUTH_STATS_CLIENTS names no configured token: %s",
            ", ".join(sorted(unknown)),
        )

    db_path = server._db_path()
    needs_rebuild = prepare_connection(db_path)
    # Beside the DB on the volume, so scrape reports survive restarts.
    server.set_check_store(
        CheckStore(
            Path(os.environ.get("MT_LEG_CHECKS_PATH") or db_path.parent / "upstream_checks.json")
        )
    )

    poll_interval = float(os.environ.get("MT_LEG_POLL_INTERVAL", "3600"))
    # ValueError propagates for a bad MT_LEG_DB_SOURCE: fatal misconfig.
    refresher = Refresher(server.repo_root(), db_path)
    app = build_app(
        tokens=tokens,
        refresher=refresher,
        poll_interval=poll_interval,
        initial_refresh=needs_rebuild,
        stats_clients=stats_clients,
    )
    logger.info(
        "Serving mt-legislation MCP over streamable HTTP on %s:%d (db=%s, "
        "db_source=%s, artifacts=%s, poll_interval=%.0fs, clients=%d)",
        args.host,
        args.port,
        db_path,
        refresher.db_source,
        refresher.artifact_base_url,
        poll_interval,
        len(tokens),
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
