"""HTTP API surface (blueprint section 16).

All endpoints require the shared bearer token. Note there is deliberately no
endpoint that accepts an arbitrary shell command: tasks are typed submissions
dispatched only after validation and reservation.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import ControllerSettings
from ..protocol import (
    ClusterSummary,
    Heartbeat,
    HeartbeatResponse,
    NodeRegistration,
    RegistrationResponse,
    ResourceSnapshot,
    TaskClaim,
    TaskResult,
    AiGenerateRequest,
    CheckpointRequest,
    LoginRequest,
    LoginResponse,
    StorageVolumeUpsert,
    StorageVolumeView,
    TaskRequirements,
    TaskState,
    TaskSubmission,
    TaskView,
    WorkerPermissionUpdate,
    WorkerPermissionView,
)
from .db import get_session, session_scope
from .models import (
    AuditLog,
    Node,
    ResourceUsageHistory,
    StorageVolume,
    Task,
    TaskCheckpoint,
    WorkerPermission,
)
from .scheduler import effective_available, node_online
from . import audit, directives, metrics, security, services
from .security import assert_identity, require_admin, require_enrollment, require_node

# Admin/client endpoints require the admin token; worker and enrollment endpoints
# carry their own dependency (require_node / require_enrollment) per route.
router = APIRouter(prefix="/api/v1")
_admin = [Depends(require_admin)]


def get_settings() -> ControllerSettings:  # overridden in app factory
    raise RuntimeError("settings dependency not configured")


# --------------------------------------------------------------------------- #
# Admin login (dashboard)
# --------------------------------------------------------------------------- #
@router.get("/auth/config", tags=["auth"])
def auth_config(settings: ControllerSettings = Depends(get_settings)):
    """Public: tells the dashboard whether to show a login form or a token box."""
    return {"login_enabled": settings.login_enabled()}


@router.post("/auth/login", response_model=LoginResponse, tags=["auth"])
def login(
    body: LoginRequest,
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    if not settings.login_enabled():
        raise HTTPException(status_code=400, detail="admin login is not configured")
    if not security.verify_login(body.username, body.password, settings):
        audit.record(session, actor="anon", action="login_failure", detail={"username": body.username})
        metrics.inc("pdci_login_failures_total")
        raise HTTPException(status_code=401, detail="invalid username or password")
    token, exp = security.issue_session(settings)
    audit.record(session, actor="admin", action="login_success", detail={"username": body.username})
    return LoginResponse(token=token, expires_at=exp)


@router.get("/auth/me", tags=["auth"], dependencies=_admin)
def auth_me():
    """Validate the current admin token/session (used by the dashboard on load)."""
    return {"subject": "admin"}


# --------------------------------------------------------------------------- #
# Nodes
# --------------------------------------------------------------------------- #
@router.post("/nodes/register", response_model=RegistrationResponse, tags=["nodes"])
def register(
    reg: NodeRegistration,
    identity: str = Depends(require_enrollment),
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    try:
        services.register_node(session, reg)
    except services.NodeRevoked:
        raise HTTPException(
            status_code=403,
            detail="this node is revoked; an admin must reinstate it before it can rejoin",
        )
    key = services.mint_node_key(session, reg.node_id)
    audit.record(
        session,
        actor=identity,
        action="node_enroll",
        node_id=reg.node_id,
        detail={"hostname": reg.hostname, "os": reg.os.value},
    )
    return RegistrationResponse(
        node_id=reg.node_id,
        accepted=True,
        heartbeat_interval_s=settings.heartbeat_interval_s,
        poll_interval_s=settings.poll_interval_s,
        message="registered",
        node_key=key,
    )


@router.post("/nodes/heartbeat", response_model=HeartbeatResponse, tags=["nodes"])
def heartbeat(
    hb: Heartbeat,
    identity: str = Depends(require_node),
    session: Session = Depends(get_session),
):
    assert_identity(identity, hb.node_id)
    node = services.apply_heartbeat(session, hb)
    if node is None:
        raise HTTPException(status_code=404, detail="unknown node; register first")
    pending = directives.drain(hb.node_id)
    return HeartbeatResponse(acknowledged=True, directives=pending)


@router.get("/nodes", tags=["nodes"], dependencies=_admin)
def list_nodes(
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    now = datetime.utcnow()
    out = []
    for node in session.execute(select(Node)).scalars().all():
        snap = ResourceSnapshot(**(node.resources.snapshot or {})) if node.resources else ResourceSnapshot()
        online = node_online(node.heartbeat, now, settings.stale_after_s)
        avail = effective_available(node.resources) if node.resources else None
        out.append(
            {
                "node_id": node.node_id,
                "hostname": node.hostname,
                "os": node.os,
                "arch": node.arch,
                "owner": node.owner,
                "status": "online" if online else node.status,
                "last_seen": node.heartbeat.last_seen.isoformat() if node.heartbeat else None,
                "capabilities": node.capabilities,
                "policy": node.policy,
                "cpu_logical": snap.cpu_logical,
                "cpu_percent": round(snap.cpu_percent, 1),
                "total_ram_mb": round(snap.total_ram_mb, 1),
                "available_ram_mb": round(snap.available_ram_mb, 1),
                "gpus": [g.model_dump() for g in snap.gpus],
                "on_ac_power": snap.on_ac_power,
                "available_to_cluster": {
                    "cpu_cores": round(avail.cpu_cores, 2) if avail else 0,
                    "ram_mb": round(avail.ram_mb, 1) if avail else 0,
                    "free_vram_mb": round(avail.free_vram_mb, 1) if avail else 0,
                },
            }
        )
    return {"nodes": out}


@router.get("/resources/available", tags=["resources"], dependencies=_admin)
def resources_available(
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    now = datetime.utcnow()
    total = {"cpu_cores": 0.0, "ram_mb": 0.0, "free_vram_mb": 0.0}
    per_node = []
    for node in session.execute(select(Node)).scalars().all():
        if not node.resources or not node_online(node.heartbeat, now, settings.stale_after_s):
            continue
        avail = effective_available(node.resources)
        total["cpu_cores"] += avail.cpu_cores
        total["ram_mb"] += avail.ram_mb
        total["free_vram_mb"] += avail.free_vram_mb
        per_node.append(
            {
                "node_id": node.node_id,
                "cpu_cores": round(avail.cpu_cores, 2),
                "ram_mb": round(avail.ram_mb, 1),
                "free_vram_mb": round(avail.free_vram_mb, 1),
            }
        )
    total = {k: round(v, 2) for k, v in total.items()}
    return {"total": total, "per_node": per_node}


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #
@router.post("/tasks", response_model=TaskView, tags=["tasks"], dependencies=_admin)
def create_task(
    sub: TaskSubmission,
    session: Session = Depends(get_session),
):
    task = services.submit_task(session, sub)
    return services.task_to_view(task)


@router.get("/tasks/{task_id}", response_model=TaskView, tags=["tasks"], dependencies=_admin)
def get_task(task_id: str, session: Session = Depends(get_session)):
    task = session.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return services.task_to_view(task)


@router.get("/tasks", tags=["tasks"], dependencies=_admin)
def list_tasks(
    state: str | None = Query(default=None),
    batch_id: str | None = Query(default=None),
    limit: int = Query(default=200, le=2000),
    session: Session = Depends(get_session),
):
    stmt = select(Task).order_by(Task.created_at.desc())
    if state:
        stmt = stmt.where(Task.state == state)
    if batch_id:
        stmt = stmt.where(Task.batch_id == batch_id)
    stmt = stmt.limit(limit)
    tasks = session.execute(stmt).scalars().all()
    return {"tasks": [services.task_to_view(t).model_dump(mode="json") for t in tasks]}


@router.post("/tasks/{task_id}/cancel", response_model=TaskView, tags=["tasks"], dependencies=_admin)
def cancel_task(task_id: str, session: Session = Depends(get_session)):
    task = session.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    if task.state in {s.value for s in (TaskState.succeeded, TaskState.failed, TaskState.cancelled)}:
        return services.task_to_view(task)
    services.release_reservation(session, task_id)
    prev = task.state
    task.state = TaskState.cancelled.value
    task.assigned_node_id = None
    services.record_event(session, task_id=task_id, from_state=prev, to_state=task.state)
    audit.record(session, actor="admin", action="task_cancel", task_id=task_id)
    return services.task_to_view(task)


# --------------------------------------------------------------------------- #
# Worker-facing dispatch (pull model)
# --------------------------------------------------------------------------- #
@router.get("/workers/{node_id}", tags=["workers"], dependencies=_admin)
def get_worker(
    node_id: str,
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    node = session.get(Node, node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="worker not found")
    now = datetime.utcnow()
    running = session.execute(
        select(Task).where(
            Task.assigned_node_id == node_id,
            Task.state.in_([TaskState.reserved.value, TaskState.running.value]),
        )
    ).scalars().all()
    return {
        "node_id": node.node_id,
        "hostname": node.hostname,
        "status": "online" if node_online(node.heartbeat, now, settings.stale_after_s) else node.status,
        "active_tasks": [services.task_to_view(t).model_dump(mode="json") for t in running],
    }


@router.post("/workers/{node_id}/pause", tags=["workers"], dependencies=_admin)
def pause_worker(node_id: str, session: Session = Depends(get_session)):
    """Ask a worker to stop accepting new tasks (running tasks finish).

    The directive is delivered on the worker's next heartbeat; the owner can also
    pause locally via the worker's own policy.
    """
    if session.get(Node, node_id) is None:
        raise HTTPException(status_code=404, detail="worker not found")
    directives.enqueue(node_id, "pause")
    audit.record(session, actor="admin", action="worker_pause", node_id=node_id)
    return {"node_id": node_id, "directive": "pause", "queued": True}


@router.post("/workers/{node_id}/resume", tags=["workers"], dependencies=_admin)
def resume_worker(node_id: str, session: Session = Depends(get_session)):
    """Allow a paused worker to accept tasks again."""
    if session.get(Node, node_id) is None:
        raise HTTPException(status_code=404, detail="worker not found")
    directives.enqueue(node_id, "resume")
    audit.record(session, actor="admin", action="worker_resume", node_id=node_id)
    return {"node_id": node_id, "directive": "resume", "queued": True}


@router.get("/workers/{node_id}/tasks", tags=["workers"])
def pull_tasks(
    node_id: str,
    identity: str = Depends(require_node),
    session: Session = Depends(get_session),
):
    """Worker pulls tasks reserved for it by the scheduler."""
    assert_identity(identity, node_id)
    node = session.get(Node, node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="worker not found")
    reserved = session.execute(
        select(Task).where(
            Task.assigned_node_id == node_id,
            Task.state == TaskState.reserved.value,
        )
    ).scalars().all()
    out = []
    for t in reserved:
        view = services.task_to_view(t).model_dump(mode="json")
        # Hand back resume metadata so a rescheduled task skips completed work.
        cp = session.execute(
            select(TaskCheckpoint)
            .where(TaskCheckpoint.task_id == t.task_id)
            .order_by(TaskCheckpoint.id.desc())
            .limit(1)
        ).scalars().first()
        view["checkpoint"] = cp.marker if cp is not None else None
        out.append(view)
    return {"tasks": out}


@router.post("/tasks/{task_id}/claim", response_model=TaskView, tags=["workers"])
def claim(
    task_id: str,
    claim: TaskClaim,
    identity: str = Depends(require_node),
    session: Session = Depends(get_session),
):
    assert_identity(identity, claim.node_id)
    task = services.claim_task(session, task_id, claim.node_id)
    if task is None:
        raise HTTPException(status_code=409, detail="task not claimable by this node")
    return services.task_to_view(task)


@router.post("/tasks/{task_id}/result", response_model=TaskView, tags=["workers"])
def post_result(
    task_id: str,
    res: TaskResult,
    identity: str = Depends(require_node),
    session: Session = Depends(get_session),
):
    assert_identity(identity, res.node_id)
    task = services.complete_task(
        session,
        task_id=task_id,
        node_id=res.node_id,
        success=res.success,
        result=res.result,
        error=res.error,
    )
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return services.task_to_view(task)


# --------------------------------------------------------------------------- #
# Cluster
# --------------------------------------------------------------------------- #
@router.get("/cluster/summary", response_model=ClusterSummary, tags=["cluster"], dependencies=_admin)
def summary(
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    return services.cluster_summary(session, settings.stale_after_s)


# --------------------------------------------------------------------------- #
# Security administration (blueprint section 14): revoke, permissions, audit
# --------------------------------------------------------------------------- #
@router.post("/nodes/{node_id}/revoke", tags=["security"], dependencies=_admin)
def revoke_node(node_id: str, session: Session = Depends(get_session)):
    """Lock a worker out immediately: its node key stops working, it cannot
    re-enroll, and any tasks stranded on it are recovered."""
    if not services.revoke_node(session, node_id):
        raise HTTPException(status_code=404, detail="node has no credential to revoke")
    return {"node_id": node_id, "revoked": True}


@router.post("/nodes/{node_id}/reinstate", response_model=RegistrationResponse, tags=["security"], dependencies=_admin)
def reinstate_node(
    node_id: str,
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    """Clear a revocation and mint a fresh node key for the worker to re-enroll with."""
    key = services.reinstate_node(session, node_id)
    if key is None:
        raise HTTPException(status_code=404, detail="node has no credential")
    return RegistrationResponse(
        node_id=node_id,
        accepted=True,
        heartbeat_interval_s=settings.heartbeat_interval_s,
        poll_interval_s=settings.poll_interval_s,
        message="reinstated",
        node_key=key,
    )


def _permission_view(node_id: str, perm: WorkerPermission | None) -> WorkerPermissionView:
    if perm is None:
        return WorkerPermissionView(node_id=node_id, enabled=True)
    return WorkerPermissionView(
        node_id=node_id,
        enabled=perm.enabled,
        allowed_task_types=perm.allowed_task_types,
        max_concurrent=perm.max_concurrent,
        note=perm.note,
    )


@router.get("/nodes/{node_id}/permissions", response_model=WorkerPermissionView, tags=["security"], dependencies=_admin)
def get_permissions(node_id: str, session: Session = Depends(get_session)):
    return _permission_view(node_id, session.get(WorkerPermission, node_id))


@router.put("/nodes/{node_id}/permissions", response_model=WorkerPermissionView, tags=["security"], dependencies=_admin)
def set_permissions(
    node_id: str,
    update: WorkerPermissionUpdate,
    session: Session = Depends(get_session),
):
    """Set the controller-side admission policy for a worker: enable/disable it or
    restrict which task types it may run (``allowed_task_types=null`` means all)."""
    perm = services.set_worker_permission(
        session,
        node_id,
        enabled=update.enabled,
        allowed_task_types=update.allowed_task_types,
        allowed_task_types_set=update.allowed_task_types_set,
        max_concurrent=update.max_concurrent,
        max_concurrent_set=update.max_concurrent_set,
        note=update.note,
    )
    return _permission_view(node_id, perm)


@router.get("/audit", tags=["security"], dependencies=_admin)
def list_audit(
    limit: int = Query(default=100, le=1000),
    session: Session = Depends(get_session),
):
    from sqlalchemy import select as _select

    rows = (
        session.execute(_select(AuditLog).order_by(AuditLog.id.desc()).limit(limit))
        .scalars()
        .all()
    )
    return {
        "entries": [
            {
                "id": r.id,
                "at": r.at.isoformat(),
                "actor": r.actor,
                "action": r.action,
                "node_id": r.node_id,
                "task_id": r.task_id,
                "detail": r.detail,
            }
            for r in rows
        ]
    }


@router.get("/audit/verify", tags=["security"], dependencies=_admin)
def verify_audit(session: Session = Depends(get_session)):
    """Recompute the audit hash chain and report whether it is intact."""
    return audit.verify(session)


# --------------------------------------------------------------------------- #
# Shared storage registry (blueprint §13/§15)
# --------------------------------------------------------------------------- #
_STORAGE_KINDS = {"smb", "nfs", "s3", "local"}


@router.get("/storage/volumes", tags=["storage"], dependencies=_admin)
def list_storage(session: Session = Depends(get_session)):
    rows = session.execute(select(StorageVolume).order_by(StorageVolume.name)).scalars().all()
    return {
        "volumes": [
            {"name": v.name, "kind": v.kind, "location": v.location, "note": v.note}
            for v in rows
        ]
    }


@router.put("/storage/volumes/{name}", response_model=StorageVolumeView, tags=["storage"], dependencies=_admin)
def upsert_storage(name: str, body: StorageVolumeUpsert, session: Session = Depends(get_session)):
    """Register (or update) a shared storage volume the cluster can use."""
    if body.kind not in _STORAGE_KINDS:
        raise HTTPException(status_code=422, detail=f"kind must be one of {sorted(_STORAGE_KINDS)}")
    vol = session.get(StorageVolume, name)
    if vol is None:
        vol = StorageVolume(name=name)
        session.add(vol)
    vol.kind = body.kind
    vol.location = body.location
    vol.note = body.note
    session.flush()
    audit.record(session, actor="admin", action="storage_upsert", detail={"name": name, "kind": body.kind})
    return StorageVolumeView(name=name, kind=vol.kind, location=vol.location, note=vol.note)


@router.delete("/storage/volumes/{name}", tags=["storage"], dependencies=_admin)
def delete_storage(name: str, session: Session = Depends(get_session)):
    vol = session.get(StorageVolume, name)
    if vol is None:
        raise HTTPException(status_code=404, detail="volume not found")
    session.delete(vol)
    audit.record(session, actor="admin", action="storage_delete", detail={"name": name})
    return {"name": name, "deleted": True}


# --------------------------------------------------------------------------- #
# Observability: Prometheus metrics + resource-usage history
# --------------------------------------------------------------------------- #
def _metrics_guard(
    authorization: str | None = Header(default=None),
    settings: ControllerSettings = Depends(get_settings),
) -> None:
    """Allow Prometheus to scrape without the admin token only when
    PDCI_METRICS_PUBLIC is set; otherwise require the admin token/session."""
    if settings.metrics_public:
        return
    require_admin(authorization)  # raises 401 if not an admin token/session


@router.get("/metrics", tags=["observability"])
def prometheus_metrics(
    _: None = Depends(_metrics_guard),
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    return PlainTextResponse(
        content=metrics.render(session, settings),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@router.get("/nodes/{node_id}/history", tags=["observability"], dependencies=_admin)
def node_history(
    node_id: str,
    minutes: int = Query(default=60, ge=1, le=10080),
    limit: int = Query(default=500, le=5000),
    session: Session = Depends(get_session),
):
    """Recent resource-usage samples for one node (for charts / drill-down)."""
    since = datetime.utcnow() - timedelta(minutes=minutes)
    rows = (
        session.execute(
            select(ResourceUsageHistory)
            .where(
                ResourceUsageHistory.node_id == node_id,
                ResourceUsageHistory.captured_at >= since,
            )
            .order_by(ResourceUsageHistory.captured_at.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return {
        "node_id": node_id,
        "samples": [
            {
                "at": r.captured_at.isoformat(),
                "cpu_percent": round(r.cpu_percent, 1),
                "available_ram_mb": round(r.available_ram_mb, 1),
                "gpu_util_pct": round(r.gpu_util_pct, 1),
                "net_latency_ms": round(r.net_latency_ms, 1),
            }
            for r in reversed(rows)
        ],
    }


# --------------------------------------------------------------------------- #
# Task checkpoints (blueprint section 12/15): resume long/batch work
# --------------------------------------------------------------------------- #
@router.post("/tasks/{task_id}/checkpoint", tags=["tasks"])
def post_checkpoint(
    task_id: str,
    body: CheckpointRequest,
    identity: str = Depends(require_node),
    session: Session = Depends(get_session),
):
    """A worker (or admin) records resume metadata for a long/batch task, e.g.
    completed batch ids. The latest checkpoint survives worker loss and is handed
    back when the task is rescheduled, so completed work is not repeated."""
    task = session.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    if body.node_id:
        assert_identity(identity, body.node_id)
    session.add(TaskCheckpoint(task_id=task_id, marker=body.marker, location=body.location))
    audit.record(
        session, actor=identity, action="task_checkpoint", task_id=task_id,
        detail={"location": body.location},
    )
    return {"task_id": task_id, "saved": True}


# --------------------------------------------------------------------------- #
# Remote GPU / model serving (blueprint section 10)
# --------------------------------------------------------------------------- #
@router.post("/ai/generate", tags=["ai"], dependencies=_admin)
def ai_generate(body: AiGenerateRequest, settings: ControllerSettings = Depends(get_settings)):
    """Run a text-generation job on a GPU/model worker and wait for the result.

    Submits a typed ``llm_generate`` task (routed by the scheduler to a worker that
    advertises a model backend) and polls until it finishes or ``timeout_s`` elapses.
    For fire-and-forget use, POST ``/tasks`` with ``task_type="llm_generate"`` instead.
    """
    import time as _time

    sub = TaskSubmission(
        task_type="llm_generate",
        payload={
            "prompt": body.prompt,
            "model": body.model,
            "system": body.system,
            "max_tokens": body.max_tokens,
            "temperature": body.temperature,
        },
        requirements=TaskRequirements(
            cpu_cores=body.cpu_cores,
            memory_mb=body.memory_mb,
            requires_gpu=body.require_gpu,
            gpu_vram_mb=body.gpu_vram_mb,
            prefers_node=body.prefers_node,
        ),
        priority=50,
    )
    with session_scope() as s:
        task = services.submit_task(s, sub)
        task_id = task.task_id

    deadline = _time.time() + max(1.0, min(body.timeout_s, 600.0))
    terminal = {s.value for s in (TaskState.succeeded, TaskState.failed, TaskState.cancelled)}
    while _time.time() < deadline:
        with session_scope() as s:
            t = s.get(Task, task_id)
            state = t.state
            result = t.result
            error = t.error
            node = t.assigned_node_id
        if state in terminal:
            if state == TaskState.succeeded.value:
                return {"task_id": task_id, "state": state, "node": node, "result": result}
            raise HTTPException(status_code=502, detail={"task_id": task_id, "state": state, "error": error})
        _time.sleep(0.25)

    raise HTTPException(
        status_code=504,
        detail={
            "task_id": task_id,
            "state": "pending",
            "message": "timed out waiting for a GPU/model worker; poll GET /tasks/{id} for the result",
        },
    )


@router.get("/tasks/{task_id}/checkpoints", tags=["tasks"], dependencies=_admin)
def get_checkpoints(task_id: str, session: Session = Depends(get_session)):
    rows = (
        session.execute(
            select(TaskCheckpoint)
            .where(TaskCheckpoint.task_id == task_id)
            .order_by(TaskCheckpoint.id.desc())
        )
        .scalars()
        .all()
    )
    return {
        "task_id": task_id,
        "checkpoints": [
            {"id": r.id, "marker": r.marker, "location": r.location, "at": r.at.isoformat()}
            for r in rows
        ],
    }
