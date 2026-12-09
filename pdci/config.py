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
    # A bare postgresql:// (or postgres://) URL is accepted too and pinned to the
    # psycopg v3 driver automatically.
    database_url: str = "sqlite:///./pdci.db"

    # Optional PostgreSQL schema to place all PDCI tables in (e.g. "pdci"). Use
    # this to share a database with other apps WITHOUT touching their tables:
    # PDCI's objects live in their own schema (pdci.tasks, pdci.nodes, ...) and
    # the schema is created on startup if missing. Empty => the default schema
    # (``public``). Ignored for SQLite.
    db_schema: str = ""

    # Shared bearer token for controller<->worker auth. mTLS is the Phase 6
    # target; this token is the lightweight first-build stand-in. Override it
    # in production via PDCI_AUTH_TOKEN (e.g. `python -c "import secrets;
    # print(secrets.token_urlsafe(32))"`).
    auth_token: str = "pdci-dev-token"

    # Optional server TLS. Set both to serve HTTPS.
    tls_certfile: str = ""
    tls_keyfile: str = ""
    # Mutual TLS: set the CA that signed the worker client certs and require a
    # verified client cert on every connection. See packaging/make-certs.* and
    # deploy/MTLS.md. HTTP keeps working when these are unset.
    tls_ca_certfile: str = ""
    tls_require_client_cert: bool = False

    # Per-worker enrollment. A worker presents the enrollment token to register
    # and receives a unique, revocable node key used for every later call. Keep
    # this DISTINCT from auth_token on a real LAN so worker machines never hold
    # the admin credential. Empty => falls back to auth_token (fine on one host).
    enrollment_token: str = ""

    # Secret key for the tamper-evident audit-log HMAC chain. Empty => derived
    # from auth_token. Set a dedicated PDCI_AUDIT_KEY so audit entries cannot be
    # forged even by someone who later learns the auth token.
    audit_key: str = ""

    # Admin login for the dashboard. When a username and a password (or password
    # hash) are set, the dashboard shows a login form and the controller issues a
    # short-lived signed session token. The admin bearer token still works for
    # CLI/automation. Leave unset to keep token-only access.
    admin_username: str = ""
    admin_password: str = ""          # plaintext (dev); prefer admin_password_hash
    admin_password_hash: str = ""     # pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>
    session_key: str = ""             # empty => derived from auth_token
    session_ttl_s: int = 43200        # login session lifetime (12h)

    # Observability / durable infra.
    redis_url: str = ""               # enable Redis-backed directives + cache
    metrics_public: bool = False      # expose /metrics without the admin token
    history_retention_hours: int = 72  # prune resource_usage_history older than this
    run_scheduler: bool = True        # run the placement+reaper loops in THIS process

    def effective_enrollment_token(self) -> str:
        return self.enrollment_token or self.auth_token

    def effective_audit_key(self) -> str:
        # Domain-separated derivation so the audit key is not literally the token.
        return self.audit_key or f"pdci-audit-v1|{self.auth_token}"

    def effective_session_key(self) -> str:
        return self.session_key or f"pdci-session-v1|{self.auth_token}"

    def login_enabled(self) -> bool:
        return bool(self.admin_username and (self.admin_password or self.admin_password_hash))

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

    # Enrollment: present this to register; the controller returns a unique node
    # key used for every later call. Empty => falls back to auth_token.
    enrollment_token: str = ""

    # Client TLS, for a controller served over HTTPS / mutual TLS.
    controller_cafile: str = ""      # CA bundle used to verify the controller cert
    tls_verify: bool = True          # verify the controller's TLS certificate
    client_certfile: str = ""        # this worker's client cert (mutual TLS)
    client_keyfile: str = ""         # this worker's client key (mutual TLS)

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

    # Remote GPU / model serving (blueprint section 10). When enabled, this worker
    # advertises llm_generate / llm_embed / llm_models and proxies them to a model
    # server running on THIS machine (e.g. Ollama or a vLLM / OpenAI-compatible
    # endpoint). The scheduler routes LLM tasks only to workers that advertise them.
    enable_llm: bool = False
    model_backend: str = "ollama"            # ollama | openai  (openai = vLLM/llama.cpp/OpenAI-compatible)
    model_backend_url: str = "http://127.0.0.1:11434"  # ollama default; openai e.g. http://127.0.0.1:8000/v1
    model_api_key: str = ""                  # for an OpenAI-compatible backend, if it needs one
    model_default: str = ""                  # default model name when a task omits it
    model_timeout_s: float = 120.0

    # Shared storage (blueprint section 13).
    # A network share (SMB/NFS) every worker mounts at the same path; files under
    # it are reachable by file handlers in addition to the local sandbox.
    shared_dir: str = ""
    # S3-compatible object store for durable artifacts; enables s3_* handlers.
    enable_s3: bool = False
    s3_endpoint_url: str = ""                 # e.g. http://minio:9000 ; empty => AWS S3
    s3_region: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_bucket: str = ""                       # default bucket when a task omits it

    # Filesystem sandbox for handlers that read files (e.g. pdf_metadata).
    # Any path a task references must resolve inside this directory; anything
    # outside is refused. This enforces the blueprint's "restrict each job's
    # filesystem access" rule. Defaults to ./pdci_data under the worker's CWD.
    data_dir: str = "./pdci_data"

    def effective_enrollment_token(self) -> str:
        return self.enrollment_token or self.auth_token
