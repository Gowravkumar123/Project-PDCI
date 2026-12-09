"""Business logic shared by routes, scheduler and reaper."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..protocol import (
    ClusterSummary,
    Heartbeat,
    NodeRegistration,
    ResourceSnapshot,
    TaskRequirements,
    TaskState,
    TaskSubmission,
    TaskView,
    TERMINAL_STATES,
)
from . import audit, metrics, security
from .models import (
    AuditLog,
    Node,
    NodeCredential,
    NodeHeartbeat,
    NodeResources,
    ResourceUsageHistory,
    Task,
    TaskAssignment,
    TaskEvent,
    WorkerPermission,
)


class NodeRevoked(Exception):
    """Raised when a revoked node tries to re-enroll."""


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #
def record_event(
    session: Session,
    *,
    task_id: str,
    to_state: str,
    from_state: str | None = None,
    node_id: str | None = None,
    detail: str | None = None,
) -> None:
    session.add(
        TaskEvent(
            task_id=task_id,
            from_state=from_state,
            to_state=to_state,
            node_id=node_id,
            detail=detail,
        )
    )


# --------------------------------------------------------------------------- #
# Node registry
# --------------------------------------------------------------------------- #
def register_node(session: Session, reg: NodeRegistration) -> Node:
    # A revoked node may not re-enroll until an admin reinstates it.
    cred = session.get(NodeCredential, reg.node_id)
    if cred is not None and cred.revoked:
        raise NodeRevoked(reg.node_id)

    node = session.get(Node, reg.node_id)
    now = datetime.utcnow()
    if node is None:
        node = Node(node_id=reg.node_id)
        session.add(node)

    node.hostname = reg.hostname
    node.os = reg.os.value
    node.arch = reg.arch
    node.address = reg.address
    node.owner = reg.owner
    node.capabilities = list(reg.capabilities)
    node.policy = reg.policy.model_dump(mode="json")
    node.status = "online"
    node.registered_at = node.registered_at or now

    if node.heartbeat is None:
        node.heartbeat = NodeHeartbeat(node_id=reg.node_id)
    node.heartbeat.last_seen = now
    node.heartbeat.status = "online"

    if node.resources is None:
        node.resources = NodeResources(node_id=reg.node_id)
    node.resources.snapshot = reg.resources.model_dump(mode="json")
    node.resources.updated_at = now
    # Fresh registration clears stale reservations for this node.
    node.resources.reserved_cpu = 0.0
    node.resources.reserved_mem_mb = 0.0
    node.resources.reserved_vram_mb = 0.0

    # Ensure a default admission policy exists (enabled, all task types allowed).
    if session.get(WorkerPermission, reg.node_id) is None:
        session.add(WorkerPermission(node_id=reg.node_id))

    session.flush()
    return node


# --------------------------------------------------------------------------- #
# Per-worker credentials and permissions (blueprint section 14 / 15)
# --------------------------------------------------------------------------- #
def mint_node_key(session: Session, node_id: str) -> str:
    """Create or rotate a node's revocable key. Returns the plaintext once; only
    its hash is stored."""
    key = security.mint_key()
    cred = session.get(NodeCredential, node_id)
    now = datetime.utcnow()
    if cred is None:
        cred = NodeCredential(node_id=node_id, key_hash=security.hash_key(key), enrolled_at=now)
        session.add(cred)
    else:
        cred.key_hash = security.hash_key(key)
        cred.revoked = False
        cred.revoked_at = None
    cred.rotated_at = now
    session.flush()
    return key


def revoke_node(session: Session, node_id: str, *, actor: str = "admin") -> bool:
    """Lock a worker out immediately and recover any tasks stranded on it.

    Returns False if the node has no credential to revoke."""
    cred = session.get(NodeCredential, node_id)
    if cred is None:
        return False
    cred.revoked = True
    cred.revoked_at = datetime.utcnow()
    node = session.get(Node, node_id)
    if node is not None:
        node.status = "offline"
        if node.heartbeat is not None:
            node.heartbeat.status = "offline"
    recovered = requeue_tasks_for_node(session, node_id)
    audit.record(
        session,
        actor=actor,
        action="node_revoke",
        node_id=node_id,
        detail={"tasks_recovered": recovered},
    )
    metrics.inc("pdci_nodes_revoked_total")
    session.flush()
    return True


def reinstate_node(session: Session, node_id: str, *, actor: str = "admin") -> str | None:
    """Clear a revocation and mint a fresh key. Returns the new key, or None."""
    cred = session.get(NodeCredential, node_id)
    if cred is None:
        return None
    key = mint_node_key(session, node_id)  # also clears revoked
    audit.record(session, actor=actor, action="node_reinstate", node_id=node_id)
    return key


def set_worker_permission(
    session: Session,
    node_id: str,
    *,
    enabled: bool | None = None,
    allowed_task_types: list[str] | None = None,
    allowed_task_types_set: bool = False,
    max_concurrent: int | None = None,
    max_concurrent_set: bool = False,
    note: str | None = None,
    actor: str = "admin",
) -> WorkerPermission:
    perm = session.get(WorkerPermission, node_id)
    if perm is None:
        perm = WorkerPermission(node_id=node_id)
        session.add(perm)
    if enabled is not None:
        perm.enabled = enabled
    if allowed_task_types_set:
        perm.allowed_task_types = allowed_task_types
    if max_concurrent_set:
        perm.max_concurrent = max_concurrent
    if note is not None:
        perm.note = note
    session.flush()
    audit.record(
        session,
        actor=actor,
        action="permission_set",
        node_id=node_id,
        detail={
            "enabled": perm.enabled,
            "allowed_task_types": perm.allowed_task_types,
            "max_concurrent": perm.max_concurrent,
        },
    )
    return perm


def apply_heartbeat(session: Session, hb: Heartbeat) -> Node | None:
    node = session.get(Node, hb.node_id)
    if node is None:
        return None

    now = datetime.utcnow()
    if node.heartbeat is None:
        node.heartbeat = NodeHeartbeat(node_id=hb.node_id)
    node.heartbeat.last_seen = now
    node.heartbeat.status = hb.status.value
    node.status = "online"

    if hb.policy is not None:
        node.policy = hb.policy.model_dump(mode="json")

    snap = hb.resources
    if node.resources is None:
        node.resources = NodeResources(node_id=hb.node_id)
    node.resources.snapshot = snap.model_dump(mode="json")
    node.resources.updated_at = now

    # Append to history (sampled every heartbeat).
    gpu_util = max((g.utilization_pct for g in snap.gpus), default=0.0)
    session.add(
        ResourceUsageHistory(
            node_id=hb.node_id,
            cpu_percent=snap.cpu_percent,
            available_ram_mb=snap.available_ram_mb,
            gpu_util_pct=gpu_util,
            net_latency_ms=snap.net_latency_ms or 0.0,
        )
    )
    session.flush()
    return node


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #
def submit_task(session: Session, sub: TaskSubmission) -> Task:
    # Idempotency: if a non-failed task with the same key exists, return it.
    if sub.idempotency_key:
        existing = session.execute(
            select(Task).where(Task.idempotency_key == sub.idempotency_key)
        ).scalars().first()
        if existing is not None and existing.state != TaskState.failed.value:
            return existing

    task = Task(
        task_id=uuid.uuid4().hex,
        task_type=sub.task_type,
        state=TaskState.queued.value,
        priority=sub.priority,
        payload=sub.payload,
        requirements=sub.requirements.model_dump(mode="json"),
        max_retries=sub.max_retries,
        idempotency_key=sub.idempotency_key,
        batch_id=sub.batch_id,
    )
    session.add(task)
    record_event(
        session,
        task_id=task.task_id,
        from_state=TaskState.submitted.value,
        to_state=TaskState.queued.value,
        detail=f"type={sub.task_type}",
    )
    audit.record(
        session,
        actor="admin",
        action="task_submit",
        task_id=task.task_id,
        detail={"type": sub.task_type, "priority": sub.priority},
    )
    metrics.inc("pdci_tasks_submitted_total")
    session.flush()
    return task


def claim_task(session: Session, task_id: str, node_id: str) -> Task | None:
    """Worker moves a reserved task to running."""
    task = session.get(Task, task_id)
    if task is None or task.assigned_node_id != node_id:
        return None
    if task.state != TaskState.reserved.value:
        return None
    # Defence in depth: a revoked node cannot claim even a task it was assigned.
    cred = session.get(NodeCredential, node_id)
    if cred is not None and cred.revoked:
        return None
    prev = task.state
    task.state = TaskState.running.value
    record_event(
        session, task_id=task_id, from_state=prev, to_state=task.state, node_id=node_id
    )
    audit.record(session, actor=node_id, action="task_claim", task_id=task_id, node_id=node_id)
    metrics.inc("pdci_tasks_claimed_total")
    session.flush()
    return task


def release_reservation(session: Session, task_id: str, node_id: str | None = None) -> None:
    """Release a node's reserved capacity for a task (completion/cancel/loss)."""
    assignments = session.execute(
        select(TaskAssignment).where(
            TaskAssignment.task_id == task_id, TaskAssignment.active.is_(True)
        )
    ).scalars().all()
    for a in assignments:
        if node_id is not None and a.node_id != node_id:
            continue
        res = session.get(NodeResources, a.node_id)
        if res is not None:
            res.reserved_cpu = max(0.0, res.reserved_cpu - a.reserved_cpu)
            res.reserved_mem_mb = max(0.0, res.reserved_mem_mb - a.reserved_mem_mb)
            res.reserved_vram_mb = max(0.0, res.reserved_vram_mb - a.reserved_vram_mb)
        a.active = False
        a.released_at = datetime.utcnow()


def complete_task(
    session: Session,
    task_id: str,
    node_id: str,
    success: bool,
    result: dict | None,
    error: str | None,
) -> Task | None:
    task = session.get(Task, task_id)
    if task is None:
        return None
    if task.state in {s.value for s in TERMINAL_STATES}:
        return task  # already finished (dedupe late/duplicate results)

    release_reservation(session, task_id, node_id)
    prev = task.state

    if success:
        task.state = TaskState.succeeded.value
        task.result = result
        task.error = None
        metrics.inc("pdci_tasks_succeeded_total")
    else:
        if task.attempts <= task.max_retries:
            metrics.inc("pdci_tasks_retried_total")
            # Retry on another worker.
            task.state = TaskState.queued.value
            task.assigned_node_id = None
            task.error = error
            record_event(
                session,
                task_id=task_id,
                from_state=prev,
                to_state=task.state,
                node_id=node_id,
                detail=f"retry after failure: {error}",
            )
            audit.record(
                session, actor=node_id, action="task_retry", task_id=task_id, node_id=node_id
            )
            session.flush()
            return task
        task.state = TaskState.failed.value
        task.error = error
        metrics.inc("pdci_tasks_failed_total")

    record_event(
        session, task_id=task_id, from_state=prev, to_state=task.state, node_id=node_id
    )
    audit.record(
        session,
        actor=node_id,
        action="task_result",
        task_id=task_id,
        node_id=node_id,
        detail={"success": success, "state": task.state},
    )
    session.flush()
    return task


def requeue_tasks_for_node(session: Session, node_id: str) -> int:
    """Recover tasks stranded on a lost worker (reaper path).

    Reserved/running tasks become interrupted and are requeued (or failed if out
    of retries). Completed tasks are untouched, so results are never duplicated.
    """
    stranded = session.execute(
        select(Task).where(
            Task.assigned_node_id == node_id,
            Task.state.in_([TaskState.reserved.value, TaskState.running.value]),
        )
    ).scalars().all()

    count = 0
    for task in stranded:
        release_reservation(session, task.task_id, node_id)
        prev = task.state
        record_event(
            session,
            task_id=task.task_id,
            from_state=prev,
            to_state=TaskState.interrupted.value,
            node_id=node_id,
            detail="worker lost",
        )
        task.assigned_node_id = None
        if task.attempts <= task.max_retries:
            task.state = TaskState.queued.value
        else:
            task.state = TaskState.failed.value
            task.error = "worker lost and retries exhausted"
        count += 1
    if count:
        session.flush()
    return count


# --------------------------------------------------------------------------- #
# Views
# --------------------------------------------------------------------------- #
def task_to_view(task: Task) -> TaskView:
    return TaskView(
        task_id=task.task_id,
        task_type=task.task_type,
        state=TaskState(task.state),
        priority=task.priority,
        payload=task.payload or {},
        requirements=TaskRequirements(**(task.requirements or {})),
        assigned_node_id=task.assigned_node_id,
        attempts=task.attempts,
        max_retries=task.max_retries,
        result=task.result,
        error=task.error,
        batch_id=task.batch_id,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


def cluster_summary(session: Session, stale_after_s: int) -> ClusterSummary:
    from datetime import timedelta

    now = datetime.utcnow()
    nodes = session.execute(select(Node)).scalars().all()

    online = 0
    total_cpu = 0
    total_ram = 0.0
    avail_ram = 0.0
    total_gpus = 0

    for node in nodes:
        hb = node.heartbeat
        is_online = hb is not None and (now - hb.last_seen) <= timedelta(seconds=stale_after_s)
        if is_online:
            online += 1
        if node.resources and node.resources.snapshot:
            snap = ResourceSnapshot(**node.resources.snapshot)
            total_cpu += snap.cpu_logical
            total_ram += snap.total_ram_mb
            if is_online:
                avail_ram += snap.available_ram_mb
            total_gpus += len(snap.gpus)

    rows = session.execute(select(Task.state)).scalars().all()
    by_state: dict[str, int] = {}
    for st in rows:
        by_state[st] = by_state.get(st, 0) + 1

    return ClusterSummary(
        nodes_total=len(nodes),
        nodes_online=online,
        total_cpu_logical=total_cpu,
        total_ram_mb=round(total_ram, 1),
        available_ram_mb=round(avail_ram, 1),
        total_gpus=total_gpus,
        tasks_by_state=by_state,
    )
