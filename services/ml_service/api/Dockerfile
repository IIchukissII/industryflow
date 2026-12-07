# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

FROM python:3.14-slim

LABEL maintainer="IndustryFlow Team"
LABEL service="ml-service-api"

# Set working directory
WORKDIR /app

# SECURITY_REFRESH is a cache epoch the workflow advances daily (.github/workflows/images.yml). The
# compiler this image builds wheels with brings the system's kernel headers and libraries, which go
# CRITICAL between base-image releases; pip and its vendored certifi come from the base image, and
# the pins below are direct only. Each is taken fresh only when its layer re-runs, and the persistent
# build cache replays a layer verbatim, so this first RUN moves the cache key of every layer after
# it: a security release of a system package, pip or a transitive dependency lands within a day.
ARG SECURITY_REFRESH=unset
RUN echo "security refresh: ${SECURITY_REFRESH}" && \
    apt-get update && \
    apt-get upgrade -y && \
    apt-get install -y \
        gcc \
        g++ && \
    rm -rf /var/lib/apt/lists/* && \
    pip install --no-cache-dir --upgrade pip


# Copy requirements and install dependencies
COPY api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The platform's shared tenant-naming and window contract (libs/industryflow_contracts; ADR-0003
# dec 5-7, ADR-0006 dec 7), supplied as the named build context `contracts`.
COPY --from=contracts . /tmp/industryflow-contracts
RUN pip install --no-cache-dir /tmp/industryflow-contracts && rm -rf /tmp/industryflow-contracts

# Copy API application code
COPY api/ .

# Create models directory, owned by the non-root runtime user (models are written at runtime).
RUN mkdir -p /app/models \
 && useradd -u 10001 -r -s /usr/sbin/nologin appuser \
 && chown -R 10001:10001 /app/models \
 && mkdir -p /tmp/prometheus-multiproc && chown 10001:10001 /tmp/prometheus-multiproc
USER 10001

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app

# Expose port
EXPOSE 8002

# Run with uvicorn. ML_SERVICE_WORKERS, the worker count, is the deployment's (ADR-0050 dec 9): the image
# sets none. Worker count x the DB pool size (max 4) must stay within the DB role's connection limit
# (ml_service_user = 20; tests/config_guards/test_ml_service_connection_budget.py).
# Request metrics from every uvicorn worker, aggregated at /metrics: without a shared directory
# each scrape reads one worker's counters. Emptied at start so a restart drops stale files; also
# created above, so importing the app outside this CMD (smoke tests) finds it.
ENV PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus-multiproc
# The commit this image is built from, reported as industryflow_build_info (ADR-0016 dec 8). Last, so
# a new commit rebuilds no earlier layer.
ARG INDUSTRYFLOW_REVISION=unknown
ENV INDUSTRYFLOW_REVISION=${INDUSTRYFLOW_REVISION}
CMD ["sh", "-c", "rm -rf \"$PROMETHEUS_MULTIPROC_DIR\" && mkdir -p \"$PROMETHEUS_MULTIPROC_DIR\" && exec uvicorn main:app --lifespan on --host 0.0.0.0 --port 8002 --workers \"${ML_SERVICE_WORKERS:?the deployment derives it: scripts/host-memory.py, ADR-0050 dec 9}\""]
