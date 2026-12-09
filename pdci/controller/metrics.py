"""Prometheus metrics (blueprint section 4: Prometheus + Grafana).

Deliberately dependency-free: we render the Prometheus text exposition format by
hand so the controller needs no extra package and still works offline. Process
counters live here; gauges are computed from the database at scrape time.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..protocol import ResourceSnapshot
from .models import Node, Task

_counters: dict[str, float] = defaultdict(float)
_lock = threading.Lock()


def inc(name: str, amount: float = 1.0) -> None:
    with _lock:
        _counters[name] += amount


def snapshot_counters() -> dict[str, float]:
    with _lock:
        return dict(_counters)


def _line(name: str, value, labels: dict | None = None) -> str:
    if labels:
        inner = ",".join(f'{k}="{_escape(str(v))}"' for k, v in labels.items())
        return f"{name}{{{inner}}} {value}"
    return f"{name} {value}"


def _escape(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


# Counter names we always export (so they appear as 0 before the first event).
_KNOWN_COUNTERS = {
    "pdci_tasks_submitted_total": "counter",
    "pdci_tasks_claimed_total": "counter",
    "pdci_tasks_succeeded_total": "counter",
    "pdci_tasks_failed_total": "counter",
    "pdci_tasks_retried_total": "counter",
    "pdci_login_failures_total": "counter",
    "pdci_nodes_revoked_total": "counter",
}


def render(session: Session, settings) -> str:
    # Imported lazily to avoid a circular import (scheduler -> services -> metrics).
    from .scheduler import effective_available, node_online

    now = datetime.utcnow()
    out: list[str] = []
    counters = snapshot_counters()

    # Process counters.
    for name, kind in _KNOWN_COUNTERS.items():
        out.append(f"# TYPE {name} {kind}")
        out.append(_line(name, int(counters.get(name, 0))))

    # Node + cluster gauges.
    nodes = session.execute(select(Node)).scalars().all()
    online = 0
    cpu_avail_total = 0.0
    ram_avail_total = 0.0
    node_lines: list[str] = []
    for node in nodes:
        is_online = node_online(node.heartbeat, now, settings.stale_after_s)
        if is_online:
            online += 1
        snap = ResourceSnapshot(**(node.resources.snapshot or {})) if node.resources else ResourceSnapshot()
        lbl = {"node": node.node_id}
        node_lines.append(_line("pdci_node_online", 1 if is_online else 0, lbl))
        node_lines.append(_line("pdci_node_cpu_percent", round(snap.cpu_percent, 1), lbl))
        node_lines.append(_line("pdci_node_available_ram_mb", round(snap.available_ram_mb, 1), lbl))
        if node.resources and is_online:
            avail = effective_available(node.resources)
            cpu_avail_total += avail.cpu_cores
            ram_avail_total += avail.ram_mb
            node_lines.append(_line("pdci_node_cluster_cpu_cores", round(avail.cpu_cores, 2), lbl))
            node_lines.append(_line("pdci_node_cluster_ram_mb", round(avail.ram_mb, 1), lbl))

    out.append("# TYPE pdci_nodes_total gauge")
    out.append(_line("pdci_nodes_total", len(nodes)))
    out.append("# TYPE pdci_nodes_online gauge")
    out.append(_line("pdci_nodes_online", online))
    out.append("# TYPE pdci_cluster_cpu_cores_available gauge")
    out.append(_line("pdci_cluster_cpu_cores_available", round(cpu_avail_total, 2)))
    out.append("# TYPE pdci_cluster_ram_mb_available gauge")
    out.append(_line("pdci_cluster_ram_mb_available", round(ram_avail_total, 1)))

    # Tasks by state.
    rows = session.execute(select(Task.state)).scalars().all()
    by_state: dict[str, int] = defaultdict(int)
    for st in rows:
        by_state[st] += 1
    out.append("# TYPE pdci_tasks gauge")
    for state in ("queued", "reserved", "running", "succeeded", "failed", "cancelled", "interrupted"):
        out.append(_line("pdci_tasks", by_state.get(state, 0), {"state": state}))

    if node_lines:
        out.append("# TYPE pdci_node_online gauge")
        out.append("# TYPE pdci_node_cpu_percent gauge")
        out.append("# TYPE pdci_node_available_ram_mb gauge")
        out.extend(node_lines)

    return "\n".join(out) + "\n"
