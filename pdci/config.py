"""Configuration for controller and worker.

Settings are read from environment variables (prefix ``PDCI_``) or a local
``.env`` file. Everything has a sane default so the system runs on one machine
with no configuration at all.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class ControllerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PDCI_", env_file=".env", extra="ignore")

    # Security-first default: bind to loopback only. The single-machine PoC
    # (controller + workers on one host) works as-is. For a real LAN cluster set
    # PDCI_HOST=0.0.0.0 *and* a strong PDCI_AUTH_TOKEN (and ideally TLS below);
    # the server refuses to start on a non-loopback address with the dev token.
    host: str = "127.0.0.1"
    port: int = 8080

    # SQLite by default; set to a postgresql+psycopg://... URL to use PostgreSQL.
    database_url: str = "sqlite:///./pdci.db"

    # Shared bearer token for controller<->worker auth. mTLS is the Phase 6
    # target; this token is the lightweight first-build stand-in. Override it
    # in production via PDCI_AUTH_TOKEN (e.g. `python -c "import secrets;
    # print(secrets.token_urlsafe(32))"`).
    auth_token: str = "pdci-dev-token"

    # Optional server TLS. Set both to serve HTTPS. Mutual TLS (client certs) is
    # the Phase 6 target and documented in the README.
    tls_certfile: str = ""
    tls_keyfile: str = ""

    # Timing (seconds) - blueprint section 7 starting values.
    heartbeat_interval_s: int = 5
    poll_interval_s: int = 2
    stale_after_s: int = 20          # mark worker stale past this
    offline_after_s: int = 40        # recover its tasks past this
    scheduler_tick_s: float = 1.0
    reaper_tick_s: float = 5.0

    # Scheduler scoring weights (must sum to 1.0) - blueprint section 8.
    w_cpu: float = 0.25
    w_memory: float = 0.25
    w_gpu: float = 0.15
    w_network: float = 0.15
    w_locality: float = 0.10
    w_power: float = 0.10


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PDCI_WORKER_", env_file=".env", extra="ignore")

    controller_url: str = "http://127.0.0.1:8080"
    auth_token: str = "pdci-dev-token"

    node_id: str = ""                # blank => derived from hostname + machine id
    owner: str = ""

    # Owner protection defaults (blueprint section 9).
    mode: str = "idle"
    max_cpu_percent: float = 60.0
    memory_reserve_mb: float = 2048.0
    allow_gpu: bool = False
    allow_on_battery: bool = False

    heartbeat_interval_s: int = 5
    poll_interval_s: int = 2
    max_concurrent_tasks: int = 0    # 0 => derived from CPU count

    # Filesystem sandbox for handlers that read files (e.g. pdf_metadata).
    # Any path a task references must resolve inside this directory; anything
    # outside is refused. This enforces the blueprint's "restrict each job's
    # filesystem access" rule. Defaults to ./pdci_data under the worker's CWD.
    data_dir: str = "./pdci_data"
