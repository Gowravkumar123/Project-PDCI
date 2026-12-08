"""Scheduler eligibility, scoring and reservation tests."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from pdci.config import ControllerSettings
from pdci.controller import services
from pdci.controller.db import session_scope
from pdci.controller.models import NodeHeartbeat, Task
from pdci.controller.scheduler import (
    check_eligibility,
    effective_available,
    schedule_once,
)
from pdci.protocol import (
    GPUInfo,
    Heartbeat,
    NodeRegistration,
    NodeStatus,
    OSType,
    ParticipationMode,
    ParticipationPolicy,
    ResourceSnapshot,
    TaskRequirements,
    TaskState,
    TaskSubmission,
)


def _register(session, node_id="w1", os=OSType.linux, cores=8, ram=16000,
              mode=ParticipationMode.idle, gpus=None, on_ac=True,
              max_cpu=100.0, reserve=1024.0, cpu_percent=0.0):
    snap = ResourceSnapshot(
        cpu_logical=cores, cpu_physical=cores, cpu_percent=cpu_percent,
        total_ram_mb=ram, available_ram_mb=ram, on_ac_power=on_ac,
        gpus=gpus or [],
    )
    reg = NodeRegistration(
        node_id=node_id, hostname=node_id, os=os,
        capabilities=["prime_count", "sleep", "echo"],
        policy=ParticipationPolicy(mode=mode, max_cpu_percent=max_cpu,
                                   memory_reserve_mb=reserve, allow_gpu=True),
        resources=snap,
    )
    return services.register_node(session, reg)


def test_effective_available_respects_reserve_and_cpu_cap(settings, engine):
    with session_scope() as s:
        node = _register(s, cores=10, ram=8000, max_cpu=50.0, reserve=2000.0)
        avail = effective_available(node.resources)
        # 50% cap of 10 cores = 5 cores available to cluster.
        assert avail.cpu_cores == pytest.approx(5.0, abs=1e-6)
        # 8000 - 2000 reserve = 6000 MB available.
        assert avail.ram_mb == pytest.approx(6000.0, abs=1e-6)


def test_paused_node_is_ineligible(settings, engine):
    with session_scope() as s:
        node = _register(s, mode=ParticipationMode.paused)
        task = services.submit_task(s, TaskSubmission(task_type="prime_count"))
        ok, reason = check_eligibility(task, node, node.resources, datetime.utcnow(), settings)
        assert not ok and "paused" in reason


def test_os_mismatch_is_ineligible(settings, engine):
    with session_scope() as s:
        node = _register(s, os=OSType.linux)
        task = services.submit_task(
            s, TaskSubmission(task_type="prime_count",
                              requirements=TaskRequirements(os=OSType.windows))
        )
        ok, reason = check_eligibility(task, node, node.resources, datetime.utcnow(), settings)
        assert not ok and "os" in reason


def test_insufficient_ram_is_ineligible(settings, engine):
    with session_scope() as s:
        node = _register(s, ram=1000, reserve=512)
        task = services.submit_task(
            s, TaskSubmission(task_type="prime_count",
                              requirements=TaskRequirements(memory_mb=2000))
        )
        ok, reason = check_eligibility(task, node, node.resources, datetime.utcnow(), settings)
        assert not ok and "ram" in reason


def test_gpu_required_but_absent(settings, engine):
    with session_scope() as s:
        node = _register(s, gpus=[])
        task = services.submit_task(
            s, TaskSubmission(task_type="prime_count",
                              requirements=TaskRequirements(requires_gpu=True, gpu_vram_mb=2000))
        )
        ok, reason = check_eligibility(task, node, node.resources, datetime.utcnow(), settings)
        assert not ok and "gpu" in reason


def test_battery_blocks_unless_allowed(settings, engine):
    with session_scope() as s:
        node = _register(s, on_ac=False)
        # allow_on_battery defaults False in ParticipationPolicy
        task = services.submit_task(s, TaskSubmission(task_type="prime_count"))
        ok, reason = check_eligibility(task, node, node.resources, datetime.utcnow(), settings)
        assert not ok and "battery" in reason


def test_schedule_places_task_and_reserves(settings, engine):
    with session_scope() as s:
        _register(s, node_id="w1", cores=8, ram=16000)
        services.submit_task(
            s, TaskSubmission(task_type="prime_count",
                              requirements=TaskRequirements(cpu_cores=2, memory_mb=1000))
        )

    with session_scope() as s:
        placed = schedule_once(s, settings)
        assert placed == 1

    with session_scope() as s:
        task = s.query(Task).first()
        assert task.state == TaskState.reserved.value
        assert task.assigned_node_id == "w1"
        assert task.attempts == 1
        res = services.cluster_summary(s, settings.stale_after_s)
        assert res.tasks_by_state.get("reserved") == 1
        # Reservation recorded on the node.
        node = services.register_node  # noqa: F841
        from pdci.controller.models import NodeResources
        nr = s.get(NodeResources, "w1")
        assert nr.reserved_cpu == pytest.approx(2.0)
        assert nr.reserved_mem_mb == pytest.approx(1000.0)


def test_best_scoring_node_wins(settings, engine):
    with session_scope() as s:
        # Busy node vs idle node; idle should score higher and win.
        _register(s, node_id="busy", cores=8, ram=16000, cpu_percent=80.0)
        _register(s, node_id="idle", cores=8, ram=16000, cpu_percent=0.0)
        services.submit_task(s, TaskSubmission(task_type="prime_count"))

    with session_scope() as s:
        schedule_once(s, settings)

    with session_scope() as s:
        task = s.query(Task).first()
        assert task.assigned_node_id == "idle"


def test_capacity_exhaustion_leaves_tasks_queued(settings, engine):
    with session_scope() as s:
        # 2 cores allowed; three 1-core tasks => only two placed.
        _register(s, node_id="w1", cores=2, ram=16000, max_cpu=100.0)
        for _ in range(3):
            services.submit_task(
                s, TaskSubmission(task_type="prime_count",
                                  requirements=TaskRequirements(cpu_cores=1, memory_mb=100))
            )

    with session_scope() as s:
        placed = schedule_once(s, settings)
        assert placed == 2

    with session_scope() as s:
        states = [t.state for t in s.query(Task).all()]
        assert states.count(TaskState.reserved.value) == 2
        assert states.count(TaskState.queued.value) == 1
