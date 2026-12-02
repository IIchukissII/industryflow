# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Liveness check for the alert worker (compose healthcheck and the Helm exec livenessProbe).

The worker serves no HTTP API (its one listener serves only its build revision), and "PID 1 is still python" says nothing about whether it consumes:
a consumer loop can end or hang while the process stays up. The loop touches HEARTBEAT_FILE on
every poll, so a stale or missing file is exactly "nothing is consuming". Each member of the group
the worker runs (ALERT_DETECTOR_WORKERS, ADR-0005 dec 7) touches its own, and every one must be fresh:
a member that stopped consuming leaves its partitions unread. Exit 0 when fresh, 1 otherwise.
"""
import os
import sys
import time

from config import config, member_heartbeat


def heartbeat_age(path: str, now: float) -> float:
    """Seconds since the heartbeat file was touched; infinity when it does not exist."""
    try:
        return now - os.path.getmtime(path)
    except OSError:
        return float("inf")


def main() -> int:
    max_age = config.HEARTBEAT_MAX_AGE_SECONDS
    now = time.time()
    stale = []
    for member in range(max(1, config.ALERT_DETECTOR_WORKERS)):
        path = member_heartbeat(config.HEARTBEAT_FILE, member)
        age = heartbeat_age(path, now)
        if age > max_age:
            stale.append(f"{path} age {age:.0f}s")
    if not stale:
        return 0
    print(f"alert worker heartbeat stale (> {max_age:.0f}s): {', '.join(stale)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
