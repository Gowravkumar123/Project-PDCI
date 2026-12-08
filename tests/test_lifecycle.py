"""Task lifecycle: completion, retry, recovery, idempotency."""

from __future__ import annotations

from datetime import datetime, timedelta

from pdci.controller import services
from pdci.controller.db import session_scope
from pdci.controller.models import NodeHeartbeat, NodeResources, Task
from pdci.controller.scheduler import schedule_once
from pdci.protocol import (
    NodeRegistration,
    OSType,
    ParticipationPolicy,
    ResourceSnapshot,
    TaskState,
    TaskSubmission,
)


def _register(session, node_id="w1"):
    snap = ResourceSnapshot(cpu_logical=8, cpu_physical=8, total_ram_mb=16000,
                            available_ram_mb=16000)
    reg = NodeRegistration(node_id=node_id, hostname=node_id, os=OSType.linux,
                           capabilities=["prime_count"],
                           policy=ParticipationPolicy(max_cpu_percent=100.0, memory_reserve_mb=512),
                           resources=snap)
    return services.register_node(session, reg)


def test_successful_completion_releases_reservation(settings, engine):
    with session_scope() as s:
        _register(s)
        services.submit_task(s, TaskSubmission(task_type="prime_count"))
    with session_scope() as s:
        schedule_once(s, settings)
    with session_scope() as s:
        task = s.query(Task).first()
        services.claim_task(s, task.task_id, "w1")
        services.complete_task(s, task.task_id, "w1", True, {"primes": 25}, None)
    with session_scope() as s:
        task = s.query(Task).first()
        assert task.state == TaskState.succeeded.value
        assert task.result == {"primes": 25}
        nr = s.get(NodeResources, "w1")
        assert nr.reserved_cpu == 0.0


def test_failure_retries_then_fails(settings, engine):
    with session_scope() as s:
        _register(s)
        services.submit_task(
            s, TaskSubmission(task_type="prime_count", max_retries=1)
        )
    # attempt 1
    with session_scope() as s:
        schedule_once(s, settings)
    with session_scope() as s:
        task = s.query(Task).first()
        services.complete_task(s, task.task_id, "w1", False, None, "boom")
        assert task.state == TaskState.queued.value  # requeued for retry
    # attempt 2 -> exhausted
    with session_scope() as s:
        schedule_once(s, settings)
    with session_scope() as s:
        task = s.query(Task).first()
        services.complete_task(s, task.task_id, "w1", False, None, "boom again")
        assert task.state == TaskState.failed.value


def test_worker_loss_recovers_tasks(settings, engine):
    with session_scope() as s:
        _register(s)
        services.submit_task(s, TaskSubmission(task_type="prime_count", max_retries=3))
    with session_scope() as s:
        schedule_once(s, settings)
        task = s.query(Task).first()
        services.claim_task(s, task.task_id, "w1")
        assert task.state == TaskState.running.value

    # Worker is lost -> recover its tasks.
    with session_scope() as s:
        recovered = services.requeue_tasks_for_node(s, "w1")
        assert recovered == 1
    with session_scope() as s:
        task = s.query(Task).first()
        assert task.state == TaskState.queued.value
        assert task.assigned_node_id is None
        nr = s.get(NodeResources, "w1")
        assert nr.reserved_cpu == 0.0  # reservation released


def test_completed_task_not_recovered(settings, engine):
    """A result that arrives for an already-finished task is ignored (no dup)."""
    with session_scope() as s:
        _register(s)
        services.submit_task(s, TaskSubmission(task_type="prime_count"))
    with session_scope() as s:
        schedule_once(s, settings)
        task = s.query(Task).first()
        services.complete_task(s, task.task_id, "w1", True, {"ok": 1}, None)
    with session_scope() as s:
        task = s.query(Task).first()
        # Late duplicate result must not overwrite or re-run.
        services.complete_task(s, task.task_id, "w1", True, {"ok": 2}, None)
        assert task.result == {"ok": 1}
        assert task.state == TaskState.succeeded.value


def test_idempotency_key_dedupes_submission(settings, engine):
    with session_scope() as s:
        t1 = services.submit_task(s, TaskSubmission(task_type="prime_count", idempotency_key="k1"))
        t2 = services.submit_task(s, TaskSubmission(task_type="prime_count", idempotency_key="k1"))
        assert t1.task_id == t2.task_id
        assert s.query(Task).count() == 1
