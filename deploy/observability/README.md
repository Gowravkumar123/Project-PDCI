# Observability & durable infra

Makes the cluster production-grade and visible: **PostgreSQL + Redis** for
durable/shared state and **Prometheus + Grafana** for metrics and dashboards.
No extra hardware — it all runs on the controller host (or any one box).

## 1. Start the stack

```bash
docker compose -f deploy/observability/docker-compose.yml up -d
```

This starts PostgreSQL (`:5432`), Redis (`:6379`), Prometheus (`:9090`) and
Grafana (`:3000`, login `admin` / `admin`).

## 2. Point the controller at Postgres + Redis

Set these before launching the controller (in `.env` or the environment):

```bash
PDCI_DATABASE_URL=postgresql+psycopg://pdci:pdci-secret@localhost:5432/pdci
PDCI_REDIS_URL=redis://localhost:6379/0
PDCI_HOST=0.0.0.0
PDCI_AUTH_TOKEN=<your admin token>
PDCI_METRICS_PUBLIC=false        # Prometheus uses the admin token (see below)
```

Install the Postgres driver once: `pip install "pdci[postgres]"` (or
`pip install psycopg[binary]`), then run the controller normally:

```bash
python -m pdci.controller.main
```

Durable state now lives in Postgres (survives restarts), and pause/resume
directives go through Redis, so they work even if you scale the API to several
processes.

> **Scheduler placement:** run the placement + reaper loops in exactly one
> process. If you serve the API with `uvicorn --workers N`, keep `PDCI_RUN_SCHEDULER=true`
> on a single dedicated controller process and set `PDCI_RUN_SCHEDULER=false` on
> the others. `GET /healthz` shows `scheduler` and `directives_backend`.

## 3. Let Prometheus scrape the controller

`/api/v1/metrics` needs the admin token by default. Edit
[`prometheus.yml`](prometheus.yml) and replace `REPLACE_WITH_PDCI_AUTH_TOKEN`
with your `PDCI_AUTH_TOKEN`, then restart Prometheus:

```bash
docker compose -f deploy/observability/docker-compose.yml restart prometheus
```

(Or set `PDCI_METRICS_PUBLIC=true` on a trusted network and delete the
`authorization:` block.)

Check the target is **UP** at <http://localhost:9090/targets>.

## 4. Open Grafana

<http://localhost:3000> → the **PDCI Cluster** dashboard is auto-provisioned
(folder *PDCI*). Panels: nodes online, tasks running, cores/RAM available, tasks
by state, throughput, and per-node CPU% / RAM.

## Metrics exposed

| Metric | Type | Meaning |
|---|---|---|
| `pdci_nodes_total` / `pdci_nodes_online` | gauge | registered / currently-online nodes |
| `pdci_cluster_cpu_cores_available` / `pdci_cluster_ram_mb_available` | gauge | schedulable capacity right now |
| `pdci_tasks{state="..."}` | gauge | task count per state |
| `pdci_tasks_submitted_total` / `_claimed_total` / `_succeeded_total` / `_failed_total` / `_retried_total` | counter | lifecycle counters |
| `pdci_login_failures_total`, `pdci_nodes_revoked_total` | counter | security events |
| `pdci_node_cpu_percent{node}` / `pdci_node_available_ram_mb{node}` | gauge | per-node telemetry |

Finer-grained history (per heartbeat) is also queryable from the API:
`GET /api/v1/nodes/{id}/history?minutes=60`, pruned after
`PDCI_HISTORY_RETENTION_HOURS` (default 72h).
