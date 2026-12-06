# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
MLOps FastAPI Service - Main Application
Provides model-registry, feature-config, and inference endpoints with schema-per-tenant
isolation. Experiment/registered-model reads moved to the ADR-0019 tracking gateway (which
enforces real per-tenant namespacing); this service no longer proxies MLflow's shared DB.
"""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from industryflow_contracts.request_metrics import REQUEST_LATENCY_BUCKETS
from prometheus_fastapi_instrumentator import Instrumentator

from industryflow_contracts import build_info
import asyncpg
import logging
import secrets
from pathlib import Path

# Auth cookie names — must match the gateway's CookieTransport / CSRF cookie (ADR-0004 dec 3).
ACCESS_COOKIE = "if_access"
CSRF_COOKIE = "if_csrf"

import config
from repository import MLRepository
from routers import (
    health_router, models_router, registered_models_router,
    experiments_router, inference_router, feature_configs_router,
    drift_router, capabilities_router,
)
from feature_engineering import AggregateBaselineProvider, StatefulFeatureSwitch

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Model directory
MODEL_DIR = Path(config.config.MODEL_DIR)
MODEL_DIR.mkdir(exist_ok=True)

# Create FastAPI app
app = FastAPI(
    title="IndustryFlow MLOps Service",
    description="Machine Learning Operations API with schema-per-tenant isolation",
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.Config.cors_origins(config.config.CORS_ORIGINS),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def csrf_protect(request, call_next):
    """
    Double-submit CSRF protection for cookie-authenticated browser requests (ADR-0004
    dec 3), mirroring the gateway. Enforced only on unsafe methods when the request
    carries the access cookie and no bearer header — bearer/internal-token service
    clients (e.g. the alert worker calling /api/inference) are not CSRF-vulnerable.
    """
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        cookie_authed = ACCESS_COOKIE in request.cookies and not request.headers.get("authorization")
        if cookie_authed:
            csrf_cookie = request.cookies.get(CSRF_COOKIE)
            csrf_header = request.headers.get("x-csrf-token")
            if not (csrf_cookie and csrf_header and secrets.compare_digest(csrf_cookie, csrf_header)):
                return JSONResponse(status_code=403, content={"detail": "CSRF token missing or invalid"})
    return await call_next(request)


# Prometheus metrics
Instrumentator().instrument(app, latency_lowr_buckets=REQUEST_LATENCY_BUCKETS).expose(app)
# The source revision this image was built from (ADR-0016 dec 8).
build_info.report("ml-service-api")


# ============================================================================
# Include Routers
# ============================================================================

app.include_router(health_router)
app.include_router(models_router)
app.include_router(registered_models_router)
# Tenant-scoped experiment/run browsing (ADR-0019) — replaces the removed /api/mlflow/* shim.
app.include_router(experiments_router)
app.include_router(inference_router)
app.include_router(feature_configs_router)
app.include_router(drift_router)
# What this deployment can load and interpret (ADR-0028 dec 5) — discovered from the registry.
app.include_router(capabilities_router)


# ============================================================================
# Startup/Shutdown Events
# ============================================================================

@app.on_event("startup")
async def startup_event():
    """Initialize ML service on startup"""
    logger.info("="*60)
    logger.info("MLOps API starting up...")
    
    # Validate configuration
    try:
        config.config.validate()
    except RuntimeError as e:
        logger.error(f"Configuration validation failed: {e}")
        raise

    # The ended-session record every request is checked against (ADR-0004 dec 2). Required.
    import redis.asyncio as aioredis
    app.state.session_store = aioredis.from_url(config.config.SESSION_REDIS_URL)

    # The capability store, for demand-minting upload handles (ADR-0030 dec 3). Optional: a
    # deployment that mints none simply has none, and the surface refuses honestly rather than
    # failing obscurely at the first request. This is ADR-0015's shared capability store, NOT a
    # feature store (this service holds no windowing state, ADR-0023 dec 7).
    app.state.capability_store = None
    if config.config.CAPABILITY_REDIS_URL:
        app.state.capability_store = aioredis.from_url(config.config.CAPABILITY_REDIS_URL)
        logger.info("Capability store connected — upload capabilities can be minted (ADR-0030)")
    else:
        logger.info("No capability store configured — this deployment mints no upload capabilities")

    # Load configured extension plugins (ADR-0010): registers their feature transforms.
    from extensions import load_extension_modules, registered_transforms, EXTENSION_API_VERSION
    modules = [m for m in config.config.EXTENSION_MODULES.split(",") if m.strip()]
    loaded = load_extension_modules(modules)
    logger.info(f"Extension API {EXTENSION_API_VERSION}; modules: {loaded or 'none'}; "
                f"transforms: {registered_transforms()}")

    # Create connection pool for industryflow database
    try:
        app.state.db_pool = await asyncpg.create_pool(
            host=config.config.DB_HOST,
            port=int(config.config.DB_PORT),
            database=config.config.DB_NAME,
            user=config.config.ML_SERVICE_DB_USER,
            password=config.config.ML_SERVICE_DB_PASSWORD,
            min_size=2,
            max_size=4,
            command_timeout=60,
            ssl=config.db_ssl_context(),
        )
        logger.info(f"Database pool created: {config.config.ML_SERVICE_DB_USER}@{config.config.DB_HOST}/{config.config.DB_NAME}")
    except Exception as e:
        logger.error(f"Failed to create database pool: {e}")
        raise

    # Create repository instance
    app.state.ml_repository = MLRepository(app.state.db_pool)
    logger.info("Repository initialized")

    # Baseline provider: reads windowed baselines (rolling mean/std) from the Spark-materialized
    # aggregate tables (ADR-0023), replacing the Redis feature store as the windowing substrate.
    app.state.baseline_provider = AggregateBaselineProvider(app.state.db_pool)
    logger.info("Baseline provider initialized (Spark aggregate tables)")

    # Stateful-feature kill-switch (ADR-0024): the operator control that neutralizes the stateful
    # feature class — without calling it — when the aggregate substrate is degraded.
    app.state.stateful_switch = StatefulFeatureSwitch(app.state.db_pool)
    logger.info("Stateful-feature kill-switch initialized (public.platform_config)")

    logger.info(f"Model directory: {MODEL_DIR}")
    logger.info(f"Existing models: {len(list(MODEL_DIR.glob('*.pkl')))}")
    logger.info(f"MLflow Tracking URI: {config.config.MLFLOW_TRACKING_URI}")
    logger.info("MLOps API startup complete")
    logger.info("="*60)


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on shutdown"""
    logger.info("MLOps API shutting down...")

    # The baseline provider shares the DB pool (closed below); nothing to close here.

    # Close database pool
    if hasattr(app.state, 'db_pool'):
        await app.state.db_pool.close()
        logger.info("Database pool closed")

    logger.info("Shutdown complete")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002, log_level="info", lifespan="on")
