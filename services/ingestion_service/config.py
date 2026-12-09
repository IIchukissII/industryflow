# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import os
from functools import lru_cache

from industryflow_contracts import quotas, tenant_status

# The header conventions a terminating mTLS edge uses to forward the verified client
# certificate (ADR-0002 dec 2): our compose nginx edge sets X-Client-*, ingress-nginx
# (ADR-0009) sets ssl-client-*. A deployment names exactly one; the other is foreign there.
DEVICE_IDENTITY_HEADER_CONVENTIONS = ("x-client", "ssl-client")


class Settings:
    """Configuration for Ingestion Service - NO DEFAULTS.

    Ingestion is device-only and stateless: it authenticates producers by mTLS, produces to
    Kafka and reads the tenant-status stream from it, and counts each tenant's readings in the
    shared count of tenant quotas. It holds no database role, no JWT secret and no CORS policy
    (ADR-0002): no browser ever calls it.
    """

    # Server
    INGESTION_SERVICE_PORT: int = int(os.getenv("INGESTION_SERVICE_PORT"))

    # Kafka
    KAFKA_BOOTSTRAP_SERVERS: str = os.getenv("KAFKA_BOOTSTRAP_SERVERS")
    KAFKA_TOPIC_SENSOR_DATA: str = os.getenv("KAFKA_TOPIC_SENSOR_DATA")

    # Which edge header convention carries the verified certificate in this deployment
    # (one of DEVICE_IDENTITY_HEADER_CONVENTIONS). Required: guessing it, or accepting
    # either, would let a header the edge does not set reach the identity check.
    DEVICE_IDENTITY_HEADERS: str = os.getenv("DEVICE_IDENTITY_HEADERS", "")

    # The tenant-status stream suspended tenants are refused from (ADR-0033 dec 3); the alert worker
    # publishes it under the same name. The default is the shared contract's.
    KAFKA_TOPIC_TENANT_STATUS: str = os.getenv("KAFKA_TOPIC_TENANT_STATUS", tenant_status.DEFAULT_TOPIC)

    # The shared count of tenant quotas (ADR-0002 dec 3, ADR-0049 dec 4): counters only.
    QUOTA_REDIS_URL: str = os.getenv("QUOTA_REDIS_URL", "")

    def __init__(self):
        # The process's share of the readings the ingest path holds at once (ADR-0052 dec 2), which the
        # deployment derives from its capacity (scripts/host-memory.py); required, as no share is chosen.
        share = os.getenv("INGESTION_IN_FLIGHT_PER_PROCESS", "")
        if not share.isdigit() or int(share) < 1:
            raise RuntimeError("INGESTION_IN_FLIGHT_PER_PROCESS must be a whole number of at least 1 "
                               f"(got {share!r}): the deployment derives it, scripts/host-memory.py")
        self.INGESTION_IN_FLIGHT_PER_PROCESS = int(share)
        # The path's processes, over which a controller's bound is shared, and the file a controller writes it to
        # (ADR-0054 dec 2, 5, 7; ADR-0055 dec 1, 2); unset, the evaluated share holds and nothing changes it while the service runs.
        workers = os.getenv("INGESTION_WORKERS", "")
        if not workers.isdigit() or int(workers) < 1:
            raise RuntimeError("INGESTION_WORKERS must be a whole number of at least 1 "
                               f"(got {workers!r}): the deployment derives it, scripts/host-memory.py")
        self.INGESTION_WORKERS = int(workers)
        self.INGESTION_IN_FLIGHT_CONTROL = os.getenv("INGESTION_IN_FLIGHT_CONTROL", "") or None
        retry = os.getenv("INGESTION_RETRY_AFTER_SECONDS", "")
        if not retry.isdigit() or int(retry) < 1:
            raise RuntimeError("INGESTION_RETRY_AFTER_SECONDS must be a whole number of seconds, at least 1 "
                               f"(got {retry!r}): the deployment derives it, scripts/host-memory.py")
        self.INGESTION_RETRY_AFTER_SECONDS = int(retry)
        # The platform default of the readings cap (ADR-0049 dec 2, 6); a mistyped value stops the
        # service here rather than leaving tenants uncapped.
        self.READINGS_PER_SECOND_DEFAULT = quotas.defaults()[quotas.READINGS_PER_SECOND]
        if not self.QUOTA_REDIS_URL:
            raise RuntimeError("QUOTA_REDIS_URL must be set: the shared count of tenant quotas")
        if not self.KAFKA_TOPIC_SENSOR_DATA:
            raise RuntimeError("KAFKA_TOPIC_SENSOR_DATA must be set")
        if self.DEVICE_IDENTITY_HEADERS not in DEVICE_IDENTITY_HEADER_CONVENTIONS:
            raise RuntimeError(
                "DEVICE_IDENTITY_HEADERS must be one of "
                f"{', '.join(DEVICE_IDENTITY_HEADER_CONVENTIONS)} (got {self.DEVICE_IDENTITY_HEADERS!r})"
            )

    @property
    def kafka_bootstrap_servers(self) -> str:
        return self.KAFKA_BOOTSTRAP_SERVERS

@lru_cache()
def get_settings() -> Settings:
    return Settings()
