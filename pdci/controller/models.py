"""SQLAlchemy ORM models.

These mirror the data model in blueprint section 15. JSON columns are used for
flexible nested structures (resource snapshots, policies, payloads) so the first
build runs on SQLite as well as PostgreSQL without dialect-specific types.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    JSON,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _utcnow() -> datetime:
    return datetime.utcnow()


class Node(Base):
    __tablename__ = "nodes"

    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    hostname: Mapped[str] = mapped_column(String(255))
    os: Mapped[str] = mapped_column(String(32))
    arch: Mapped[str] = mapped_column(String(32), default="x86_64")
    address: Mapped[str] = mapped_column(String(255), default="")
    owner: Mapped[str] = mapped_column(String(128), default="")
    capabilities: Mapped[list] = mapped_column(JSON, default=list)
    policy: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="online")
    registered_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    heartbeat: Mapped["NodeHeartbeat"] = relationship(
        back_populates="node", uselist=False, cascade="all, delete-orphan"
    )
    resources: Mapped["NodeResources"] = relationship(
        back_populates="node", uselist=False, cascade="all, delete-orphan"
    )


class NodeHeartbeat(Base):
    __tablename__ = "node_heartbeats"

    node_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("nodes.node_id", ondelete="CASCADE"), primary_key=True
    )
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    status: Mapped[str] = mapped_column(String(16), default="online")

    node: Mapped[Node] = relationship(back_populates="heartbeat")


class NodeResources(Base):
    """Latest resource snapshot plus running reservation totals."""

    __tablename__ = "node_resources"

    node_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("nodes.node_id", ondelete="CASCADE"), primary_key=True
    )
    snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    # Capacity currently reserved by scheduled-but-unfinished tasks:
    reserved_cpu: Mapped[float] = mapped_column(Float, default=0.0)
    reserved_mem_mb: Mapped[float] = mapped_column(Float, default=0.0)
    reserved_vram_mb: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    node: Mapped[Node] = relationship(back_populates="resources")


class ResourceUsageHistory(Base):
    __tablename__ = "resource_usage_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(128), index=True)
    cpu_percent: Mapped[float] = mapped_column(Float, default=0.0)
    available_ram_mb: Mapped[float] = mapped_column(Float, default=0.0)
    gpu_util_pct: Mapped[float] = mapped_column(Float, default=0.0)
    net_latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class Task(Base):
    __tablename__ = "tasks"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_type: Mapped[str] = mapped_column(String(128), index=True)
    state: Mapped[str] = mapped_column(String(32), default="submitted", index=True)
    priority: Mapped[int] = mapped_column(Integer, default=100, index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    requirements: Mapped[dict] = mapped_column(JSON, default=dict)
    assigned_node_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_retries: Mapped[int] = mapped_column(Integer, default=2)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    batch_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class TaskAssignment(Base):
    __tablename__ = "task_assignments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    node_id: Mapped[str] = mapped_column(String(128), index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    reserved_cpu: Mapped[float] = mapped_column(Float, default=0.0)
    reserved_mem_mb: Mapped[float] = mapped_column(Float, default=0.0)
    reserved_vram_mb: Mapped[float] = mapped_column(Float, default=0.0)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    assigned_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    released_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class TaskEvent(Base):
    __tablename__ = "task_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    from_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_state: Mapped[str] = mapped_column(String(32))
    node_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class TaskCheckpoint(Base):
    __tablename__ = "task_checkpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    marker: Mapped[dict] = mapped_column(JSON, default=dict)  # e.g. completed batch ids
    location: Mapped[str | None] = mapped_column(String(512), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class NodeCredential(Base):
    """Per-worker revocable identity (blueprint section 14).

    Minted when a worker enrolls; only the SHA-256 of the key is stored. A worker
    presents its key on every call. An admin can revoke it to lock one machine out
    without rotating the whole cluster's credential.
    """

    __tablename__ = "node_credentials"

    node_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("nodes.node_id", ondelete="CASCADE"), primary_key=True
    )
    key_hash: Mapped[str] = mapped_column(String(64))  # sha256 hexdigest of the key
    enrolled_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    rotated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WorkerPermission(Base):
    """Controller-side admission policy for a worker (blueprint section 15).

    Distinct from the owner's local ParticipationPolicy: this is what the cluster
    admin allows a node to run, enforced during scheduling and at claim time.
    """

    __tablename__ = "worker_permissions"

    node_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("nodes.node_id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # None => every registered handler is allowed; a list restricts to those types.
    allowed_task_types: Mapped[list | None] = mapped_column(JSON, nullable=True)
    max_concurrent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    note: Mapped[str] = mapped_column(String(255), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class StorageVolume(Base):
    """Registry of shared storage the cluster can use (blueprint §13/§15).

    Informational: an admin records the SMB/NFS shares and S3 buckets available so
    users and agents know where durable inputs/outputs live. PDCI does not mount
    them for you - workers mount shares and set PDCI_WORKER_SHARED_DIR / S3 env.
    """

    __tablename__ = "storage_volumes"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))        # smb | nfs | s3 | local
    location: Mapped[str] = mapped_column(String(512))   # UNC path, mount, or s3://bucket
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class AuditLog(Base):
    """Append-only, tamper-evident audit trail (blueprint section 14).

    Each row carries ``prev_hash`` and ``entry_hash`` where
    ``entry_hash = HMAC(audit_key, prev_hash + canonical(entry))``. Any edit,
    deletion or reordering breaks the chain, and the HMAC key means entries
    cannot be forged by someone who only has database access.
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(128))       # "admin", a node_id, or "enroll"
    action: Mapped[str] = mapped_column(String(64), index=True)
    node_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    prev_hash: Mapped[str] = mapped_column(String(64))
    entry_hash: Mapped[str] = mapped_column(String(64))
