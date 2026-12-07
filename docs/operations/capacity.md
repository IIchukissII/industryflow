<!--
SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
SPDX-License-Identifier: CC-BY-SA-4.0
-->

# Capacity

Measured ingest capacity and memory need of the Compose stack on one host, how to reproduce them, and how to raise capacity.

## Measured on one node: 8 GB RAM, 4 cores

Single-node deployment: the whole platform runs on the host during the test, with the default
performance settings (ADR-0009 dec 6).

| Running on the node | Containers |
|---|---|
| Ingest path | `ingestion-edge`, `ingestion-service`, `kafka`, `zookeeper` |
| Stream processing | `spark-master`, `spark-worker`, `spark-streaming`, `spark-aggregations` (the 2026-10-18 run; local mode since #743) |
| Storage | `timescaledb`, `minio`, `redis` |
| Platform | `frontend`, `api-gateway`, `alert-service-detector`, `ml-service-api`, `mlflow` |
| Notebooks profile | `notebook-hub`, `notebook-sso`, `notebook-sql-proxy`, `notebook-tracking-gateway`, `notebook-cold-broker` |
| Monitoring | `prometheus`, `grafana`, `loki`, `promtail`, `cadvisor`, `node-exporter`, `kafka-exporter`, `postgres-exporter`, `redis-exporter` |
| Other workload | 3 containers unrelated to the platform |

Load: one reading per request through the mTLS edge, one tenant, 11 sensors.

| Rate (readings/s) | Duration | Errors | Ingest p95 | Landed | Host CPU | Verdict |
|---|---|---|---|---|---|---|
| 350 | 120 s | 0 | 31 ms | all | 75% | Pass |
| 500 | 120 s | 0 | 35 ms | all | 82% | Pass |
| 500 | 56 min | 0 | 33–176 ms per minute; 3 minutes 0.6–5.4 s | all | 82% | Pass on errors and landed |
| 750 | 120 s | 0 | 165 ms | all | 95% | Pass |
| 1 000 (offered) | 120 s | 0 | 6.4 s | all | 97% | 876/s achieved |

| Pass criterion | Value |
|---|---|
| Errors | 0 non-2xx |
| Landed | every accepted reading in `sensor_measurements` |
| Ingest p95 | < 500 ms at the device |
| Containers | no restart, no out-of-memory kill |

**Sustained capacity of one node: 500 readings/s (56-minute soak); 750 readings/s passes for 120 s.
Ceiling: about 875 readings/s, bound by CPU.**

| Rate | Equivalent |
|---|---|
| 500 readings/s | 1.8 million per hour, 43.2 million per day |
| 500 sensors | at 1 Hz |
| 5 000 sensors | at 0.1 Hz |

## Where the CPU goes at 750 readings/s

| Container | Cores |
|---|---|
| `ingestion-service` | 0.89 |
| `alert-service-detector` | 0.65 |
| `spark-worker` (executors) | 0.62 |
| `ingestion-edge` (TLS) | 0.24 |
| `timescaledb`, `kafka`, `spark-streaming`, `spark-aggregations`, `minio` | 0.12–0.13 each |

Spark runs at a lower CPU weight than the ingest path (`SPARK_CPU_SHARES`, written by `scripts/host-memory.py`
from the performance model). Under contention the ingest
path keeps its latency, and Kafka holds what Spark has not processed yet.

## Memory

The platform's need, the source of `deploy/host-memory.toml` (manual: Getting started, Resource budget).
Measured 2026-11-29 on the 8 GB node (7 765 MiB, 8 191 MiB swap) in six runs by the steps
[below](#measure-the-need), every container under a 4 GiB memory limit and an 8 GiB memory-and-swap limit,
so what is measured is the need and not a limit. Every container's untouched pages were reclaimed once
before the windows, so a page counts as resident only when a window uses it. Each service's need is its
highest resident and cold part over the runs measured with its current software and
[processes](#a-services-processes): runs 7–9 for `api-gateway`, `ingestion-service` and `ml-service-api`,
runs 1–3 and 7–9 for every other service.

| Window | Load | Device p95 | Errors |
|---|---|---|---|
| Rest | none, 5 min | | |
| 500/s | 4 × 125/s, 290 s | 6.3–7.4 s, while the ingest path brings its pages back from swap; 413–463/s achieved | 2–7% refused by the tenant's own cap (429) |
| Journeys | each profile's [session journey](#a-notebook-session), then `scripts/box-e2e.sh` (40 passed in each run), 250/s beside them, 20–22 min | 26–54 ms per 290 s; with one ingest process 75–242 ms during the authoring journey, and 1–5 s in run 9's last 10 s, while the measurement's full collections ran in both Spark jobs | refused by the tenant's own cap; connections cut when the generator stopped |
| Start | every service recreated, sampled each second, 5 min | | |

The platform's limits hold 6 365 MiB of memory and 10 004 MiB of memory and swap, with the headroom, the
margins and the probes; with the reserve (759 MiB) and one authoring session's guarantee (627 MiB) the
8 GB node keeps 14 MiB, so it holds its floor (ADR-0050 dec 6), and the notebook pool is 641 MiB, one
session. Every service's resident and cold need, the sessions, the reserve and the probe are recorded in
`deploy/host-memory.toml`, each with its measurement; this page holds how they are measured.

| Part | Counted from cgroup v2 | Must sit in |
|---|---|---|
| Resident | peak of `anon` + `shmem` + `kernel` + `file_mapped` beyond `shmem` over the windows after the reclaim | Memory |
| Cold | peak of resident + `memory.swap.current` over the windows and the start, less the resident peak | Swap |

Without the reclaim, a host with memory to spare leaves untouched pages in place, and they read as
resident. A start touches every page once and is over in seconds: its peak counts toward what a service
may hold (memory and swap), not toward what it keeps in memory. Sampled every 10 s, a start's peak is
missed: the start is sampled each second.

The journeys decide most services' need: `ml-service-api` (training and inference), `timescaledb`,
`notebook-hub`, `mlflow`, `ops-agent` and `prometheus` grow on them, not with the rate. Outside the
containers: Docker, containerd and the kernel's memory outside every cgroup, and the backup as the one-shot
job beside the platform.

| Change since 2026-11-28 | Resident | Cold |
|---|---|---|
| Spark images with the AWS SDK bundle trimmed to the S3 client and its runtime; both jobs on the serial collector, the heap at Spark's least ([heaps](#the-jvms-heaps)) | `spark-streaming` −6, `spark-aggregations` −58 | −124, −72 |
| Grafana without the data source plugins it does not provision | −191 | −20 |
| One process each in `api-gateway`, `ingestion-service`, `ml-service-api` ([processes](#a-services-processes)) | −28, −55, −202 | −105, −52, −117 |

A healthcheck runs in its container every interval, too briefly for the sampler, so each is measured on
its own and added to its service's limits. A Python probe is one interpreter, measured as `docker exec
<container> python -c "import resource, urllib.request; print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
// 1024)"` (MiB). Any other probe is the sum of its processes' peaks (`VmHWM` of each, the probe run 60 times
in its container), as `probe_mib`:

| Probe | Services | MiB |
|---|---|---|
| bash ApiVersions request, `od` | `kafka` | 10 |
| `nc` | `zookeeper` | 8 |
| `sh`, `pg_isready` | `timescaledb` | 7 |
| `sh`, the device CA's check, `openssl` | `device-crl-refresh` | 7 |
| bash `/dev/tcp` | `minio` | 4 |
| `redis-cli` | `redis`, `quota-redis` | 3 |
| bash `/dev/tcp` | `notebook-hub`, `notebook-sql-proxy`, `notebook-tracking-gateway`, `notebook-cold-broker` | 3 |
| `sh`, `wget` | `grafana`, `frontend`, `cadvisor`; `wget` alone, `notebook-sso` | 2 |
| `wget` | `prometheus`, `alertmanager` | 1 |

A service without a healthcheck is a Prometheus target, watched by `IndustryFlowTargetDown`. On a cluster a kubelet's
HTTP or TCP probe runs nothing in the container; an exec probe does, and its part is in the workload's request
and limit (`[chart] python_probes`, `exec_probes`). No probe starts a
JVM: `kafka-topics` cost the broker 70 MiB and about 2 s of a processor every 30 s; `kafka`'s need above was
measured with it.

### The JVMs' heaps

A JVM's heap is its live set times the collector's headroom (`deploy/host-memory.toml`, `heap_headroom`),
at least the software's floor; its resident and cold need hold for that heap only (`measured_heap_mib`).
The live set is the total of `jcmd <pid> GC.class_histogram` (a full collection first) at the end of the
reference load, the highest over the runs. Like any collector, the serial one grows the heap to `-Xmx`
before a full collection, so a Spark job's resident part counts the heap it had not yet committed at the
end of the journeys (its `-Xmx` less `jcmd <pid> GC.heap_info`'s generations). Spark refuses a usable heap
under 1.5 × its 300 MiB reserve, and the serial collector's usable heap is `-Xmx` less one survivor space:
Spark's least `-Xmx` is 466 MiB. The two Spark images run with two malloc arenas (`MALLOC_ARENA_MAX`).

| Service | Live set | Heap | Resident | Cold | Measured |
|---|---|---|---|---|---|
| zookeeper | 9 MiB | 64 MiB (floor) | 34 MiB | 72 MiB | heap 2026-11-28, need 2026-11-29 |
| kafka | 151 MiB | 377 MiB | 507 MiB | 389 MiB | heap 2026-11-28, need 2026-11-29 |
| spark-streaming | 106 MiB | 466 MiB (Spark's floor) | 1 076 MiB | 356 MiB | 2026-11-29 |
| spark-aggregations | 156 MiB | 466 MiB (Spark's floor) | 1 011 MiB | 391 MiB | 2026-11-29 |

Spark's resident need beyond its heap is its classes (metaspace about 210 MiB), compiled code and threads.

### A service's processes

A service that runs its work in processes of its software (`mlflow`, `api-gateway`, `ingestion-service`,
`ml-service-api`) runs as many as its measured processor time fills with the headroom, at least one
(ADR-0050 dec 9): the time at the reference rate, scaled to the deployment's ingest capacity, or its
highest minute on the journeys, whichever is larger. Each process holds its own copy of the software, so
the need holds for the count it was measured with (`measured_processes`). Processor time is cAdvisor's
`container_cpu_usage_seconds_total` in the platform's Prometheus: its rate over the 500/s window, and the
highest 1-minute rate over the journeys, each the highest over the runs.

| Service | At 500/s | Highest minute on the journeys | Processes |
|---|---|---|---|
| `ingestion-service` | 0.72 | 0.60 | 1 |
| `api-gateway` | 0.02 | 0.27 | 1 |
| `ml-service-api` | 0.01 | 0.16 | 1 |
| `mlflow` | 0.01 | 0.04 | 1 |

`ml-service-api`'s database pool is per process: processes × the pool's 4 connections stay within its
role's 10. No capacity above the reference rate is derived (ADR-0050 Deferred), so a host with more
processors keeps these counts until a higher rate is measured.

### Measure the need

Three runs at least, each from a start; each part's highest over the runs is the need.

| Step | Command |
|---|---|
| Loose limits (keeps the heaps and the processes) | `python3 scripts/host-memory.py`, then in the block set every `*_MEM_LIMIT` to `4096m`, every `*_MEMSWAP_LIMIT` to `8192m` (a memory-and-swap limit equal to the memory limit allows no swap: the cold pages stay in memory and the host thrashes) and `NOTEBOOK_MEMORY_SHARE_MIB` to one that admits the journeys' sessions; `docker compose up -d` with every running part in `COMPOSE_PROFILES` (`notebooks,ops-agent`); check each container's `HostConfig.Memory` and `HostConfig.MemorySwap` |
| Start | a sampler at 1 s (`bash tests/performance/sample_memory.sh <log> 1 &`), then `up -d --force-recreate` of every long-running service; 5 min |
| Start the sampler (Docker host) | `bash tests/performance/sample_memory.sh /tmp/memory.log &` |
| Reclaim | as root, for every container: `echo 8G > /sys/fs/cgroup/system.slice/docker-<id>.scope/memory.reclaim` (an I/O error means it reclaimed less than asked); the windows start after it |
| Windows | rest 5 min; the reference rate for 5 min ([reproduce](#reproduce)); each profile's [session journey](#a-notebook-session), its sessions stopped and its users deleted, then `scripts/box-e2e.sh` on a clean checkout of the measured commit, with 250/s beside them (sessions left running take the share the suite's own need) |
| Live sets and heaps | after the reference rate and after the journeys, in each JVM: `jcmd 1 GC.class_histogram` (its total) and `jcmd 1 GC.heap_info` (its generations' committed total) |
| Processor time | in Prometheus, `sum by (name) (rate(container_cpu_usage_seconds_total{name=~"industryflow-.*"}[<500/s window>]))` at the window's end, and `max_over_time((sum by (name) (rate(container_cpu_usage_seconds_total[1m])))[<journeys>:15s])` at theirs |
| The need's lines | `python3 tests/performance/memory_need.py <logs joined> <start>:<end> … --start <start>:<end> --readings-per-second <rate> --host-mib <MemTotal MiB>` |
| Restore | `python3 scripts/host-memory.py`; the same `up -d` |

### A notebook session

A session's need is measured per profile on the reference journey (ADR-0050 dec 5), with the platform
under loose limits and the hub given a pool that admits it. Its resident part times the headroom is what
the notebook pool guarantees a session of the profile; it has no size, and may grow into the pool.

| Profile | Reference journey | Resident | Cold |
|---|---|---|---|
| Authoring | JupyterLab opened; `clients/python/examples/getting-started.ipynb` over a week of the tenant's readings in a kernel that stays alive; then the features, the fit and a summary of the frame again | 570 MiB | 1 077 MiB |
| Analytics | the reports page opened, and again after the reclaim | 51 MiB | 112 MiB |

Measured 2026-11-26 on the 8 GB node, three runs; the table holds each part's highest. The authoring need
follows the week's rows: 350 MiB resident over 1.6 million rows, 450 in a second run, 570 over
3.1 million. The first load peaks at 1 647 MiB over 3.1 million rows: like a start, it counts toward what
the session may hold, not toward what it keeps in memory.

| Step | Command |
|---|---|
| Sampler at 1 s (Docker host) | `bash tests/performance/sample_memory.sh /tmp/session.log 1 &` |
| Start each profile's session | sign in as an engineer and as an observer, open notebooks |
| Loose limits for the session | `docker update --memory 3000m --memory-swap 6000m <session container>` |
| The journey (authoring) | `docker cp` the notebook and `tests/performance/notebook_session.py` into the container; `docker exec -d <container> python /tmp/notebook_session.py /tmp/getting-started.ipynb`; wait for `notebook-done` |
| Idle, then reclaim | 2 min; as root, `echo 3G > /sys/fs/cgroup/system.slice/docker-<id>.scope/memory.reclaim` for each session (an I/O error means it reclaimed less than asked); note the second |
| Use | `docker exec <container> touch /tmp/use-now`; open the reports page again; 1 min |
| The session's lines | `python3 tests/performance/session_need.py /tmp/session.log --container <container> --profile <profile> --reclaimed <second>` |

## Raising capacity

| Option | Effect |
|---|---|
| More cores on the host | Raises the CPU ceiling; the ingest path and Spark scale with cores |
| More memory | The platform needs 7 124 MiB of memory with the reserve; what a host has beyond it is the notebook pool ([memory](#memory)), which a session needs 627 MiB of (authoring) or 67 (analytics) to start: the 8 GB node 641 MiB, a 9 GB host about 2.2 GB, a 12 GB host about 5.2 GB. A session may grow into the whole pool, so a larger host gives the sessions more room and room for more of them. With enough swap, the platform's own need does not grow with the host |
| Kubernetes (ADR-0009) | Ingestion, edge and Spark scale out (ADR-0009) |

## Reproduce

Tools in `tests/performance/`. Run the generator on a separate machine, on a wired network; on the Docker
host run only the sampler.

| Tool | Runs on | Needs |
|---|---|---|
| `loadgen.py` | Load machine | Python 3, `httpx`, `pip install ./libs/industryflow_contracts`, a device certificate and the edge's CA |
| `sample_host.sh` | Docker host | cgroup v2, Docker's systemd cgroup driver |
| `analyze.py` | Anywhere | Python 3, the sampler's log |

| Step | Command |
|---|---|
| Device certificate | `scripts/device-ca.sh issue …` (ADR-0007) |
| Sensor map | JSON object `name -> sensor UUID` of sensors of an equipment provisioned for the test, in the device's tenant; never a tenant's own sensors, whose charts and data the run's readings would join |
| Start the sampler (Docker host) | `bash tests/performance/sample_host.sh /tmp/sample.log &` |
| Load, as many processes as keep the run valid | `python3 tests/performance/loadgen.py --url https://<host>:8443/ingest --cert <crt> --key <key> --ca <edge-ca.crt> --sensor-map <map.json> --equipment-id <uuid> --site-id <site> --rate 60 --duration 120 --run-start <now, ISO with offset> --csv out-K.csv --workers N --worker K` (K = 0..N-1; N × 60 readings/s); latency is from each request's scheduled time, a wait for a place in flight included (`waited`); a process whose own lag (its loop's lateness against the schedule) at its 99th percentile passes `--max-lag-ms` (50) measured itself: its summary says `valid: false` and it exits 3, and the run is repeated with more processes |
| Count landed rows | `SELECT count(*) FROM "<tenant-schema>".sensor_measurements WHERE sensor_id IN (<the sensor map's UUIDs>) AND time >= '<run-start>' AND time < '<run-start>'::timestamptz + '<sent × step_us> microseconds'::interval` (`sent` summed over the workers, each sending the same count; `step_us` from the summary) |
| Stop the sampler | `kill %1` in the sampler's shell |
| Summarize host and containers | `python3 tests/performance/analyze.py /tmp/sample.log <start-epoch> <end-epoch>` |

Reading `n` is stamped `--run-start` plus `n` steps of 1 / (rate × workers) seconds: the run's readings
span its duration as a device's would, and the landed count for any prefix of a run is exact. Server-side latency is `http_request_duration_seconds{handler="/ingest"}` in Prometheus.

Symptoms, causes and fixes of a load run are rows of the infrastructure agent's runbook data,
`services/ops_agent/runbook.toml`, following ADR-0009 dec 6.
