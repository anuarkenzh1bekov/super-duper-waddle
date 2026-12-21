"""Prometheus metrics for the api. /metrics is served by the app but never routed by Caddy."""

from __future__ import annotations

import time

from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest


def install(app: FastAPI) -> None:
    registry = CollectorRegistry()
    requests = Counter("af_api_requests_total", "HTTP requests", ["method", "route", "status"], registry=registry)
    latency = Histogram("af_api_request_seconds", "HTTP request latency", ["route"], registry=registry,
                        buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10))
    app.state.metrics_registry = registry

    @app.middleware("http")
    async def _metrics(request: Request, call_next):
        start = time.perf_counter()
        resp = await call_next(request)
        route = getattr(request.scope.get("route"), "path", None) or "unmatched"  # template, not the raw URL
        requests.labels(request.method, route, str(resp.status_code)).inc()
        latency.labels(route).observe(time.perf_counter() - start)
        return resp

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
