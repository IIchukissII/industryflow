#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Deploys a commit on the long-lived environment by upgrade (ADR-0026 dec 8), from its own checkout:
#
#   scripts/box-deploy.sh [ref]          default origin/main
#
# The checkout moved to the ref, every image built from it, a backup taken with the new backup image
# right before the schema sequence is applied (the runner refuses an upgrade without one, ADR-0032
# dec 7), and the stack recreated where it changed. On success it writes .box-deployed: the commit
# now running and the one it was upgraded from, which scripts/box-e2e.sh and scripts/box-validate.sh
# read. Refuses a checkout with local changes: what runs must be the commit it names.
#
# A full build needs room: one that fills the disk crash-loops the broker. Below BOX_MIN_FREE_GB
# (default 20) free on Docker's disk it prunes all build cache and dangling images, and refuses if
# that is still not enough, before the checkout moves.
#
# The optional running parts (the notebook hub, the infrastructure agent) are built and run when
# COMPOSE_PROFILES names their profiles (.env.example). A single-file mount keeps the file the
# checkout replaced until its container is recreated, so every running service that mounts a file the
# deploy changed is recreated (scripts/compose_file_mounts.py); the monitoring stack is recreated last
# whatever changed, since it also reads directories of rules and dashboards.
#
# An upgrade whose detector runs more group members than the readings topic has partitions raises them
# drained (ADR-0005 dec 8): ingest paused, the job waits until every reader has handled what the topic
# holds, raises, and ingest starts again with the stack.
#
# A failure never leaves the stream engines or ingest stopped: they are started again on any exit.
set -euo pipefail
SPARK=(spark-streaming spark-aggregations)
INGEST=(ingestion-service ingestion-edge)
spark_down=0
ingest_down=0
restore() {
    if [ "$spark_down" = 1 ]; then
        echo "box-deploy: failed; starting the stream engines again" >&2
        docker compose start "${SPARK[@]}" || true
    fi
    if [ "$ingest_down" = 1 ]; then
        echo "box-deploy: failed; starting ingest again" >&2
        docker compose start "${INGEST[@]}" || true
    fi
}
trap restore EXIT
cd "$(dirname "$0")/.."
ref="${1:-origin/main}"
min_free="${BOX_MIN_FREE_GB:-20}"

free_gb() { df -BG --output=avail "$(docker info -f '{{.DockerRootDir}}')" | tail -1 | tr -dc '0-9'; }

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "box-deploy: the checkout has local changes; refusing" >&2; exit 1
fi
from="$(sed -n 's/^deployed=//p' .box-deployed 2>/dev/null || true)"

echo "== disk"
docker builder prune -f >/dev/null
if [ "$(free_gb)" -lt "$min_free" ]; then
    echo "box-deploy: $(free_gb) GB free, below ${min_free} GB; pruning all build cache and dangling images"
    docker builder prune -af >/dev/null
    docker image prune -f >/dev/null
fi
if [ "$(free_gb)" -lt "$min_free" ]; then
    echo "box-deploy: $(free_gb) GB free after pruning, below ${min_free} GB; refusing" >&2; exit 1
fi
echo "$(free_gb) GB free"

echo "== checkout $ref"
git fetch -q origin
git checkout -q --detach "$ref"
sha="$(git rev-parse HEAD)"
# The rest is the deployed commit's own procedure. Bash keeps reading the file it started from, which
# the checkout has just replaced, so the version being deployed takes over from here.
if [ "${BOX_DEPLOY_SHA:-}" != "$sha" ]; then
    BOX_DEPLOY_SHA="$sha" exec scripts/box-deploy.sh "$sha"
fi
git log --oneline -1
echo "== running parts"
# The deployment's own: COMPOSE_PROFILES, from the environment or else .env, as Compose reads it, and
# refused when it names a profile no long-running service has (a job's). The jobs' images are built
# whatever runs: the upgrade takes its own backup, and cron runs the others.
# A refusal stops the deploy: an assignment carries the script's exit status, a process
# substitution would not.
named="$(python3 scripts/host-memory.py --profiles)"
running=()
[ -z "$named" ] || mapfile -t running <<< "$named"
UP_PROFILES=()
for p in "${running[@]}"; do UP_PROFILES+=(--profile "$p"); done
PROFILES=(--profile tenant-delete --profile backup --profile cold-export --profile tenant-usage "${UP_PROFILES[@]}")
echo "${running[*]:-none}"
echo "== memory budget"
# Every limit and heap, and the notebook share, derived from this host (ADR-0050).
python3 scripts/host-memory.py
echo "== build"
# The commit each image reports as its revision (ADR-0016 dec 8).
export INDUSTRYFLOW_REVISION="$sha"
# The stream engines stop before the backup and the schema sequence (ADR-0034 dec 11), which also
# frees the build's memory on a small host, and start again below.
spark_down=1
docker compose stop "${SPARK[@]}"
docker compose "${PROFILES[@]}" build
echo "== backup"
docker compose --profile backup run --rm --no-deps db-backup
echo "== schema"
docker compose up --no-deps --exit-code-from db-migrate db-migrate
echo "== partitions"
# The readings topic's partitions for the new count of the detector's members (ADR-0005 dec 8): a raise
# waits, ingest paused, for every reader to drain it; the running detector keeps consuming meanwhile.
due="$(docker compose run -T --rm --no-deps topic-partitions python topic_partitions.py --due)"
echo "$due"
if [ "$due" = raise ]; then
    ingest_down=1
    docker compose stop "${INGEST[@]}"
    docker compose run -T --rm --no-deps topic-partitions
fi
echo "== up"
# --remove-orphans: a service the checkout no longer defines stops with the upgrade, not after it.
docker compose "${UP_PROFILES[@]}" up -d --remove-orphans
# The edges cache their upstreams' addresses: the device edge is recreated, the web edge reloaded.
docker compose up -d --no-deps --force-recreate ingestion-edge
docker compose exec -T frontend nginx -s reload
docker compose start "${SPARK[@]}"
spark_down=0
ingest_down=0
echo "== single-file configs"
# A service that mounts a file this deploy changed still holds the replaced file: recreate it.
changed="$(mktemp)"
if [ -n "$from" ]; then git diff --name-only "$from" "$sha" > "$changed"; else git ls-files > "$changed"; fi
mapfile -t stale < <(docker compose "${UP_PROFILES[@]}" config --format json \
    | python3 scripts/compose_file_mounts.py "$PWD" "$changed" \
    | grep -Fx -f <(docker compose "${UP_PROFILES[@]}" ps --services --status running) || true)
rm -f "$changed"
if [ "${#stale[@]}" -gt 0 ]; then
    echo "recreating ${stale[*]}"
    docker compose "${UP_PROFILES[@]}" up -d --no-deps --force-recreate "${stale[@]}"
fi
echo "== monitoring config"
docker compose up -d --no-deps --force-recreate prometheus alertmanager grafana
printf 'deployed=%s\nfrom=%s\nat=%s\n' "$sha" "${from:-}" "$(date -u +%FT%TZ)" > .box-deployed
echo "box-deploy $sha"
