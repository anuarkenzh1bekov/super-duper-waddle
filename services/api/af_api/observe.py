"""One record per request: request id, access log, Prometheus metrics and security headers.

Everything is one pure ASGI middleware around the whole app, so refusals of the guard, CORS answers and 500s are
logged and counted like any other response. It does not wrap the body, so event streams pass through untouched.

Handlers add the reason of a refusal to ``scope["af_log"]`` (see :func:`note`); it ends up in the access line. The
path is logged without the query, and tokens in it are cut out. /metrics is served by the app but never routed by Caddy.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from starlette.datastructures import Headers, MutableHeaders

from af_common.jsonlog import log_context, redact

log = logging.getLogger("af.access")

SECURITY_HEADERS = (("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                    ("X-Frame-Options", "DENY"), ("Cache-Control", "no-store"))
METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
QUIET = {"/healthz", "/readyz", "/metrics", "/internal/media-auth"}  # logged only when something is wrong
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")


def note(request: Request, **fields: Any) -> None:
    """Add fields to the access line of this request."""
    request.scope.setdefault("af_log", {}).update(fields)


class Observe:
    def __init__(self, app, requests: Counter, latency: Histogram) -> None:
        self.app, self.requests, self.latency = app, requests, latency

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        given = Headers(scope=scope).get("x-request-id", "")
        request_id = given if _REQUEST_ID.fullmatch(given) else uuid.uuid4().hex
        fields: dict[str, Any] = {}
        scope["af_log"] = fields
        start, answered, status = time.perf_counter(), None, 500

        async def send_out(message):
            nonlocal answered, status
            if message["type"] == "http.response.start":
                answered, status = time.perf_counter(), message["status"]
                headers = MutableHeaders(scope=message)
                for k, v in SECURITY_HEADERS:
                    headers.setdefault(k, v)
                headers["X-Request-Id"] = request_id
            await send(message)

        with log_context(request_id=request_id):
            try:
                await self.app(scope, receive, send_out)
            finally:
                self._record(scope, status, (answered or time.perf_counter()) - start, fields)

    def _record(self, scope, status: int, seconds: float, fields: dict[str, Any]) -> None:
        # the template of the route, never the raw URL: labels must not grow with the input
        route = getattr(scope.get("route"), "path", None) or ("(refused)" if fields.get("refused") else "(unmatched)")
        method = scope["method"] if scope["method"] in METHODS else "other"
        self.requests.labels(method, route, str(status)).inc()
        self.latency.labels(route).observe(seconds)  # until the first byte: a stream may stay open for hours
        path = redact(scope["path"])
        if status < 400 and scope["path"] in QUIET:
            level = logging.DEBUG
        else:
            level = logging.WARNING if status >= 500 else logging.INFO
        code = fields.get("error_code")
        log.log(level, "%s %s -> %d%s", method, path, status, f" ({code})" if code else "",
                extra={"method": method, "path": path, "status": status, "ms": round(seconds * 1000, 1),
                       **{k: v for k, v in fields.items() if k != "refused"}})


def install(app: FastAPI) -> None:
    registry = CollectorRegistry()
    requests = Counter("af_api_requests_total", "HTTP requests", ["method", "route", "status"], registry=registry)
    latency = Histogram("af_api_request_seconds", "Time to the first byte of the answer", ["route"], registry=registry,
                        buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10))
    app.state.metrics_registry = registry
    app.add_middleware(Observe, requests=requests, latency=latency)

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)


def mask_ip(ip: str) -> str:
    """The address as the access log keeps it: the /24 of an IPv4 address, the /48 of an IPv6 one. Enough to see where
    traffic comes from, not enough to name a visitor. The rate limiter keeps the full address; this is only for logs."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:  # not an address at all (a test client, a unix socket): nothing of it is logged
        return "unknown"
    if addr.version == 6 and addr.ipv4_mapped is not None:  # ::ffff:203.0.113.7 is an IPv4 address
        addr = addr.ipv4_mapped
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))
