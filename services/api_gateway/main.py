# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import logging
import secrets
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
from industryflow_contracts.request_metrics import REQUEST_LATENCY_BUCKETS
from prometheus_fastapi_instrumentator import Instrumentator

from industryflow_contracts import build_info

from config import CORS_ALLOW_CREDENTIALS, cors_origin_list, get_settings
from origins import origin_admitted
from routers import (
    health, measurements, aggregations, websocket, cache,
    training_data, alerts_history, companies,
    equipment, alert_rules, auth_tokens, notebook_entry, user_admin, capability_use, platform_switches,
    tenant_quotas, dashboards_assertion,
)
from database import close_engine, engine
from messaging.redis_client import redis_client
from messaging.cache_updater import update_redis_cache
from messaging import capability_audit_drain, quota_metrics, quota_store

# Authentication imports
from users import auth_backend, fastapi_users, ACCESS_COOKIE
import capability_store_rebuild
import sign_in_throttle
import users

import asyncio

settings = get_settings()


async def _first_run(retry_seconds: float = 30.0) -> None:
    """A platform with no account gets its first superuser (ADR-0004 dec 11). The gateway serves
    meanwhile; a failure is logged and tried again until the platform has an account."""
    import first_run
    from database import AsyncSessionLocal

    s = get_settings()
    try:
        first_run.checked_email(s.PLATFORM_ADMIN_EMAIL)
    except ValueError as exc:
        logging.getLogger(__name__).error("first-run superuser not created: %s", exc)
        return
    while True:
        try:
            async with AsyncSessionLocal() as session:
                await first_run.ensure_first_superuser(session, s.PLATFORM_ADMIN_EMAIL, s.PLATFORM_ADMIN_PASSWORD,
                                                       s.PLATFORM_ADMIN_TENANT)
            return
        except Exception as exc:  # noqa: BLE001 - see above
            logging.getLogger(__name__).error("first-run superuser not created, retrying in %ss: %s: %s",
                                              retry_seconds, type(exc).__name__, exc)
            await asyncio.sleep(retry_seconds)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Manage application lifespan events."""
    # Startup
    from dependencies import EDGE_PEERS
    sign_in_throttle.check_configuration(get_settings().SIGN_IN_THROTTLE, EDGE_PEERS)
    await redis_client.connect()
    first_run_task = asyncio.create_task(_first_run())

    cache_task = asyncio.create_task(update_redis_cache())
    # The one writer of the capability-use record (ADR-0042 dec 4); the store is the same Redis.
    audit_task = asyncio.create_task(capability_audit_drain.run(redis_client.redis, engine))
    # The capability store's denials, re-derived whenever it lacks its rebuild record (ADR-0015 dec 8).
    rebuild_task = asyncio.create_task(capability_store_rebuild.run(redis_client.redis, engine))
    # Tenant quota refusals, per cap, on the platform plane (ADR-0049 dec 5).
    quota_task = asyncio.create_task(quota_metrics.run(quota_store.quota_store()))

    yield

    # Shutdown
    for task in (cache_task, audit_task, rebuild_task, quota_task, first_run_task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


    await redis_client.disconnect()
    await close_engine()


app = FastAPI(
    title=settings.API_TITLE,
    version=settings.API_VERSION,
    description=settings.API_DESCRIPTION,
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    # Explicit origin allowlist (comma-separated in CORS_ORIGINS); Settings refuses "*" while
    # credentials are allowed (ADR-0004 dec 6).
    allow_origins=cors_origin_list(settings.CORS_ORIGINS),
    allow_credentials=CORS_ALLOW_CREDENTIALS,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def remember_the_request(request, call_next):
    """What the request asks, for the one check that depends on it inside authentication: an
    account that must change its password may do only that (ADR-0004 dec 11, users.py)."""
    token = users.CURRENT_REQUEST.set((request.method, request.url.path))
    try:
        return await call_next(request)
    finally:
        users.CURRENT_REQUEST.reset(token)


@app.middleware("http")
async def csrf_protect(request, call_next):
    """
    Double-submit CSRF protection for cookie-authenticated browser requests (ADR-0004
    dec 3). Enforced only on unsafe methods when the request carries the access cookie and
    no bearer header (bearer/API clients are not CSRF-vulnerable). /auth/* is exempt — those
    endpoints authenticate by credentials or the refresh token, not the access cookie.
    """
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        cookie_authed = ACCESS_COOKIE in request.cookies and not request.headers.get("authorization")
        if cookie_authed and not request.url.path.startswith("/auth/"):
            csrf_cookie = request.cookies.get(auth_tokens.CSRF_COOKIE)
            csrf_header = request.headers.get("x-csrf-token")
            if not (csrf_cookie and csrf_header and secrets.compare_digest(csrf_cookie, csrf_header)):
                return JSONResponse(status_code=403, content={"detail": "CSRF token missing or invalid"})
    return await call_next(request)


@app.middleware("http")
async def refuse_foreign_origins(request, call_next):
    """
    A state-changing request a browser sent from an origin the gateway does not admit is refused,
    whatever it carries (ADR-0048 dec 2; ``origins.origin_admitted``). The notebook origin is the same
    site, so the browser attaches the platform cookies to its requests; this keeps /auth/*, which the
    double-submit check above exempts, out of its reach as well.
    """
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and not origin_admitted(
            request.headers.get("origin"), request.headers.get("host")):
        return JSONResponse(status_code=403, content={"detail": "Cross-origin request refused"})
    return await call_next(request)


# Prometheus metrics
Instrumentator().instrument(app, latency_lowr_buckets=REQUEST_LATENCY_BUCKETS).expose(app)
# The source revision this image was built from (ADR-0016 dec 8).
build_info.report("api-gateway")

# Authentication routes
app.include_router(
    fastapi_users.get_auth_router(auth_backend),
    prefix="/auth/jwt",
    tags=["auth"],
)

# No public registration and no generic users router: self-service and tenant-scoped user
# administration live in user_admin (ADR-0003 dec 1, ADR-0004 dec 4-5).
app.include_router(user_admin.router)

# Refresh-token auth (login -> access + refresh, /auth/refresh, /auth/logout) — ADR-0004
app.include_router(auth_tokens.router)
# Entering the notebook origin and the SSO proxy's session check (ADR-0048, ADR-0014).
app.include_router(notebook_entry.router)
app.include_router(dashboards_assertion.router)


# API routers
app.include_router(health.router)
app.include_router(measurements.router)
app.include_router(aggregations.router)
app.include_router(websocket.router)
app.include_router(cache.router)
app.include_router(training_data.router)
app.include_router(alerts_history.router)
app.include_router(alert_rules.router)

# Admin endpoints
app.include_router(companies.router)
app.include_router(equipment.router)
app.include_router(capability_use.router)
app.include_router(platform_switches.router)
app.include_router(tenant_quotas.router)


@app.get("/", tags=["Root"])
async def root():
    """Root endpoint - API information"""
    return {
        "name": settings.API_TITLE,
        "version": settings.API_VERSION,
        "description": settings.API_DESCRIPTION,
        "docs_url": "/docs",
        "architecture": "Schema-per-tenant (v5.0)",
        "endpoints": {
            "health": "/health",
            "auth_login": "/auth/jwt/login",
            "users_me": "/users/me",
            "users": "/api/users",
            "measurements": "/api/measurements",
            "measurements_latest": "/api/measurements/latest",
            "aggregations_1min": "/api/aggregations/1min",
            "aggregations_5min": "/api/aggregations/5min",
            "aggregations_1hour": "/api/aggregations/1hour",
            "websocket_sensors": "/ws/sensors",
            "cache_sensors": "/api/cache/sensors",
            "training_data": "/api/training-data/equipment/{equipment_id}",
            "alerts": "/api/alerts",
            "alert_rules": "/api/alert-rules",
            "companies": "/api/companies",
            "equipment": "/api/equipment"
        }
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True, lifespan="on")
