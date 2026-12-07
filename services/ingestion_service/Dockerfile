# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

FROM python:3.14-slim

WORKDIR /app

# SECURITY_REFRESH is a cache epoch the workflow advances daily (.github/workflows/images.yml). pip
# and its vendored certifi come from the base image, and the pins below are direct only, so pip and
# each transitive dependency are taken fresh — but only when the layer re-runs, and the persistent
# build cache replays it verbatim. This RUN moves the cache key of every layer after it, so a security
# release of pip or a transitive dependency lands within a day.
ARG SECURITY_REFRESH=unset
RUN echo "security refresh: ${SECURITY_REFRESH}" && pip install --no-cache-dir --upgrade pip

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The platform's shared tenant-naming and window contract (libs/industryflow_contracts; ADR-0003
# dec 5-7, ADR-0006 dec 7), supplied as the named build context `contracts`.
COPY --from=contracts . /tmp/industryflow-contracts
RUN pip install --no-cache-dir /tmp/industryflow-contracts && rm -rf /tmp/industryflow-contracts

# Copy application code
COPY config.py .
COPY dependencies.py .
COPY schemas.py .
COPY kafka_producer.py .
COPY tenant_status.py .
COPY quota.py .
COPY admission.py .
COPY main.py .

# Set Python path
ENV PYTHONPATH=/app

# Run as a non-root user (uid 10001).
RUN useradd -u 10001 -r -s /usr/sbin/nologin appuser \
 && mkdir -p /tmp/prometheus-multiproc && chown 10001:10001 /tmp/prometheus-multiproc
USER 10001

# Request metrics from every uvicorn worker, aggregated at /metrics: without a shared directory
# each scrape reads one worker's counters. Emptied at start so a restart drops stale files; also
# created above, so importing the app outside this CMD (smoke tests) finds it.
ENV PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus-multiproc
# INGESTION_WORKERS, the uvicorn worker count, is the deployment's (ADR-0050 dec 9): the image sets none.
# No access log: it is a line per reading through the service and the log pipeline, and request counts,
# statuses and latency are the /metrics histogram. Errors are still logged.
# The commit this image is built from, reported as industryflow_build_info (ADR-0016 dec 8). Last, so
# a new commit rebuilds no earlier layer.
ARG INDUSTRYFLOW_REVISION=unknown
ENV INDUSTRYFLOW_REVISION=${INDUSTRYFLOW_REVISION}
CMD ["sh", "-c", "rm -rf \"$PROMETHEUS_MULTIPROC_DIR\" && mkdir -p \"$PROMETHEUS_MULTIPROC_DIR\" && exec uvicorn main:app --lifespan on --host 0.0.0.0 --port 8003 --workers \"${INGESTION_WORKERS:?the deployment derives it: scripts/host-memory.py, ADR-0050 dec 9}\" --no-access-log"]
