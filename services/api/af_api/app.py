"""FastAPI application factory."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from af_api import errors, metrics
from af_api.ratelimit import RateLimiter, client_ip, enforce
from af_api.security import csrf_ok
from af_api.agent_client import AgentClient, HttpAgentClient
from af_api.tasks import CeleryTaskSender, TaskSender
from af_common.db import Database
from af_common.jsonlog import setup_logging
from af_common.s3 import S3Client
from af_common.settings import Settings, get_settings
from af_contracts import ErrorCode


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

    @app.middleware("http")
    async def _guard(request: Request, call_next):
        if request.url.path not in ("/healthz", "/readyz", "/metrics") and s.rate_limit_enabled:
            wait = app.state.limiter.check(f"ip:{client_ip(request)}", s.rate_limit_ip_per_minute, 60)
            if wait:
                resp = errors.problem(ErrorCode.RATE_LIMITED, 429, {"retry_after_seconds": int(wait)})
                resp.headers["Retry-After"] = str(int(wait))
                return resp
        if not csrf_ok(request):
            return errors.problem(ErrorCode.CSRF, 403)
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    app.add_middleware(CORSMiddleware, allow_origins=s.cors_origins, allow_credentials=True,
                       allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["content-type", "idempotency-key", "x-af-csrf", "authorization"])

    from af_api.routes import auth, corrections, health, matches, questions, reports, runs, shares, uploads
    for mod in (health, auth, matches, uploads, runs, corrections, reports, shares, questions):
        app.include_router(mod.router)
    return app
