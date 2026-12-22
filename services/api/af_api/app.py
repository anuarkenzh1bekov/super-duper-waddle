"""FastAPI application factory."""

from __future__ import annotations

import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import MutableHeaders

from af_api import errors, metrics
from af_api.agent_client import AgentClient, HttpAgentClient
from af_api.ratelimit import RateLimiter, client_ip
from af_api.security import csrf_ok
from af_api.tasks import CeleryTaskSender, TaskSender
from af_common.db import Database
from af_common.jsonlog import setup_logging
from af_common.s3 import S3Client
from af_common.settings import Settings, get_settings
from af_contracts import ErrorCode


class _Guard:
    """Rate limit, CSRF check and security headers as a pure ASGI middleware.

    Unlike ``@app.middleware("http")`` it does not wrap the response body, so SSE streams pass through untouched
    and a client disconnect reaches the endpoint directly."""

    SKIP_LIMIT = ("/healthz", "/readyz", "/metrics")
    HEADERS = (("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
               ("X-Frame-Options", "DENY"), ("Cache-Control", "no-store"))
    SWEEP_EVERY_S = 300.0

    def __init__(self, app, settings: Settings) -> None:
        self.app, self.s = app, settings
        self._last_sweep = time.monotonic()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        limiter = scope["app"].state.limiter
        now = time.monotonic()
        if now - self._last_sweep > self.SWEEP_EVERY_S:  # idle keys must not pile up forever
            self._last_sweep = now
            limiter.sweep()
        if request.url.path not in self.SKIP_LIMIT and self.s.rate_limit_enabled:
            wait = limiter.check(f"ip:{client_ip(request)}", self.s.rate_limit_ip_per_minute, 60)
            if wait:
                resp = errors.problem(ErrorCode.RATE_LIMITED, 429, {"retry_after_seconds": int(wait)})
                resp.headers["Retry-After"] = str(int(wait))
                return await resp(scope, receive, send)
        if not csrf_ok(request):
            return await errors.problem(ErrorCode.CSRF, 403)(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for k, v in self.HEADERS:
                    headers.setdefault(k, v)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(settings: Settings | None = None, *, db: Database | None = None,
               s3: S3Client | None = None, tasks: TaskSender | None = None,
               agent: AgentClient | None = None) -> FastAPI:
    s = settings or get_settings()
    own_db = db is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging()
        app.state.db = db or Database(s.database_url, min_size=s.db_pool_min, max_size=s.db_pool_max)
        if own_db:
            app.state.db.open()
        app.state.s3 = s3 or S3Client(s)
        app.state.s3.ensure_bucket()
        app.state.tasks = tasks or CeleryTaskSender(s.redis_url)
        app.state.agent = agent or HttpAgentClient(s)
        yield
        if own_db:
            app.state.db.close()

    app = FastAPI(title="ActionFlow API", version="0.1.0", lifespan=lifespan,
                  docs_url="/v1/docs", openapi_url="/v1/openapi.json")
    app.state.settings = s
    app.state.limiter = RateLimiter()
    errors.install(app)
    metrics.install(app)

    app.add_middleware(_Guard, settings=s)

    app.add_middleware(CORSMiddleware, allow_origins=s.cors_origins, allow_credentials=True,
                       allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["content-type", "idempotency-key", "x-af-csrf", "authorization"])

    from af_api.routes import auth, corrections, health, matches, questions, reports, runs, shares, uploads
    for mod in (health, auth, matches, uploads, runs, corrections, reports, shares, questions):
        app.include_router(mod.router)
    return app
