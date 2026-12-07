# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

FROM python:3.14-slim

WORKDIR /app

# Copy requirements from parent directory
COPY requirements.txt .

# SECURITY_REFRESH is a cache epoch the workflow advances daily (.github/workflows/images.yml). pip
# and its vendored certifi come from the base image, and the pins below are direct only, so pip and
# each transitive dependency are taken fresh — but only when the layer re-runs, and the persistent
# build cache replays it verbatim. This RUN moves the cache key of every layer after it, so a security
# release of pip or a transitive dependency lands within a day.
ARG SECURITY_REFRESH=unset
RUN echo "security refresh: ${SECURITY_REFRESH}" && pip install --no-cache-dir --upgrade pip

# Python dependencies, from wheels only: the image holds no compiler or headers, so a dependency that would
# need building fails the build here rather than pulling a toolchain into the runtime image.
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt

# The platform's shared tenant-naming and window contract (libs/industryflow_contracts; ADR-0003
# dec 5-7, ADR-0006 dec 7), supplied as the named build context `contracts`.
COPY --from=contracts . /tmp/industryflow-contracts
RUN pip install --no-cache-dir /tmp/industryflow-contracts && rm -rf /tmp/industryflow-contracts

# Copy shared config from parent
COPY config.py .

# Copy worker code
COPY worker/ .

# Run as a non-root user (uid 10001).
RUN useradd -u 10001 -r -s /usr/sbin/nologin appuser
USER 10001

# The commit this image is built from, reported as industryflow_build_info (ADR-0016 dec 8). Last, so
# a new commit rebuilds no earlier layer.
ARG INDUSTRYFLOW_REVISION=unknown
ENV INDUSTRYFLOW_REVISION=${INDUSTRYFLOW_REVISION}
# The worker serves that series alone on this port (build_info.serve); nothing else listens.
EXPOSE 9108

# Run alert detection service
CMD ["python", "main.py"]
