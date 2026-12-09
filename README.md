# PDCI — Personal Distributed Computing Infrastructure

A cross-platform resource pool that turns the Windows and Linux computers you
already own into a small private compute cluster. A central **controller**
discovers machines, measures their resources, schedules typed jobs onto suitable
**workers**, collects results, and recovers from worker failures — without
pretending the machines are one physical computer.

This repository implements the foundation described in the architecture
blueprint: **roadmap phases 1–3 plus the proof-of-concept** (discovery,
resource-aware scheduling, remote Python execution, a live dashboard, and
failure recovery). See [What's built vs. out of scope](#whats-built-vs-out-of-scope).

> The system runs a *process* on the remote machine that uses that machine's own
> CPU and RAM. It does **not** merge separate laptops' RAM into one address
> space. That is the practical, reliable model (blueprint §1).

---

## Contents

- [Architecture](#architecture)
- [Quickstart (single machine)](#quickstart-single-machine)
- [Multi-machine / LAN setup](#multi-machine--lan-setup)
- [Deploy & install on other machines](#deploy--install-on-other-machines)
- [Interacting: dashboard & CLI](#interacting-dashboard--cli)
- [Security & privacy model](#security--privacy-model)
- [Configuration](#configuration)
- [Scheduling](#scheduling)
- [Task handlers](#task-handlers)
- [Reliability & failure recovery](#reliability--failure-recovery)
- [API surface](#api-surface)
- [Proof-of-concept demo](#proof-of-concept-demo)
- [Testing](#testing)
- [What's built vs. out of scope](#whats-built-vs-out-of-scope)
- [Project layout](#project-layout)

---

## Architecture

Two planes, kept separate so a worker failure never takes down cluster
management (blueprint §3):

```
          ┌─────────────────────────── Control plane ───────────────────────────┐
          │  FastAPI controller                                                  │
 client/  │   • node registry          • two-stage scheduler (eligibility+score) │
 demo  ───▶   • telemetry ingestion     • atomic reservations                    │
 dashboard│   • task lifecycle & audit  • stale-worker reaper / task recovery    │
          │   • SQLite (default) or PostgreSQL · bearer-token auth               │
          └───────────────▲───────────────────────────────┬─────────────────────┘
                          │ register / heartbeat / results │ pull reserved tasks
          ┌───────────────┴───────────────────────────────▼─────────────────────┐
          │  Worker agent(s)  — execution plane                                  │
          │   • psutil / NVML telemetry   • owner-protection modes               │
          │   • typed task handlers run in a ProcessPoolExecutor (real cores)    │
          │   • filesystem sandbox for file-reading jobs                         │
          └──────────────────────────────────────────────────────────────────────┘
```

**Dispatch is pull-based:** the scheduler *reserves* a task onto the best node;
the worker pulls tasks reserved for it, claims them, executes, and uploads
results. This is firewall-friendly (workers only need outbound access to the
controller) and avoids exposing an inbound command port on every machine.

---

## Quickstart (single machine)

Requires **Python 3.11+**. From the project root:

```powershell
# 1. Install PDCI (gives the pdci / pdci-controller / pdci-worker commands)
python -m pip install .
#    …or for development:   python -m pip install -e ".[dev]"
#    …or deps only:         python -m pip install -r requirements.txt

# 2. Start the controller  (binds to 127.0.0.1:8080 by default)
pdci-controller                       # or:  python -m pdci.controller.main
#    Dashboard:  http://127.0.0.1:8080/        API docs: http://127.0.0.1:8080/docs

# 3. In another terminal, start a worker
pdci-worker                           # or:  python -m pdci.worker.main

# 4. Interact — submit work and watch it run, from any machine
pdci summary
pdci submit sleep --seconds 2 --count 12 --watch
```

Open the dashboard to watch nodes and tasks update every 2s, **submit tasks**,
**cancel** them, and **pause/resume** workers — all from the browser.

> **If the `pdci*` commands won't run** (e.g. a Windows Application Control policy
> blocks the generated `.exe` or a project `.venv`'s compiled DLLs), use the
> equivalent `python -m` forms shown above and `python -m pdci.cli <command>`.
> The entry points are standard and work on an unrestricted machine.

> **Note on compiled dependencies & Windows Application Control:** some machines
> block loading compiled extension DLLs (SQLAlchemy, pydantic-core, psutil) from
> a project-local `.venv`. If `import sqlalchemy` fails with *"An Application
> Control policy has blocked this file"*, install into the base interpreter
> (as above) rather than a venv, or add a venv exception to the policy.

---

## Multi-machine / LAN setup

On the controller machine:

```powershell
$env:PDCI_AUTH_TOKEN = (python -c "import secrets;print(secrets.token_urlsafe(32))")
$env:PDCI_HOST = "0.0.0.0"          # listen on the LAN
# strongly recommended: terminate TLS (see Security below)
python -m pdci.controller.main
```

On each worker machine (use the **same token**, point at the controller):

```powershell
$env:PDCI_WORKER_CONTROLLER_URL = "http://192.168.1.10:8080"
$env:PDCI_WORKER_AUTH_TOKEN     = "<the token printed above>"
python -m pdci.worker.main
```

Give the controller a DHCP reservation or stable hostname. Prefer 5/6 GHz Wi-Fi
or Ethernet for the controller/storage host. Firewall the controller port to the
LAN; **never expose it to the public internet** (blueprint §11).

---

## Deploy & install on other machines

PDCI is one Python package that provides three commands: `pdci-controller`,
`pdci-worker`, and the `pdci` client. Install it on each machine that will take
part.

**Install from the repo** (simplest):

```bash
git clone https://github.com/Gowravkumar123/Project-PDCI.git
cd Project-PDCI
python -m pip install .               # add [gpu] / [pdf] / [postgres] extras as needed
# e.g.  python -m pip install ".[gpu,pdf]"
```

**Install from a built wheel** (no toolchain needed on the target):

```bash
python -m pip install build
python -m build                       # produces dist/pdci-0.1.0-py3-none-any.whl
# copy the wheel to each machine, then:
python -m pip install pdci-0.1.0-py3-none-any.whl
```

**Configure** by copying [`deploy/.env.example`](deploy/.env.example) to `.env`
and editing it (controller URL, a strong shared token, owner limits). Both the
controller and worker read `.env` from their working directory.

**Run it as a background service** (survives logout/reboot):

- **Linux (systemd):** unit files in [`deploy/systemd/`](deploy/systemd/) —
  ```bash
  sudo cp deploy/systemd/pdci-worker.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now pdci-worker
  ```
- **Windows (Task Scheduler or NSSM):** see [`deploy/WINDOWS.md`](deploy/WINDOWS.md).
- **Cloud (Hetzner VPS):** full runbook in [`deploy/HETZNER.md`](deploy/HETZNER.md) —
  controller on the server, workers connect outbound; private Tailscale overlay
  (recommended) or public HTTPS via nginx + Let's Encrypt.

**Minimum to join a cluster from a new machine:** install PDCI, set
`PDCI_WORKER_CONTROLLER_URL` to the controller and `PDCI_WORKER_AUTH_TOKEN` to
the shared token, then run `pdci-worker`. It registers itself and appears on the
dashboard within a few seconds.

### Standalone worker executable (no Python needed)

For a laptop with no Python installed, build a single `.exe` that anyone can
double-click to join the pool. On a build machine (with Python) run:

```powershell
python -m pip install pyinstaller
./packaging/build-worker-exe.ps1          # -> dist/pdci-worker.exe
```

Hand `dist/pdci-worker.exe` to the other person. On first run it asks for the
**controller URL** and **token** once, saves them to `pdci-worker.ini` next to
the exe, and then runs as a worker (a console window shows its heartbeats). To
pre-seed it silently, drop a `pdci-worker.ini` beside the exe:

```ini
[worker]
controller_url = http://10.20.0.3:8008
auth_token = your-shared-token
mode = idle
memory_reserve_mb = 2048
allow_on_battery = false
```

Opening the dashboard in a browser only lets a machine *control* the cluster —
running this exe (or `pdci-worker`) is what makes it *contribute* compute.

> Opening it isn't "connecting a worker": the dashboard's green **connected**
> badge means the browser reached the controller, not that a worker joined.
> Watch **Nodes online** / the node's **status** for worker state.

### Running the controller with uvicorn

The controller **is** an ASGI app, so you can run it with uvicorn directly
instead of the `pdci-controller` wrapper. Two equivalent targets:

```bash
# Ready-made app instance (recommended for servers):
uvicorn pdci.asgi:app --host 0.0.0.0 --port 8080

# Or the app factory:
uvicorn pdci.controller.app:create_app --factory --host 0.0.0.0 --port 8080

# Local development with auto-reload:
uvicorn pdci.asgi:app --reload --port 8080

# With TLS (uvicorn terminates it):
uvicorn pdci.asgi:app --host 0.0.0.0 --port 8443 \
  --ssl-certfile /etc/pdci/server.crt --ssl-keyfile /etc/pdci/server.key

# Behind a reverse proxy that terminates TLS:
uvicorn pdci.asgi:app --host 127.0.0.1 --port 8080 --proxy-headers
```

Gunicorn works too: `gunicorn pdci.asgi:app -k uvicorn.workers.UvicornWorker -w 1 -b 0.0.0.0:8080`.

Three things to know when launching this way:

1. **Run a single worker process** (uvicorn's default; `-w 1` for gunicorn). The
   scheduler and stale-worker reaper run **in-process**, so multiple server
   workers would each start a scheduler and double-schedule tasks. Scale HTTP
   capacity with a reverse proxy, not with more workers.
2. **Binding and TLS come from the uvicorn flags here**, not from `PDCI_HOST` /
   `PDCI_TLS_*`. The binding-aware fail-closed check only runs via
   `pdci-controller` / `python -m pdci.controller.main`, so **set a strong
   `PDCI_AUTH_TOKEN` yourself** before exposing the port. (Everything else —
   DB, timings, scoring weights — is still read from the environment.)
3. **The worker is not a uvicorn app.** Run it as its own process
   (`pdci-worker` / `python -m pdci.worker.main`) on each participating machine.

For a managed service, point the systemd `ExecStart` (or an NSSM/Task-Scheduler
command) at either `pdci-controller` or a `uvicorn pdci.asgi:app …` line above.

---

## Interacting: dashboard & CLI

**Dashboard** (`http://<controller>:8080/`): paste the bearer token once, then
you can **submit tasks** (pick a type, fill the one payload field, set
count/CPU/memory), **cancel** any non-terminal task, and **pause/resume** any
worker — alongside live KPIs, per-node resource bars, and the task table. It
refreshes every 2 seconds.

**`pdci` CLI** (scriptable, works from any machine on the LAN):

```bash
pdci summary                      # cluster overview
pdci nodes                        # per-node status, resources, mode
pdci resources                    # capacity available to the cluster right now
pdci submit sleep --seconds 3 --count 10 --watch
pdci submit prime_count --n 2000000 --count 50 --mem-mb 64 --watch
pdci submit echo --payload message=hi --payload n=3    # arbitrary payload fields
pdci task <id>                    # full task detail (JSON)
pdci cancel <id>
pdci pause  <node_id>             # worker stops taking new tasks (running ones finish)
pdci resume <node_id>
```

Point it elsewhere with `--controller http://host:8080 --token <token>` or the
`PDCI_CONTROLLER_URL` / `PDCI_AUTH_TOKEN` environment variables.

**Pause/resume** is delivered to the worker on its next heartbeat: the worker
sets its mode to `paused` so the scheduler places no new work on it, while
in-flight tasks finish normally.

---

## Security & privacy model

Security and privacy are first-class here, not an afterthought. What the first
build enforces today:

| Control | Implementation |
|---|---|
| **No arbitrary code/shell** | Jobs are *typed*: a worker only runs a `task_type` it has a registered handler for. There is no endpoint that accepts shell commands or source code. |
| **Authentication** | Every API call is authenticated, compared in **constant time** (`hmac.compare_digest`); secrets are never logged. Three roles: an **admin token** (root — submit/cancel/administer), a low-privilege **enrollment token** that worker machines hold to join, and a unique **per-worker node key** minted at enrollment and used for all later worker calls. |
| **Admin login** | Optional dashboard login (`PDCI_ADMIN_USERNAME` + password/PBKDF2 hash) issues a short-lived **HMAC-signed session token**; passwords are checked in constant time and never stored in plaintext if you use a hash. The admin bearer token still works for CLI/automation. |
| **Per-worker revocable identities** | Each worker's key is stored only as a SHA-256 hash and can be **revoked** instantly (`POST /nodes/{id}/revoke`) — locking one machine out, recovering its tasks, and blocking re-enrollment — without rotating the whole cluster. Reinstate with `/reinstate`. |
| **Admin-side worker permissions** | `worker_permissions` lets the admin disable a node or restrict which `task_type`s it may run, enforced as a **hard scheduling filter** independent of what the worker advertises. |
| **Tamper-evident audit trail** | Enrollment, revocation, submission, claim, result, cancel, pause/resume and permission changes are appended to an **HMAC hash-chained** `audit_log`. `GET /audit/verify` recomputes the chain and detects any edit, deletion or reorder. |
| **Fail-closed defaults** | Binds to **loopback** by default. The controller **refuses to start** on a non-loopback address while still using the built-in dev token, and warns when serving plaintext on a LAN. |
| **Transport security** | Optional server **TLS**, and opt-in **mutual TLS** (`PDCI_TLS_CA_CERTFILE` + `PDCI_TLS_REQUIRE_CLIENT_CERT`) so controller and workers authenticate each other with certificates. Cert helper: `packaging/make-certs.sh`; guide: [`deploy/MTLS.md`](deploy/MTLS.md). |
| **Filesystem sandbox** | File-reading handlers (e.g. `pdf_metadata`) resolve every path and confine it to the worker's `data_dir`; absolute paths and `..` traversal that escape the sandbox are refused (`PermissionError`). |
| **Least privilege (operational)** | Run the worker under a dedicated low-privilege local account; the ProcessPoolExecutor isolates each job in its own process. |
| **Owner protection** | Per-machine policy caps CPU %, keeps a RAM reserve, can forbid GPU and battery use, and supports a hard **pause**. The scheduler treats these as *hard filters*, not hints. |
| **Privacy of data** | The DB and `.env` are git-ignored. The controller logs node IDs and task types only — **not task payloads**. Keep secrets in `PDCI_AUTH_TOKEN`/env, not in code. |
| **Audit trail** | Security actions are hash-chained in `audit_log` (above); every task state transition is also in `task_events`, with resource history in `resource_usage_history`. |

**Hardening roadmap (not yet implemented):** signed job payloads, per-user
quotas/fairness, and optional container isolation per job. Per-worker revocable
identities, admin permissions, the tamper-evident audit log and mutual TLS
(blueprint §14 / Phase-6) **are now implemented** — see [`deploy/MTLS.md`](deploy/MTLS.md).
Still, do not expose this build to an untrusted network.

---

## Observability & durable infra

Production-grade visibility and durable state (blueprint §4 / §15), no extra hardware:

- **Prometheus metrics** at `/api/v1/metrics` (dependency-free exposition): nodes
  online, tasks by state, schedulable cores/RAM, lifecycle + security counters,
  and per-node CPU/RAM. Admin-token-gated unless `PDCI_METRICS_PUBLIC=true`.
- **Grafana dashboard** auto-provisioned (nodes, throughput, per-node telemetry).
- **PostgreSQL** for durable state (`PDCI_DATABASE_URL=postgresql+psycopg://…`)
  and **Redis** (`PDCI_REDIS_URL`) so pause/resume directives work across multiple
  controller processes. `GET /healthz` reports both backends.
- **Resource-usage history** per heartbeat, queryable via
  `GET /nodes/{id}/history` and pruned after `PDCI_HISTORY_RETENTION_HOURS`.
- **Task checkpoints** (`POST /tasks/{id}/checkpoint`): a long/batch task records
  progress; the latest checkpoint survives worker loss and is handed back on the
  next pull so completed work isn't repeated.

One command brings up Postgres + Redis + Prometheus + Grafana:
`docker compose -f deploy/observability/docker-compose.yml up -d` — full guide in
[`deploy/observability/README.md`](deploy/observability/README.md).

> **Scheduler note:** run the placement/reaper loops in exactly one process. If
> you serve the API with `uvicorn --workers N`, set `PDCI_RUN_SCHEDULER=false` on
> all but one process.

---

## Remote GPU / model serving

Run a model on a GPU machine and call it from anywhere on the cluster (blueprint
§10). A worker started with `PDCI_WORKER_ENABLE_LLM=true` on a GPU host runs a
local **Ollama** or **OpenAI-compatible (vLLM/llama.cpp)** server and advertises
`llm_generate`, `llm_embed`, `llm_models`. The scheduler routes LLM tasks only to
workers that advertise them, owner `allow_gpu` still gates GPU use, and jobs stay
**typed** (no arbitrary code; the model server is contacted only on the worker's
own machine).

```bash
curl -X POST -H "Authorization: Bearer $PDCI_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"prompt":"Explain PDCI in one sentence.","require_gpu":true}' \
  http://CONTROLLER:8080/api/v1/ai/generate
```

`/ai/generate` submits an `llm_generate` task and waits for the result (or returns
`504` + a `task_id` to poll). Full guide: [`deploy/GPU.md`](deploy/GPU.md).

---

## Shared storage

Give the cluster shared inputs/outputs and durable artifacts (blueprint §13), so
any worker can run a task regardless of which machine holds the data:

- **Shared filesystem (SMB/NFS):** mount a NAS on every worker and set
  `PDCI_WORKER_SHARED_DIR`; file handlers may then read/write under it (in
  addition to the local sandbox), while anything outside both roots stays refused.
- **S3-compatible object store (MinIO/AWS/B2):** a worker with
  `PDCI_WORKER_ENABLE_S3=true` advertises `s3_get` / `s3_put` / `s3_list` /
  `s3_stat` for durable artifacts and large immutable inputs. Local paths stay
  sandboxed; credentials come from `PDCI_WORKER_S3_*` and are never logged.
- **Volume registry:** `PUT /storage/volumes/{name}` records the SMB/NFS shares
  and S3 buckets in use so people and agents can discover them.

Full guide (NFS/SMB mounts, MinIO setup, a get→process→put pipeline):
[`deploy/STORAGE.md`](deploy/STORAGE.md).

---

## Configuration

All settings have safe defaults and are read from environment variables (or a
local `.env`).

**Controller** (`PDCI_` prefix):

| Variable | Default | Meaning |
|---|---|---|
| `PDCI_HOST` | `127.0.0.1` | Bind address (`0.0.0.0` for LAN). |
| `PDCI_PORT` | `8080` | Port. |
| `PDCI_DATABASE_URL` | `sqlite:///./pdci.db` | Set a `postgresql+psycopg://…` URL for PostgreSQL. |
| `PDCI_AUTH_TOKEN` | `pdci-dev-token` | **Admin** (root) token. **Change for anything shared.** |
| `PDCI_ENROLLMENT_TOKEN` | — (falls back to `PDCI_AUTH_TOKEN`) | Low-privilege join secret for worker machines. Set a distinct one on a LAN. |
| `PDCI_AUDIT_KEY` | — (derived from `PDCI_AUTH_TOKEN`) | HMAC secret for the tamper-evident audit log. |
| `PDCI_TLS_CERTFILE` / `PDCI_TLS_KEYFILE` | — | Enable HTTPS. |
| `PDCI_TLS_CA_CERTFILE` / `PDCI_TLS_REQUIRE_CLIENT_CERT` | — / `false` | Enable **mutual TLS** (verify worker client certs). See [`deploy/MTLS.md`](deploy/MTLS.md). |
| `PDCI_ADMIN_USERNAME` / `PDCI_ADMIN_PASSWORD` | — | Enable the dashboard **admin login** (signed session token). Prefer `PDCI_ADMIN_PASSWORD_HASH` (via `python -m pdci.controller.hashpw`). |
| `PDCI_REDIS_URL` | — | Redis for **shared** pause/resume directives across processes. |
| `PDCI_METRICS_PUBLIC` | `false` | Expose `/api/v1/metrics` without the admin token. |
| `PDCI_HISTORY_RETENTION_HOURS` | `72` | Prune `resource_usage_history` older than this. |
| `PDCI_RUN_SCHEDULER` | `true` | Run placement+reaper here; set `false` on extra API processes. |
| `PDCI_HEARTBEAT_INTERVAL_S` | `5` | Advised worker heartbeat cadence. |
| `PDCI_STALE_AFTER_S` | `20` | Mark a worker *stale* past this. |
| `PDCI_OFFLINE_AFTER_S` | `40` | Mark *offline* and recover its tasks past this. |
| `PDCI_SCHEDULER_TICK_S` | `1.0` | Placement loop interval. |
| `PDCI_W_CPU` … `PDCI_W_POWER` | see below | Scoring weights. |

**Worker** (`PDCI_WORKER_` prefix):

| Variable | Default | Meaning |
|---|---|---|
| `PDCI_WORKER_CONTROLLER_URL` | `http://127.0.0.1:8080` | Controller base URL. |
| `PDCI_WORKER_ENROLLMENT_TOKEN` | — (falls back to `PDCI_WORKER_AUTH_TOKEN`) | Join secret presented once to enroll; the worker then uses its minted node key. |
| `PDCI_WORKER_AUTH_TOKEN` | `pdci-dev-token` | Enrollment fallback; must match the controller when `ENROLLMENT_TOKEN` is unset. |
| `PDCI_WORKER_CONTROLLER_CAFILE` / `CLIENT_CERTFILE` / `CLIENT_KEYFILE` | — | Client TLS material for a controller served over HTTPS / mTLS. |
| `PDCI_WORKER_MODE` | `idle` | `normal` / `idle` / `performance` / `paused`. |
| `PDCI_WORKER_MAX_CPU_PERCENT` | `60` | Cap on cluster CPU usage. |
| `PDCI_WORKER_MEMORY_RESERVE_MB` | `2048` | RAM always kept for the owner. |
| `PDCI_WORKER_ALLOW_GPU` | `false` | Permit GPU jobs. |
| `PDCI_WORKER_ALLOW_ON_BATTERY` | `false` | Permit work while on battery. |
| `PDCI_WORKER_MAX_CONCURRENT_TASKS` | `0` | `0` ⇒ number of CPU cores. |
| `PDCI_WORKER_DATA_DIR` | `./pdci_data` | Filesystem sandbox root for file jobs. |

---

## Scheduling

Two stages (blueprint §8), in [`pdci/controller/scheduler.py`](pdci/controller/scheduler.py):

**Stage A — eligibility filters (hard):** online & authenticated; not paused;
OS/arch match; CPU/RAM (after owner reserve) / disk / GPU-VRAM sufficient;
permitted power state; node advertises the task's handler.

**Stage B — candidate scoring (0..1):** a weighted sum of normalised
suitability —

```
score = 0.25·cpu + 0.25·memory + 0.15·gpu + 0.15·network + 0.10·locality + 0.10·power
```

(weights configurable). Hard requirements like "needs a GPU" are *filters*, not
score bonuses. The best-scoring eligible node wins.

**Reservations are atomic:** a process-wide lock serialises placement, reserved
CPU/RAM/VRAM is tracked on the node so two tasks can't be promised the same
capacity, and reservations are released on completion, cancellation, or
confirmed worker loss.

---

## Task handlers

A handler is a plain `(payload: dict) -> dict` registered with `@handler("name")`
in [`pdci/worker/handlers.py`](pdci/worker/handlers.py). Workers advertise their
handler names as capabilities; the controller only schedules a task to a worker
that has the matching handler. Built-ins:

*Demos / benchmarks:*
- `echo` — returns the payload (connectivity check).
- `sleep` — sleeps `payload["seconds"]` (scheduling/recovery demos).
- `prime_count` — counts primes ≤ `payload["n"]` (CPU-bound benchmark).

*Useful task pack (real workloads):*
- `http_fetch` — GET a URL, report status/size/title (bulk link-checking, light scraping).
- `hash_file` — checksum a sandbox file (dedup / integrity).
- `word_count` — line/word/char counts of a text file.
- `csv_stats` — row count + per-numeric-column sum/min/max/mean of a CSV.
- `gzip_file` — compress a sandbox file, report the ratio.
- `pdf_metadata` — page count + title/author from a PDF (needs the `pdf` extra).
- `image_thumbnail` — thumbnail an image (needs the `images` extra).

File handlers confine every path to the worker's sandbox dir; `http_fetch` caps
the bytes it reads.

Add your own by writing a function and decorating it — no controller changes
needed; restart the worker and the new capability is advertised on registration:

```python
@handler("my_task")
def _my_task(payload: dict) -> dict:
    return {"result": do_work(payload["input"]) }
```

---

## Reliability & failure recovery

Durable task states: `submitted → queued → reserved → running → succeeded`, with
`checkpointed`, `failed`, `cancelled`, `interrupted` as needed.

- **Retries:** a failed task is requeued until `max_retries` is exhausted.
- **Worker loss:** the reaper marks a silent worker offline after
  `PDCI_OFFLINE_AFTER_S`, releases its reservations, and requeues its
  `reserved`/`running` tasks as `interrupted → queued`.
- **No duplicated results:** a result for an already-terminal task is ignored,
  and `idempotency_key` dedupes resubmissions — so recovered tasks complete
  **exactly once**.
- **Durability:** task inputs/outputs and the audit trail live in the DB, not
  only on a worker's temporary disk.

This was verified live (see below) and in the unit tests.

---

## API surface

All under `/api/v1` (blueprint §16). **A**=admin token, **E**=enrollment token,
**N**=per-worker node key (admin token also accepted as root on worker routes):

```
POST /nodes/register   (E)      GET  /nodes            (A)   GET  /resources/available (A)
POST /nodes/heartbeat  (N)      GET  /cluster/summary  (A)
POST /tasks            (A)      GET  /tasks/{id}       (A)   GET  /tasks?state=&batch_id= (A)
POST /tasks/{id}/cancel (A)
GET  /workers/{id}     (A)      GET  /workers/{id}/tasks (N) ← worker pulls reserved tasks
POST /workers/{id}/pause (A)    POST /workers/{id}/resume (A) ← admin pause / resume a worker
POST /tasks/{id}/claim (N)      POST /tasks/{id}/result  (N)  ← worker claims / reports
POST /nodes/{id}/revoke (A)     POST /nodes/{id}/reinstate (A) ← revoke / reinstate a worker
GET  /nodes/{id}/permissions (A) PUT /nodes/{id}/permissions (A) ← admin admission policy
GET  /audit (A)                 GET  /audit/verify (A)        ← tamper-evident audit log
GET  /auth/config (public)      POST /auth/login             GET /auth/me (A) ← admin login
GET  /metrics (A*)              GET  /nodes/{id}/history (A)  ← Prometheus + usage history
POST /tasks/{id}/checkpoint (N) GET /tasks/{id}/checkpoints (A) ← resume long/batch work
POST /ai/generate (A)                                         ← run a prompt on a GPU/model worker
GET  /storage/volumes (A)  PUT/DELETE /storage/volumes/{name} (A) ← shared-storage registry
```
*`/metrics` is admin-only unless `PDCI_METRICS_PUBLIC=true`.

Interactive docs at `/docs`. Health at `/healthz` (no auth).

---

## Proof-of-concept demo

`demo/submit_tasks.py` submits a batch, watches it run across workers, and can
compare against single-machine serial execution:

```powershell
# CPU benchmark
python demo/submit_tasks.py --task-type prime_count --n 2000000 --tasks 48 --baseline
# Predictable parallel work (good on constrained hosts)
python demo/submit_tasks.py --task-type sleep --seconds 2 --tasks 12 --baseline
```

**Measured on this machine** (one 8-core laptop, on battery, CPU-capped to ~4.6
cluster cores — a deliberately constrained host):

- 12 × `sleep(2s)`: **distributed 10.2s vs serial 24.3s → 2.38× speedup**, all
  12 succeeded.
- **Live failure recovery:** 6 × `sleep(20s)` submitted; with 4 running the
  worker was killed; the reaper requeued all 4 stranded tasks; a new worker
  drained the batch to **6 succeeded, 0 failed — exactly once** (no duplicates).

> Success is *not* a big combined-RAM number. Success is correct output, useful
> speedup, bounded resource use, and reliable recovery (blueprint §18). Tiny,
> chatty jobs lose to orchestration overhead — size tasks accordingly.

---

## Testing

```powershell
python -m pytest -q
```

20 tests cover scheduler eligibility/scoring/capacity, atomic reservations, the
full task flow via the API, auth enforcement, retries, worker-loss recovery, the
no-duplicate guarantee, and idempotency.

---

## What's built vs. out of scope

**Built (phases 1–3 + PoC + interaction/packaging):** FastAPI controller, data
model & persistence, worker agent with psutil/NVML telemetry, owner-protection
modes with live **pause/resume**, two-stage resource-aware scheduler with atomic
reservations, typed Python execution across real cores, pull-based dispatch,
stale-worker recovery, bearer-token auth + constant-time compare + fail-closed
binding + optional TLS + filesystem sandbox, an **interactive dashboard**
(submit/cancel/pause/resume), a **`pdci` CLI**, a **useful task pack**
(http_fetch, hash_file, word_count, csv_stats, gzip_file, pdf_metadata,
image_thumbnail), **pip-installable** packaging with console entry points, a
**standalone worker `.exe`** build (PyInstaller), systemd/Windows service
templates, and the proof-of-concept driver.

**Out of scope for this build (by decision / later phases):**

- **Dask** — explicitly excluded for now (per project direction). The native
  process-pool runtime covers the current parallel workloads; a Dask adapter can
  be added later behind the same scheduler without disturbing it.
- Remote GPU/LLM serving endpoints (Ollama/vLLM).
- SMB/NFS or S3-compatible shared storage.
- Mutual TLS, signed payloads, per-user quotas/fairness, container-per-job
  isolation (the Phase-6 hardening set).
- Prometheus/Grafana (the DB already records resource history and task events).
- Kubernetes (intentionally avoided for a small personal cluster).

---

## Project layout

```
pyproject.toml         # packaging + console entry points (pdci / pdci-controller / pdci-worker)
pdci/
  config.py            # controller & worker settings (env-driven)
  protocol.py          # shared wire protocol (Pydantic models)
  cli.py               # `pdci` command-line client
  controller/
    app.py  main.py    # FastAPI factory + entrypoint (fail-closed, TLS)
    api.py             # HTTP endpoints
    models.py db.py    # SQLAlchemy ORM + engine/session
    scheduler.py       # eligibility filters + scoring + reservations
    services.py        # registry, task lifecycle, recovery, views
    background.py      # scheduler tick + stale-worker reaper
    directives.py      # pause/resume/drain signalling to workers
    security.py        # bearer-token auth (constant-time)
    static/            # interactive dashboard (index.html, app.js, styles.css)
  worker/
    agent.py  main.py  # lifecycle, heartbeat, pull/claim/execute/report, directives
    launcher.py        # standalone-exe entry: prompts for URL/token, saves ini
    collectors.py      # psutil / NVML telemetry
    handlers.py        # typed task handlers + useful task pack (+ sandbox)
demo/submit_tasks.py   # proof-of-concept driver
deploy/                # .env.example, systemd units, Windows/Hetzner guides
packaging/             # PyInstaller entry + build-worker-exe.ps1
tests/                 # pytest suite
scripts/               # run-controller.ps1 / run-worker.ps1
```
