# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
IndustryFlow Ingestion Service
High-throughput sensor data ingestion endpoint (Port 8003)
"""
from fastapi import FastAPI, Depends, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from industryflow_contracts.request_metrics import REQUEST_LATENCY_BUCKETS
from prometheus_fastapi_instrumentator import Instrumentator

from industryflow_contracts import build_info
from aiokafka import AIOKafkaConsumer
from datetime import datetime, timezone
import asyncio
import math
import logging

from config import get_settings
from schemas import SensorDataInput, SensorDataResponse
from dependencies import get_ingestion_identity
from kafka_producer import AsyncKafkaProducerSingleton, send_sensor_data
import tenant_status
import quota
from admission import Admission
import redis.asyncio as aioredis

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

settings = get_settings()

# The tenant-status follower (startup_event); cancelled on shutdown.
_status_task = None
# The shared count of tenant quotas (ADR-0049 dec 4). A client connects lazily, so an unreachable
# store at start admits readings without their cap and alerts, rather than stopping ingestion (dec 8).
quota_store = aioredis.from_url(settings.QUOTA_REDIS_URL, socket_connect_timeout=0.5, socket_timeout=0.5)

# FastAPI app
app = FastAPI(
    title="IndustryFlow Ingestion Service",
    description="High-throughput sensor data ingestion endpoint",
    version="1.0.0"
)

@app.exception_handler(RequestValidationError)
async def _invalid_body(request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's 422, with every non-finite number in an echoed input as text: JSON has no NaN or
    Infinity, so the default handler would fail on the very value it refuses and answer 500."""
    def _text(value):
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        if isinstance(value, dict):
            return {k: _text(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_text(v) for v in value]
        return value
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        content={"detail": _text(jsonable_encoder(exc.errors()))})


# No CORS middleware: only devices call this service, over mTLS, never a browser (ADR-0002).

# The process's share of the readings the ingest path holds at once (ADR-0052 dec 2): past it a device
# reading is refused with 503 before its body is read. The request metrics, added after it, wrap it, so a
# refusal is in them too.
app.add_middleware(Admission, share=settings.INGESTION_IN_FLIGHT_PER_PROCESS,
                   retry_after=settings.INGESTION_RETRY_AFTER_SECONDS,
                   processes=settings.INGESTION_WORKERS, control=settings.INGESTION_IN_FLIGHT_CONTROL)

# Prometheus metrics at /metrics (request rate/latency/in-flight — item 7). Scraped in-cluster
# on the service port; the mTLS edge denies /metrics so it is never exposed to devices.
Instrumentator().instrument(app, latency_lowr_buckets=REQUEST_LATENCY_BUCKETS).expose(app)
# The source revision this image was built from (ADR-0016 dec 8).
build_info.report("ingestion-service")

def tenant_status_consumer() -> AIOKafkaConsumer:
    """An unstarted consumer of the tenant-status stream: outside any group, from the newest offset."""
    return AIOKafkaConsumer(
        settings.KAFKA_TOPIC_TENANT_STATUS,
        bootstrap_servers=settings.KAFKA_BOOTSTRAP_SERVERS,
        group_id=None,
        enable_auto_commit=False,
        auto_offset_reset="latest",
        # The publisher's first send creates the topic; notice it within a status interval or so,
        # not the client's five-minute default.
        metadata_max_age_ms=30_000,
    )


@app.on_event("startup")
async def startup_event():
    """Initialize connections on startup"""
    logger.info("=" * 80)
    logger.info("🚀 Ingestion Service starting...")
    logger.info(f"Port: {settings.INGESTION_SERVICE_PORT}")
    logger.info(f"Kafka: {settings.KAFKA_BOOTSTRAP_SERVERS}")
    logger.info(f"Topic: {settings.KAFKA_TOPIC_SENSOR_DATA}")

    # Ingestion holds no database role; it only produces to Kafka (ADR-0002).
    logger.info("Initializing Kafka producer...")
    await AsyncKafkaProducerSingleton.get_producer()
    logger.info("✅ Kafka producer initialized")

    # Refuse suspended tenants from the tenant-status stream (ADR-0033 dec 3): a consumer outside
    # any group, from the newest offset, so every replica hears every tenant within one interval.
    global _status_task
    _status_task = asyncio.create_task(tenant_status.follow(tenant_status_consumer))
    logger.info(f"Tenant status: {settings.KAFKA_TOPIC_TENANT_STATUS}")

    logger.info("✅ Ingestion Service started successfully")
    logger.info("=" * 80)

@app.on_event("shutdown")
async def shutdown_event():
    """Clean shutdown"""
    logger.info("🛑 Ingestion Service shutting down...")

    if _status_task is not None:
        _status_task.cancel()
    await quota_store.aclose()

    # Close Kafka producer
    await AsyncKafkaProducerSingleton.close()

    logger.info("✅ Ingestion Service stopped")

@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "service": "ingestion",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "port": settings.INGESTION_SERVICE_PORT
    }

@app.post(
    "/ingest",
    response_model=SensorDataResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ingest sensor data (device mTLS)",
    description="""
    Sensor data ingestion for device/gateway producers.

    **Security (ADR-0002):**
    - Devices authenticate with mTLS at the edge; the tenant is read from the verified
      client-certificate SAN, never from the request body.
    - company_id is forced from the verified identity, preventing cross-tenant injection.
    """
)
async def ingest_sensor_data(
    data: SensorDataInput,
    identity: dict = Depends(get_ingestion_identity)
) -> SensorDataResponse:
    """
    Ingest sensor data. The company_id comes from the verified device certificate — it is
    never taken from the request body (ADR-0002 dec 5).
    """
    try:
        company_id_str = identity["company_id"]

        # Its stored-data caps (ADR-0049 dec 12): a tenant over either store's is refused its readings,
        # never accepted and dropped, so the device keeps them until a superuser raises the cap.
        # Checked first: a reading refused here takes no place in the tenant's count per second.
        stored = quota.stored_refusal(tenant_status.status.over(company_id_str))
        if stored is not None:
            await quota.record_refusal(quota_store, company_id_str, cap=stored)
            raise HTTPException(
                status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
                detail=f"Tenant over its stored-data quota ({stored})",
                headers={"Retry-After": str(quota.STORED_RETRY_AFTER_SECONDS)},
            )
        # The tenant's readings cap (ADR-0049): refused before it is produced, so the device keeps
        # the reading and sends it again.
        cap = tenant_status.status.overrides(company_id_str).get(
            quota.CAP, settings.READINGS_PER_SECOND_DEFAULT)
        if not await quota.admit(quota_store, company_id_str, cap):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Tenant at its quota of {cap} readings per second",
                headers={"Retry-After": "1"},
            )
        
        # Build Kafka message
        kafka_message = {
            "timestamp": data.timestamp.isoformat(),
            "sensor_id": str(data.sensor_id),
            "equipment_id": str(data.equipment_id),
            "site_id": data.site_id,
            "company_id": company_id_str,
            "value": data.value,
            "unit": data.unit,
            "quality_code": data.quality_code if data.quality_code is not None else 0
        }
        
        # Send to Kafka
        success = await send_sensor_data(kafka_message)
        
        if not success:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Failed to queue message to Kafka"
            )
        
        return SensorDataResponse(
            status="accepted",
            message="Sensor data queued for processing",
            company_id=company_id_str,
            sensor_id=data.sensor_id,
            timestamp=data.timestamp
        )
        
    except HTTPException:
        raise
    except Exception:
        # The detail stays in the log; the device gets a generic message.
        logger.exception("Ingestion error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@app.get("/stats")
async def get_ingestion_stats(
    identity: dict = Depends(get_ingestion_identity)
):
    """Get ingestion statistics for the authenticated tenant."""
    return {
        "company_id": identity["company_id"],
        "device_id": identity.get("device_id"),
        "auth": identity.get("source", "mtls"),
        "message": "Ingestion statistics endpoint",
        "status": "active"
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=settings.INGESTION_SERVICE_PORT,
        lifespan="on",
    )
