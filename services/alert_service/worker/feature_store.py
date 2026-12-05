# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Latest-value snapshot store for the alert worker's ML rules.

Holds each sensor's latest reading per tenant and equipment in Redis; the ML rules read the latest
value of each sensor as one snapshot (ADR-0023 dec 7). No windowed or derived features are computed
here, and no window is kept.
"""
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Tuple
import redis.asyncio as redis
from industryflow_contracts import tenancy

logger = logging.getLogger(__name__)


class FeatureStore:
    """
    The latest reading of each sensor, per tenant and equipment (ADR-0023 dec 7: a snapshot join, no
    window). The ML rules read the latest value of each sensor they need as one snapshot.

    Key: "features:{company_id}:{equipment_id}:{sensor_name}". company_id is the tenant the reading
    was stamped with at ingestion (from the device certificate), so one tenant's key can never name
    another tenant's readings, whatever the equipment ids are.
    Value: the sensor's latest reading, JSON {timestamp, value}, expiring ttl_seconds after it was
    written. A reading is one write and a snapshot one read, whatever the number of sensors.
    """

    def __init__(self, redis_url: Optional[str] = None, ttl_seconds: int = 3600, client=None):
        """
        Args:
            redis_url: Redis connection URL (e.g., "redis://localhost:6379/0")
            ttl_seconds: How long a sensor's latest reading is kept after it was written
            client: An asyncio Redis client to use instead of one opened from redis_url
        """
        self.ttl_seconds = ttl_seconds
        if client is None:
            logger.info(f"Connecting to Redis Feature Store: {redis_url}")
            client = redis.from_url(redis_url or "redis://localhost:6379/0", encoding="utf-8",
                                    decode_responses=True)
        self.redis_client = client

    async def ping(self) -> None:
        """Raise unless the backend answers. Called at startup so a wrong or unreachable
        REDIS_URL stops the worker instead of leaving the ML rules silently blind."""
        await self.redis_client.ping()

    async def close(self):
        """Close Redis connection"""
        await self.redis_client.aclose()

    @staticmethod
    def _make_key(company_id: str, equipment_id: str, sensor_name: str) -> str:
        """The key of a sensor's latest reading: the tenant's prefix (canonicalised, so one tenant has
        exactly one key space), the equipment and the sensor's name."""
        equipment = str(uuid.UUID(str(equipment_id)))
        return f"{tenancy.feature_reading_prefix(company_id)}{equipment}:{sensor_name}"

    async def store_reading(
        self,
        company_id: str,
        equipment_id: str,
        sensor_name: str,
        timestamp: str,
        value: float
    ) -> None:
        """Keep a reading as its sensor's latest."""
        key = self._make_key(company_id, equipment_id, sensor_name)
        await self.redis_client.set(key, json.dumps({"timestamp": timestamp, "value": float(value)}),
                                    ex=self.ttl_seconds)
        logger.debug(f"Stored reading: {sensor_name}={value} at {timestamp}")

    async def get_current_snapshot(
        self,
        company_id: str,
        equipment_id: str,
        sensor_names: List[str],
        max_age_seconds: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> Tuple[Dict[str, float], Optional[datetime]]:
        """
        Get current (most recent) values for multiple sensors

        Args:
            company_id: Tenant UUID
            equipment_id: Equipment UUID
            sensor_names: List of sensor names
            max_age_seconds: A sensor whose latest reading is older than this (by its own event
                time) is left out, exactly as if it had never reported: a stale value is not a
                current one. None disables the bound.
            now: Reference time for the age check (defaults to the current UTC time)

        Returns:
            (snapshot, as_of): snapshot maps sensor_name -> latest value, missing and stale
            sensors are not in it; as_of is the newest event time among the values used (None
            when the snapshot is empty).
        """
        now = now or datetime.now(timezone.utc)
        snapshot: Dict[str, float] = {}
        as_of: Optional[datetime] = None
        stale = []
        if not sensor_names:
            return snapshot, as_of

        stored = await self.redis_client.mget(
            [self._make_key(company_id, equipment_id, name) for name in sensor_names])
        for sensor_name, raw in zip(sensor_names, stored):
            latest = stored_reading(raw)
            if latest is None:
                continue
            at = reading_time(latest.get('timestamp'))
            if max_age_seconds is not None and (at is None or (now - at).total_seconds() > max_age_seconds):
                stale.append(sensor_name)
                continue

            snapshot[sensor_name] = latest['value']
            if at is not None and (as_of is None or at > as_of):
                as_of = at

        if stale:
            logger.info(f"Stale readings left out of the snapshot for {equipment_id}: {stale}")
        logger.debug(f"Retrieved snapshot for {equipment_id}: {len(snapshot)}/{len(sensor_names)} sensors")
        return snapshot, as_of

    async def health_check(self) -> Dict[str, Any]:
        """Whether the store answers, and its configuration."""
        try:
            await self.redis_client.ping()
            return {"backend": "redis", "status": "healthy", "config": {"ttl_seconds": self.ttl_seconds}}
        except Exception as e:
            logger.error(f"Feature Store health check failed: {e}")
            return {"backend": "redis", "status": "unhealthy", "error": str(e)}


def stored_reading(raw: Any) -> Optional[Dict[str, Any]]:
    """A stored value as a reading {timestamp, value}, or None: nothing stored, or a value that is not one
    reading (a key written in another shape counts as no reading until its sensor reports again)."""
    if raw is None:
        return None
    try:
        reading = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(reading, dict) or not isinstance(reading.get('value'), (int, float)):
        return None
    return reading


def reading_time(ts: Any) -> Optional[datetime]:
    """A stored reading's event time as aware UTC, or None when it is absent or unparseable."""
    if not isinstance(ts, str):
        return None
    try:
        at = datetime.fromisoformat(ts.replace('Z', '+00:00'))
    except ValueError:
        return None
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
