"""Bearer-token auth for the remote MCP server.

Tokens are configured via the ``MCP_AUTH_TOKENS`` env var as comma-separated
``token:name`` entries (e.g. ``tok1:jason,tok2:github-actions``). Tokens must
not contain ``:`` or ``,``; generate them with ``openssl rand -hex 32``.

Two ways to present a token:

- ``Authorization: Bearer <token>`` header (preferred), or
- path-embedded: ``/t/<token>/<rest>`` — for clients that can't send custom
  headers (claude.ai custom connectors without the Request-headers rollout).
  On success the scope path is rewritten to ``/<rest>`` before forwarding.
  Path tokens must never reach any log line — see ``redact_path`` and the
  uvicorn access-log scrubber in ``mcp_server.remote``.

``/healthz`` and the OAuth discovery namespace (``/.well-known/...``) are
exempt: this server has no OAuth, and discovery must be able to say so with a
404 rather than a 401 (see ``DISCOVERY_PREFIXES``).

Rejected requests are rate-limited per client address, or per /64 for IPv6
(``FailureLimiter``): a
connector left holding a retired token retries for as long as it exists, and
each retry would otherwise cost a log line. Past the allowance the
answer is 429 with ``Retry-After`` instead of 401. Requests that authenticate
are never limited.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from mcp_server.auth_stats import RejectionStats

logger = logging.getLogger("mcp_server.auth")


def token_fingerprint(token: str) -> str:
    """Short log-safe identifier for a token: sha256 hex prefix, never the value.

    Lets logs answer "which token was presented / configured?" without
    exposing anything usable for authentication.
    """
    return hashlib.sha256(token.encode()).hexdigest()[:8]


# Matches a ``/t/<token>`` segment ANYWHERE in the path, not just at the
# start. Auth only ever honours a LEADING path token (see
# ``split_path_token``), but redaction must be broader than auth: OAuth
# discovery probes the resource path appended to a well-known prefix, e.g.
# ``GET /.well-known/oauth-protected-resource/t/<token>/mcp``. An anchored
# pattern leaves that token in the clear in the access log. Over-redaction is
# the safe failure mode here; under-redaction leaks a credential.
_PATH_TOKEN_RE = re.compile(r"(^|/)t/[^/?]+")

# RFC 9728 requires OAuth discovery documents to be reachable WITHOUT
# credentials. This server has no OAuth — but answering 401 there is not the
# same as answering 404: a client probing for OAuth support reads 401 as
# "protected resource metadata exists but I'm not allowed to see it", i.e.
# "OAuth is required and discovery is broken", instead of "no OAuth here, use
# the credentials I was configured with". Let these fall through to the app,
# which has no such routes and returns a clean 404.
DISCOVERY_PREFIXES: tuple[str, ...] = ("/.well-known/",)

# Same reasoning for OAuth dynamic client registration (RFC 7591), which
# clients probe after discovery. No route serves it, so an exempt request
# 404s — "this server does not do DCR" — instead of 401-ing into a retry loop.
DISCOVERY_PATHS: frozenset[str] = frozenset({"/register"})


def redact_path(path: str) -> str:
    """Replace every path-embedded token with ``<redacted>`` for logging."""
    return _PATH_TOKEN_RE.sub(r"\1t/<redacted>", path)


def split_path_token(path: str) -> tuple[str | None, str]:
    """Extract a ``/t/<token>/<rest>`` path into ``(token, "/<rest>")``.

    Returns ``(None, path)`` when the path carries no token. A bare
    ``/t/<token>`` maps to rest ``"/"``.
    """
    if not path.startswith("/t/"):
        return None, path
    token, _, rest = path[3:].partition("/")
    if not token:
        return None, path
    return token, "/" + rest


def describe_tokens(tokens: dict[str, str]) -> str:
    """Log-safe summary of configured tokens: ``name(sha256:fp), ...``."""
    return ", ".join(
        f"{name}(sha256:{token_fingerprint(token)})"
        for token, name in tokens.items()
    )


def parse_tokens(raw: str) -> dict[str, str]:
    """Parse ``MCP_AUTH_TOKENS`` into ``{token: client_name}``.

    Input format: comma-separated entries, each ``token:name``. Tokens must
    not contain ``:`` or ``,``; generate with ``openssl rand -hex 32``.

    Raises ``ValueError`` on malformed entries; error messages reference the
    entry index, never the token value.
    """
    tokens: dict[str, str] = {}
    for index, entry in enumerate(raw.split(","), start=1):
        token, sep, name = entry.strip().partition(":")
        token = token.strip()
        name = name.strip()
        if not sep:
            raise ValueError(
                f"MCP_AUTH_TOKENS entry {index}: missing ':' separator"
            )
        if not token:
            raise ValueError(f"MCP_AUTH_TOKENS entry {index}: empty token")
        if not name:
            raise ValueError(
                f"MCP_AUTH_TOKENS entry {index}: empty client name"
            )
        if token in tokens:
            raise ValueError(f"MCP_AUTH_TOKENS entry {index}: duplicate token")
        if len(token) < 16:
            logger.warning(
                "MCP_AUTH_TOKENS entry %d (client '%s'): token shorter than "
                "16 chars; generate with `openssl rand -hex 32`",
                index,
                name,
            )
        tokens[token] = name
    return tokens


@dataclass
class _Episode:
    """One client's stretch of throttling, from its first 429 until quiet."""

    rejected: int
    started_at: float
    last_429: float
    reported_at: float


class FailureLimiter:
    """Token bucket per client for REJECTED requests only.

    Each client starts with ``burst`` failures and earns one back every
    ``60 / per_minute`` seconds. ``check`` spends one and returns ``None``, or
    returns the seconds to wait when the bucket is empty.

    The first empty bucket opens a throttling *episode*, which lasts until the
    client has gone ``quiet_after`` seconds without a 429. A nonstop retrier
    earns a 401 every few seconds; that does not end its episode. ``reports``
    returns the log lines due for episodes that ended or have run another
    ``report_every`` seconds.

    In-process state is enough: the server is single-process by design (see
    ``mcp_server.remote``). The table is bounded by ``max_clients``, evicting
    the least recently seen client, so addresses that never come back (or a
    caller inventing them) cannot grow it without limit. An evicted client
    starts over with a full bucket, which only ever errs towards a 401.
    """

    SWEEP_INTERVAL = 1.0  # seconds; bounds the cost of reports() in a flood

    def __init__(
        self,
        burst: int = 10,
        per_minute: float = 10.0,
        max_clients: int = 4096,
        clock: Callable[[], float] = time.monotonic,
        quiet_after: float = 60.0,
        report_every: float = 3600.0,
    ) -> None:
        if burst < 1 or per_minute <= 0 or max_clients < 1:
            raise ValueError("burst, per_minute and max_clients must be positive")
        if quiet_after <= 0 or report_every <= 0:
            raise ValueError("quiet_after and report_every must be positive")
        self.burst = burst
        self.rate = per_minute / 60.0  # tokens per second
        self.max_clients = max_clients
        self.quiet_after = quiet_after
        self.report_every = report_every
        self._clock = clock
        # client -> [tokens, time of last update]
        self._clients: OrderedDict[str, list[float]] = OrderedDict()
        # Always a subset of _clients, so max_clients bounds it too.
        self._episodes: dict[str, _Episode] = {}
        self._next_sweep = 0.0

    def check(self, client: str) -> float | None:
        """Spend one failure for ``client``; seconds to wait if none is left."""
        now = self._clock()
        state = self._clients.get(client)
        if state is None:
            state = [float(self.burst), now]
            self._clients[client] = state
            while len(self._clients) > self.max_clients:
                evicted, _ = self._clients.popitem(last=False)
                self._episodes.pop(evicted, None)
        else:
            self._clients.move_to_end(client)
            state[0] = min(self.burst, state[0] + (now - state[1]) * self.rate)
            state[1] = now
        allowed = state[0] >= 1.0
        episode = self._episodes.get(client)
        if episode is None and not allowed:
            episode = self._episodes[client] = _Episode(0, now, now, now)
        if episode is not None:
            episode.rejected += 1
            if not allowed:
                episode.last_429 = now
        if allowed:
            state[0] -= 1.0
            return None
        return (1.0 - state[0]) / self.rate

    def throttled(self, client: str) -> int:
        """Rejections in ``client``'s current episode; 0 when it has none."""
        episode = self._episodes.get(client)
        return episode.rejected if episode else 0

    def episodes(self) -> list[tuple[str, float, int]]:
        """Current episodes as (client, seconds so far, rejected), longest first."""
        now = self._clock()
        return sorted(
            (
                (client, now - e.started_at, e.rejected)
                for client, e in self._episodes.items()
                if now - e.last_429 < self.quiet_after
            ),
            key=lambda row: row[1],
            reverse=True,
        )

    def reports(self) -> list[str]:
        """Log lines due now. Cheap enough to call on every request."""
        now = self._clock()
        if not self._episodes or now < self._next_sweep:
            return []
        self._next_sweep = now + self.SWEEP_INTERVAL
        due = []
        for client, episode in list(self._episodes.items()):
            if now - episode.last_429 >= self.quiet_after:
                del self._episodes[client]
                due.append(
                    f"429 ended for {client}: {episode.rejected} request(s) "
                    "rejected while throttled"
                )
            elif now - episode.reported_at >= self.report_every:
                episode.reported_at = now
                due.append(
                    f"429 ongoing for {client}: {episode.rejected} request(s) "
                    "rejected so far"
                )
        return due


def client_address(scope, headers: Headers) -> str:
    """The address a rejected request came from.

    Behind Fly's proxy the socket peer is the proxy, so every client would
    share one bucket; ``Fly-Client-IP`` carries the real one. The header is
    only used for counting and logs, never as a credential: a caller who
    forges it gains nothing but a fresh allowance of 401s.
    """
    forwarded = headers.get("fly-client-ip", "").strip()
    if forwarded:
        return forwarded[:64]
    peer = scope.get("client")
    return peer[0] if peer else "?"


def rate_limit_key(address: str) -> str:
    """The bucket ``address`` is counted in: itself, or its /64 for IPv6.

    A single IPv6 host commonly holds a whole /64 and may rotate through it
    (privacy addresses do so unasked), so per-address buckets would never
    fill. Anything that is not an IP address is its own key.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 4:
        return str(ip)
    if ip.ipv4_mapped:
        return str(ip.ipv4_mapped)
    return str(ipaddress.ip_network((int(ip), 64), strict=False))


class BearerAuthMiddleware:
    """Pure-ASGI middleware enforcing ``Authorization: Bearer <token>``.

    Non-http scopes, ``exempt_paths``, and anything under ``exempt_prefixes``
    (OAuth discovery — see ``DISCOVERY_PREFIXES``) pass through untouched.
    Token comparison is constant-time over ALL configured tokens (no early
    exit). Token values are never logged.

    A client that keeps failing is answered 429 + ``Retry-After`` once its
    ``failure_limiter`` allowance is spent. The token comparison still runs
    first: that is how a valid token gets through from a throttled address.
    Rejections are not logged one by one while a client is throttled: there is
    a line when throttling starts, one an hour while it lasts, and one with
    the count once the client has been quiet. Ends are noticed on the next
    request of any kind, so Fly's ``/healthz`` checks keep them timely.
    Exempt paths are never limited. A legitimate
    connector probes OAuth discovery before it presents its token, possibly
    from an address it shares with a misconfigured one.
    """

    def __init__(
        self,
        app,
        tokens: dict[str, str],
        exempt_paths: frozenset[str] = frozenset({"/healthz"}),
        exempt_prefixes: tuple[str, ...] = DISCOVERY_PREFIXES,
        failure_limiter: FailureLimiter | None = None,
        stats: RejectionStats | None = None,
    ) -> None:
        self.app = app
        self.tokens = tokens
        # The OAuth endpoints this server does not implement are always
        # exempt: they must be able to answer "not supported" (404) rather
        # than "unauthorized" (401), whatever the caller configures.
        self.exempt_paths = frozenset(exempt_paths) | DISCOVERY_PATHS
        self.exempt_prefixes = exempt_prefixes
        self.failure_limiter = failure_limiter or FailureLimiter()
        self.stats = stats or RejectionStats()
        self._seen_clients: set[str] = set()

    def _match(self, candidate: str) -> str | None:
        """Constant-time lookup over ALL configured tokens (no early exit)."""
        client: str | None = None
        encoded = candidate.encode()
        for token, name in self.tokens.items():
            if hmac.compare_digest(encoded, token.encode()):
                client = name
        return client

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for line in self.failure_limiter.reports():
            logger.warning("%s", line)
        if scope["path"] in self.exempt_paths or scope["path"].startswith(
            self.exempt_prefixes
        ):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        authorization = headers.get("authorization", "")
        scheme, _, candidate = authorization.partition(" ")
        candidate = candidate.strip()
        path_token, rest = split_path_token(scope["path"])

        client: str | None = None
        if scheme.lower() == "bearer" and candidate:
            client = self._match(candidate)
        if client is None and path_token is not None:
            client = self._match(path_token)

        if client is None:
            # `kind` is a fixed label safe to aggregate on; `reason` is the
            # log wording and may quote the caller.
            fingerprint: str | None = None
            if scheme.lower() == "bearer" and candidate:
                kind = "unknown token"
                fingerprint = token_fingerprint(candidate)
                reason = f"{kind} (fingerprint {fingerprint})"
            elif authorization and scheme.lower() != "bearer":
                # Scheme is attacker-controlled: repr + truncate, and never
                # log the credential part.
                kind = "unsupported auth scheme"
                reason = f"{kind} {scheme[:20]!r}"
            elif authorization:
                kind = reason = "empty bearer token"
            elif path_token is not None:
                kind = "unknown path token"
                fingerprint = token_fingerprint(path_token)
                reason = f"{kind} (fingerprint {fingerprint})"
            else:
                kind = reason = "no Authorization header"
            address = client_address(scope, headers)
            key = rate_limit_key(address)
            wait = self.failure_limiter.check(key)
            throttled = self.failure_limiter.throttled(key)
            self.stats.record(key, 401 if wait is None else 429, kind, fingerprint)
            if wait is not None:
                if throttled == 1:
                    logger.warning(
                        "429 started for %s: %s %s: too many rejected requests "
                        "(%s); further ones are counted, not logged",
                        key,
                        scope.get("method", "?"),
                        redact_path(scope["path"]),
                        reason,
                    )
                response = JSONResponse(
                    {"error": "too many rejected requests"},
                    status_code=429,
                    headers={"Retry-After": str(max(1, math.ceil(wait)))},
                )
                await response(scope, receive, send)
                return
            if not throttled:
                logger.warning(
                    "401 %s %s from %s: %s",
                    scope.get("method", "?"),
                    redact_path(scope["path"]),
                    address,
                    reason,
                )
            response = JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        if path_token is not None:
            # The /t/<token> prefix is purely an auth vehicle: strip it so
            # routing sees the real path, and keep raw_path consistent.
            scope["path"] = rest
            scope["raw_path"] = rest.encode()

        # Who authenticated, for routes that not every token may use.
        scope["mcp_client"] = client

        if client not in self._seen_clients:
            self._seen_clients.add(client)
            logger.info("MCP client '%s' connected", client)
        else:
            logger.debug("authenticated request from client '%s'", client)
        await self.app(scope, receive, send)
