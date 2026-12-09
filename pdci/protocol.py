"""Shared wire protocol between controller and workers.

These Pydantic models define the typed messages exchanged over the API. Keeping
them in one shared module means the controller and the worker agent cannot drift
apart on the contract.

Design note (security): jobs are *typed*. A task names a ``task_type`` that the
worker must have a registered handler for, plus a JSON ``payload``. There is no
endpoint that accepts arbitrary shell commands or arbitrary Python source, per
the blueprint's security model.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------- #
# Enumerations
# --------------------------------------------------------------------------- #
class OSType(str, Enum):
    windows = "windows"
    linux = "linux"
    macos = "macos"
    any = "any"


class ParticipationMode(str, Enum):
    """Owner protection modes (blueprint section 9)."""

    normal = "normal"          # only low-impact work, strict limits
    idle = "idle"              # higher allowance when idle + on AC
    performance = "performance"  # owner allows high utilisation
    paused = "paused"          # no new tasks


class TaskState(str, Enum):
    """Durable task states (blueprint section 12)."""

    submitted = "submitted"
    queued = "queued"
    eligible = "eligible"
    reserved = "reserved"
    running = "running"
    checkpointed = "checkpointed"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"
    interrupted = "interrupted"


TERMINAL_STATES = {TaskState.succeeded, TaskState.failed, TaskState.cancelled}


class NodeStatus(str, Enum):
    online = "online"
    stale = "stale"
    offline = "offline"


# --------------------------------------------------------------------------- #
# Telemetry / resources
# --------------------------------------------------------------------------- #
class GPUInfo(BaseModel):
    index: int
    name: str
    total_vram_mb: float = 0.0
    free_vram_mb: float = 0.0
    utilization_pct: float = 0.0
    temperature_c: Optional[float] = None
    power_w: Optional[float] = None


class ResourceSnapshot(BaseModel):
    """A point-in-time view of a worker's resources."""

    cpu_logical: int = 0
    cpu_physical: int = 0
    cpu_percent: float = 0.0          # current overall utilisation 0-100
    load_avg_1m: Optional[float] = None

    total_ram_mb: float = 0.0
    available_ram_mb: float = 0.0

    total_disk_mb: float = 0.0
    free_disk_mb: float = 0.0

    gpus: list[GPUInfo] = Field(default_factory=list)

    net_latency_ms: Optional[float] = None   # latency to controller
    net_throughput_mbps: Optional[float] = None

    on_ac_power: bool = True
    battery_percent: Optional[float] = None

    captured_at: datetime = Field(default_factory=datetime.utcnow)


class ParticipationPolicy(BaseModel):
    """What the owner permits on this machine."""

    mode: ParticipationMode = ParticipationMode.normal
    max_cpu_percent: float = 50.0            # cap on cluster CPU usage
    memory_reserve_mb: float = 2048.0        # RAM always kept for the owner
    allow_gpu: bool = False
    allow_on_battery: bool = False
    allowed_task_types: Optional[list[str]] = None  # None = all handlers


# --------------------------------------------------------------------------- #
# Registration / heartbeat
# --------------------------------------------------------------------------- #
class NodeRegistration(BaseModel):
    node_id: str
    hostname: str
    os: OSType
    arch: str = "x86_64"
    address: str = ""                 # host:port the worker is reachable at (optional, pull model)
    capabilities: list[str] = Field(default_factory=list)  # handler/task types
    owner: str = ""
    policy: ParticipationPolicy = Field(default_factory=ParticipationPolicy)
    resources: ResourceSnapshot = Field(default_factory=ResourceSnapshot)


class RegistrationResponse(BaseModel):
    node_id: str
    accepted: bool
    heartbeat_interval_s: int
    poll_interval_s: int
    message: str = ""
    # A unique, revocable key minted for this worker. The worker sends it on every
    # later call (X-PDCI-Node-Id / X-PDCI-Node-Key). Returned once at enrollment.
    node_key: str = ""


class WorkerPermissionUpdate(BaseModel):
    """Admin-set admission policy for a worker (controller side)."""

    enabled: Optional[bool] = None
    # Use the *_set flags to distinguish "leave unchanged" from "set to null/all".
    allowed_task_types: Optional[list[str]] = None
    allowed_task_types_set: bool = False
    max_concurrent: Optional[int] = None
    max_concurrent_set: bool = False
    note: Optional[str] = None


class WorkerPermissionView(BaseModel):
    node_id: str
    enabled: bool
    allowed_task_types: Optional[list[str]] = None
    max_concurrent: Optional[int] = None
    note: str = ""


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    token: str
    expires_at: int   # unix epoch seconds
    subject: str = "admin"


class CheckpointRequest(BaseModel):
    node_id: Optional[str] = None
    marker: dict[str, Any] = Field(default_factory=dict)
    location: Optional[str] = None


class StorageVolumeUpsert(BaseModel):
    kind: str            # smb | nfs | s3 | local
    location: str        # UNC path, mount point, or s3://bucket
    note: str = ""


class StorageVolumeView(BaseModel):
    name: str
    kind: str
    location: str
    note: str = ""


class AiGenerateRequest(BaseModel):
    """Submit a text-generation job to a GPU/model worker and wait for the result."""

    prompt: str
    model: Optional[str] = None
    system: Optional[str] = None
    max_tokens: int = 512
    temperature: float = 0.7
    # Placement knobs.
    require_gpu: bool = False
    gpu_vram_mb: float = 0.0
    cpu_cores: float = 1.0
    memory_mb: float = 512.0
    prefers_node: Optional[str] = None
    timeout_s: float = 120.0


class Heartbeat(BaseModel):
    node_id: str
    status: NodeStatus = NodeStatus.online
    policy: Optional[ParticipationPolicy] = None   # owner may change mode live
    resources: ResourceSnapshot


class HeartbeatResponse(BaseModel):
    acknowledged: bool
    directives: list[str] = Field(default_factory=list)  # e.g. ["pause"], ["drain"]


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #
class TaskRequirements(BaseModel):
    cpu_cores: float = 1.0
    memory_mb: float = 256.0
    disk_mb: float = 0.0
    requires_gpu: bool = False
    gpu_vram_mb: float = 0.0
    os: OSType = OSType.any
    runtime: str = "python"           # python | dask | docker (first build: python)
    prefers_node: Optional[str] = None  # data-locality hint


class TaskSubmission(BaseModel):
    task_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    requirements: TaskRequirements = Field(default_factory=TaskRequirements)
    priority: int = 100               # lower = more important
    max_retries: int = 2
    idempotency_key: Optional[str] = None  # dedupe external side effects
    batch_id: Optional[str] = None


class TaskView(BaseModel):
    task_id: str
    task_type: str
    state: TaskState
    priority: int
    payload: dict[str, Any]
    requirements: TaskRequirements
    assigned_node_id: Optional[str] = None
    attempts: int
    max_retries: int
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    batch_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class TaskResult(BaseModel):
    node_id: str
    success: bool
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    duration_s: float = 0.0


class TaskClaim(BaseModel):
    """Worker tells the controller it has started a reserved task."""

    node_id: str


# --------------------------------------------------------------------------- #
# Cluster views
# --------------------------------------------------------------------------- #
class ClusterSummary(BaseModel):
    nodes_total: int
    nodes_online: int
    total_cpu_logical: int
    total_ram_mb: float
    available_ram_mb: float
    total_gpus: int
    tasks_by_state: dict[str, int]
