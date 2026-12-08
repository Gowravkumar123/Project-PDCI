"""Pending control directives for workers (e.g. pause / resume / drain).

An admin action from the dashboard or CLI enqueues a directive for a node; the
node receives it in its next heartbeat response and applies it. Kept in memory
in the controller process: directives are transient control signals, not durable
state, so they intentionally do not survive a controller restart.
"""

from __future__ import annotations

import threading
from collections import defaultdict

_VALID = {"pause", "resume", "drain"}

_lock = threading.Lock()
_pending: dict[str, list[str]] = defaultdict(list)


def enqueue(node_id: str, directive: str) -> None:
    if directive not in _VALID:
        raise ValueError(f"unknown directive {directive!r}; valid: {sorted(_VALID)}")
    with _lock:
        # Collapse contradictory signals: a new pause/resume supersedes a queued one.
        if directive in ("pause", "resume"):
            _pending[node_id] = [d for d in _pending[node_id] if d not in ("pause", "resume")]
        if directive not in _pending[node_id]:
            _pending[node_id].append(directive)


def drain(node_id: str) -> list[str]:
    with _lock:
        out = _pending.pop(node_id, [])
    return list(out)


def peek(node_id: str) -> list[str]:
    with _lock:
        return list(_pending.get(node_id, []))
