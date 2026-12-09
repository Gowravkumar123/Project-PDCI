"""Resource-aware scheduler (blueprint section 8).

Two stages:

* Stage A - eligibility filters: hard requirements that must all pass.
* Stage B - candidate scoring: a weighted, normalised score over the eligible
  nodes; the best score wins.

Reservations are made atomically (a process-wide lock serialises placement
decisions) before dispatch, and the reserved capacity is tracked on the node so
two tasks cannot be promised the same RAM/CPU/VRAM.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import ControllerSettings
from ..protocol import (
    OSType,
    ParticipationMode,
    ResourceSnapshot,
    TaskRequirements,
    TaskState,
)
from .models import (
    Node,
    NodeCredential,
    NodeHeartbeat,
    NodeResources,
    Task,
    WorkerPermission,
)
from .services import record_event

# Serialise placement so reservations cannot race (safe for SQLite + threads).
_placement_lock = threading.Lock()


@dataclass
class Available:
    cpu_cores: float
    ram_mb: float
    free_vram_mb: float


def node_online(hb: NodeHeartbeat | None, now: datetime, stale_after_s: int) -> bool:
    if hb is None:
        return False
    return (now - hb.last_seen) <= timedelta(seconds=stale_after_s)


def _policy(node: Node):
    from ..protocol import ParticipationPolicy

    return ParticipationPolicy(**(node.policy or {}))


def effective_available(res: NodeResources) -> Available:
    """Capacity available to the cluster right now, after owner reserves and
    existing reservations."""
    snap = ResourceSnapshot(**(res.snapshot or {}))
    policy = None
    if res.node is not None:
        policy = _policy(res.node)

    max_cpu_pct = policy.max_cpu_percent if policy else 50.0
    mem_reserve = policy.memory_reserve_mb if policy else 2048.0

    logical = max(snap.cpu_logical, 1)
    # Cores the owner lets the cluster use, minus what's already reserved.
    cluster_cap_cores = logical * (max_cpu_pct / 100.0)
    # Cores physically free right now given current utilisation.
    free_by_util = logical * (1.0 - min(snap.cpu_percent, 100.0) / 100.0)
    cpu_avail = max(0.0, min(cluster_cap_cores, free_by_util) - res.reserved_cpu)

    ram_avail = max(0.0, snap.available_ram_mb - mem_reserve - res.reserved_mem_mb)

    free_vram = 0.0
    if snap.gpus:
        free_vram = max(g.free_vram_mb for g in snap.gpus)
    free_vram = max(0.0, free_vram - res.reserved_vram_mb)

    return Available(cpu_cores=cpu_avail, ram_mb=ram_avail, free_vram_mb=free_vram)


def check_eligibility(
    task: Task,
    node: Node,
    res: NodeResources,
    now: datetime,
    settings: ControllerSettings,
    session: Session | None = None,
) -> tuple[bool, str]:
    """Stage A. Returns (eligible, reason-if-not).

    When ``session`` is given, the controller-side security policy is also
    enforced: a revoked node, or one the admin disabled or restricted to other
    task types, is ineligible. (Unit tests call without a session to check the
    pure resource filters.)"""
    req = TaskRequirements(**(task.requirements or {}))
    snap = ResourceSnapshot(**(res.snapshot or {}))
    policy = _policy(node)

    hb = node.heartbeat
    if not node_online(hb, now, settings.stale_after_s):
        return False, "offline/stale"

    # Controller-side admission policy (revocation + admin permissions).
    if session is not None:
        cred = session.get(NodeCredential, node.node_id)
        if cred is not None and cred.revoked:
            return False, "node revoked"
        perm = session.get(WorkerPermission, node.node_id)
        if perm is not None:
            if not perm.enabled:
                return False, "node disabled by admin"
            if perm.allowed_task_types is not None and task.task_type not in perm.allowed_task_types:
                return False, "task type not permitted for this node by admin"

    if policy.mode == ParticipationMode.paused:
        return False, "owner paused"

    # Capability / permitted task types
    if node.capabilities and task.task_type not in node.capabilities:
        return False, f"no handler for '{task.task_type}'"
    if policy.allowed_task_types is not None and task.task_type not in policy.allowed_task_types:
        return False, "task type not permitted by owner"

    # OS / arch
    if req.os != OSType.any and req.os.value != node.os:
        return False, f"os mismatch (need {req.os.value}, is {node.os})"

    # Power state
    if not snap.on_ac_power and not policy.allow_on_battery:
        return False, "on battery, not permitted"

    avail = effective_available(res)

    if req.cpu_cores > avail.cpu_cores + 1e-6:
        return False, f"insufficient cpu ({avail.cpu_cores:.2f} < {req.cpu_cores})"
    if req.memory_mb > avail.ram_mb + 1e-6:
        return False, f"insufficient ram ({avail.ram_mb:.0f}MB < {req.memory_mb}MB)"
    if req.disk_mb > snap.free_disk_mb + 1e-6:
        return False, "insufficient disk"

    if req.requires_gpu:
        if not policy.allow_gpu:
            return False, "gpu not permitted by owner"
        if not snap.gpus:
            return False, "no gpu present"
        if req.gpu_vram_mb > avail.free_vram_mb + 1e-6:
            return False, f"insufficient vram ({avail.free_vram_mb:.0f}MB)"

    return True, "ok"


def score_node(
    task: Task, node: Node, res: NodeResources, settings: ControllerSettings
) -> float:
    """Stage B. Returns a 0..1 suitability score."""
    req = TaskRequirements(**(task.requirements or {}))
    snap = ResourceSnapshot(**(res.snapshot or {}))
    policy = _policy(node)
    avail = effective_available(res)

    logical = max(snap.cpu_logical, 1)
    total_ram = max(snap.total_ram_mb, 1.0)

    s_cpu = min(1.0, avail.cpu_cores / logical)
    s_mem = min(1.0, avail.ram_mb / total_ram)

    if req.requires_gpu and snap.gpus:
        total_vram = max((max(g.total_vram_mb for g in snap.gpus)), 1.0)
        s_gpu = min(1.0, avail.free_vram_mb / total_vram)
    else:
        s_gpu = 1.0  # neutral when the task does not need a GPU

    latency = snap.net_latency_ms
    s_net = 0.9 if latency is None else 1.0 / (1.0 + latency / 50.0)

    s_loc = 1.0 if (req.prefers_node and req.prefers_node == node.node_id) else 0.4

    if not snap.on_ac_power:
        s_pow = 0.4
    elif policy.mode in (ParticipationMode.idle, ParticipationMode.performance):
        s_pow = 1.0
    else:
        s_pow = 0.75

    return (
        settings.w_cpu * s_cpu
        + settings.w_memory * s_mem
        + settings.w_gpu * s_gpu
        + settings.w_network * s_net
        + settings.w_locality * s_loc
        + settings.w_power * s_pow
    )


def _reserve(task: Task, node: Node, res: NodeResources, session: Session) -> None:
    from .models import TaskAssignment

    req = TaskRequirements(**(task.requirements or {}))
    res.reserved_cpu += req.cpu_cores
    res.reserved_mem_mb += req.memory_mb
    if req.requires_gpu:
        res.reserved_vram_mb += req.gpu_vram_mb
    res.updated_at = datetime.utcnow()

    task.attempts += 1
    prev = task.state
    task.assigned_node_id = node.node_id
    task.state = TaskState.reserved.value

    session.add(
        TaskAssignment(
            task_id=task.task_id,
            node_id=node.node_id,
            attempt=task.attempts,
            reserved_cpu=req.cpu_cores,
            reserved_mem_mb=req.memory_mb,
            reserved_vram_mb=req.gpu_vram_mb if req.requires_gpu else 0.0,
            active=True,
        )
    )
    record_event(
        session,
        task_id=task.task_id,
        from_state=prev,
        to_state=TaskState.reserved.value,
        node_id=node.node_id,
        detail=f"attempt {task.attempts}",
    )


def schedule_once(session: Session, settings: ControllerSettings) -> int:
    """Place as many queued tasks as current capacity allows.

    Returns the number of tasks placed this tick.
    """
    now = datetime.utcnow()
    placed = 0

    with _placement_lock:
        queued = (
            session.execute(
                select(Task)
                .where(Task.state == TaskState.queued.value)
                .order_by(Task.priority.asc(), Task.created_at.asc())
            )
            .scalars()
            .all()
        )
        if not queued:
            return 0

        # Load candidate nodes once; reservation mutations update them in-session.
        nodes = session.execute(select(Node)).scalars().all()

        for task in queued:
            best_node: Node | None = None
            best_res: NodeResources | None = None
            best_score = -1.0

            for node in nodes:
                res = node.resources
                if res is None:
                    continue
                ok, _reason = check_eligibility(task, node, res, now, settings, session)
                if not ok:
                    continue
                sc = score_node(task, node, res, settings)
                if sc > best_score:
                    best_score, best_node, best_res = sc, node, res

            if best_node is not None and best_res is not None:
                _reserve(task, best_node, best_res, session)
                placed += 1

        if placed:
            session.flush()

    return placed
