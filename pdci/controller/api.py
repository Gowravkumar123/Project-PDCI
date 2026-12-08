"""HTTP API surface (blueprint section 16).

All endpoints require the shared bearer token. Note there is deliberately no
endpoint that accepts an arbitrary shell command: tasks are typed submissions
dispatched only after validation and reservation.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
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
    TaskState,
    TaskSubmission,
    TaskView,
)
from .db import get_session
from .models import Node, Task
from .scheduler import effective_available, node_online
from .security import require_token
from . import directives, services

router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_token)])


def get_settings() -> ControllerSettings:  # overridden in app factory
    raise RuntimeError("settings dependency not configured")


# --------------------------------------------------------------------------- #
# Nodes
# --------------------------------------------------------------------------- #
@router.post("/nodes/register", response_model=RegistrationResponse, tags=["nodes"])
def register(
    reg: NodeRegistration,
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    services.register_node(session, reg)
    return RegistrationResponse(
        node_id=reg.node_id,
        accepted=True,
        heartbeat_interval_s=settings.heartbeat_interval_s,
        poll_interval_s=settings.poll_interval_s,
        message="registered",
    )


@router.post("/nodes/heartbeat", response_model=HeartbeatResponse, tags=["nodes"])
def heartbeat(
    hb: Heartbeat,
    session: Session = Depends(get_session),
):
    node = services.apply_heartbeat(session, hb)
    if node is None:
        raise HTTPException(status_code=404, detail="unknown node; register first")
    pending = directives.drain(hb.node_id)
    return HeartbeatResponse(acknowledged=True, directives=pending)


@router.get("/nodes", tags=["nodes"])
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


@router.get("/resources/available", tags=["resources"])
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
@router.post("/tasks", response_model=TaskView, tags=["tasks"])
def create_task(
    sub: TaskSubmission,
    session: Session = Depends(get_session),
):
    task = services.submit_task(session, sub)
    return services.task_to_view(task)


@router.get("/tasks/{task_id}", response_model=TaskView, tags=["tasks"])
def get_task(task_id: str, session: Session = Depends(get_session)):
    task = session.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return services.task_to_view(task)


@router.get("/tasks", tags=["tasks"])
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


@router.post("/tasks/{task_id}/cancel", response_model=TaskView, tags=["tasks"])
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
    return services.task_to_view(task)


# --------------------------------------------------------------------------- #
# Worker-facing dispatch (pull model)
# --------------------------------------------------------------------------- #
@router.get("/workers/{node_id}", tags=["workers"])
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


@router.post("/workers/{node_id}/pause", tags=["workers"])
def pause_worker(node_id: str, session: Session = Depends(get_session)):
    """Ask a worker to stop accepting new tasks (running tasks finish).

    The directive is delivered on the worker's next heartbeat; the owner can also
    pause locally via the worker's own policy.
    """
    if session.get(Node, node_id) is None:
        raise HTTPException(status_code=404, detail="worker not found")
    directives.enqueue(node_id, "pause")
    return {"node_id": node_id, "directive": "pause", "queued": True}


@router.post("/workers/{node_id}/resume", tags=["workers"])
def resume_worker(node_id: str, session: Session = Depends(get_session)):
    """Allow a paused worker to accept tasks again."""
    if session.get(Node, node_id) is None:
        raise HTTPException(status_code=404, detail="worker not found")
    directives.enqueue(node_id, "resume")
    return {"node_id": node_id, "directive": "resume", "queued": True}


@router.get("/workers/{node_id}/tasks", tags=["workers"])
def pull_tasks(node_id: str, session: Session = Depends(get_session)):
    """Worker pulls tasks reserved for it by the scheduler."""
    node = session.get(Node, node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="worker not found")
    reserved = session.execute(
        select(Task).where(
            Task.assigned_node_id == node_id,
            Task.state == TaskState.reserved.value,
        )
    ).scalars().all()
    return {"tasks": [services.task_to_view(t).model_dump(mode="json") for t in reserved]}


@router.post("/tasks/{task_id}/claim", response_model=TaskView, tags=["workers"])
def claim(task_id: str, claim: TaskClaim, session: Session = Depends(get_session)):
    task = services.claim_task(session, task_id, claim.node_id)
    if task is None:
        raise HTTPException(status_code=409, detail="task not claimable by this node")
    return services.task_to_view(task)


@router.post("/tasks/{task_id}/result", response_model=TaskView, tags=["workers"])
def post_result(task_id: str, res: TaskResult, session: Session = Depends(get_session)):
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
@router.get("/cluster/summary", response_model=ClusterSummary, tags=["cluster"])
def summary(
    session: Session = Depends(get_session),
    settings: ControllerSettings = Depends(get_settings),
):
    return services.cluster_summary(session, settings.stale_after_s)
