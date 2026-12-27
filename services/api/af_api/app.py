"""FastAPI application factory."""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from af_api import errors, observe
from af_api.agent_client import AgentClient, HttpAgentClient
from af_api.observe import mask_ip, note
from af_api.ratelimit import RateLimiter, TrustedProxy, client_ip
from af_api.security import CSRF_HEADER, csrf_ok
from af_api.tasks import CeleryTaskSender, TaskSender
from af_common.db import Database
from af_common.jsonlog import setup_logging
from af_common.s3 import S3Client
from af_common.settings import Settings, get_settings
from af_contracts import ErrorCode


class _Guard:
    """Rate limit, CSRF check and the last line of defence against unexpected errors.

    Pure ASGI: it does not wrap the response body, so SSE streams pass through untouched and a client disconnect
    reaches the endpoint directly. It stands inside CORS and Observe, so its answers get their headers too."""

    SKIP_LIMIT = ("/healthz", "/readyz", "/metrics")
    MEDIA = "/internal/media-auth"  # called by the proxy for every range of a video and every viewer chunk
    SWEEP_EVERY_S = 300.0

    def __init__(self, app, settings: Settings) -> None:
        self.app, self.s = app, settings
        self._last_sweep = time.monotonic()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        note(request, client=mask_ip(client_ip(request)))
        started = False

        async def tracked(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            refusal = self._refuse(request)
            if refusal:
                return await refusal(scope, receive, send)
            await self.app(scope, receive, tracked)
        except Exception:  # noqa: BLE001 - everything known is handled by errors.install
            resp = errors.unexpected(request)
            if not started:  # otherwise the connection is closed and the client sees a broken answer
                await resp(scope, receive, send)

    def _refuse(self, request: Request):
        limiter, path = request.app.state.limiter, request.url.path
        now = time.monotonic()
        if now - self._last_sweep > self.SWEEP_EVERY_S:  # idle keys must not pile up forever
            self._last_sweep = now
            limiter.sweep()
        if path not in self.SKIP_LIMIT and self.s.rate_limit_enabled:
            kind, limit = (("media", self.s.rate_limit_media_per_minute) if path == self.MEDIA
                           else ("ip", self.s.rate_limit_ip_per_minute))
            wait = limiter.check(f"{kind}:{client_ip(request)}", limit, 60)
            if wait:
                note(request, refused=True, error_code=ErrorCode.RATE_LIMITED.value, limit=f"{limit} per minute")
                return errors.problem(ErrorCode.RATE_LIMITED, 429, {"retry_after_seconds": int(wait)})
        if not csrf_ok(request):
            note(request, refused=True, error_code=ErrorCode.CSRF.value, reason=f"no {CSRF_HEADER} header")
            return errors.problem(ErrorCode.CSRF, 403)
        return None


def create_app(settings: Settings | None = None, *, db: Database | None = None,
               s3: S3Client | None = None, tasks: TaskSender | None = None,
               agent: AgentClient | None = None) -> FastAPI:
    s = settings or get_settings()
    own_db = db is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(s.log_level, s.log_format)
        if s.frontend_url.startswith("https://") and not s.cookie_secure:
            logging.getLogger("af.api").warning("AF_COOKIE_SECURE is false although the site is served over https: the browser"
                                                " would also send the session over plain http. Set it to true.")
        app.state.db = db or Database.of(s)
        try:
            if own_db:
                app.state.db.open()
            app.state.s3 = s3 or S3Client(s)
            app.state.s3.ensure_bucket()
        except Exception:
            logging.getLogger("af.api").critical("the api did not start: database or storage is not ready", exc_info=True)
            raise
        app.state.tasks = tasks or CeleryTaskSender(s.redis_url)
        app.state.agent = agent or HttpAgentClient(s)
        yield
        if own_db:
            app.state.db.close()

    app = FastAPI(title="ActionFlow API", version="0.1.0", lifespan=lifespan,
                  docs_url="/v1/docs" if s.api_docs else None, openapi_url="/v1/openapi.json" if s.api_docs else None,
                  redoc_url=None)
    app.state.settings = s
    app.state.limiter = RateLimiter()
    app.state.proxy = TrustedProxy(s.trusted_proxy)
    errors.install(app)
    # the last one added is the outermost: Observe > CORS > Guard > the app
    app.add_middleware(_Guard, settings=s)
    app.add_middleware(CORSMiddleware, allow_origins=s.cors_origins, allow_credentials=True,
                       allow_methods=["GET", "POST", "PUT", "DELETE"],
                       allow_headers=["content-type", "idempotency-key", "x-af-csrf", "authorization", "last-event-id",
                                      "x-request-id"],
                       expose_headers=["x-request-id", "retry-after"])
    observe.install(app)

    from af_api.routes import auth, corrections, health, matches, periods, questions, reports, runs, shares, uploads
    for mod in (health, auth, matches, uploads, runs, corrections, periods, reports, shares, questions):
        app.include_router(mod.router)
    return app
