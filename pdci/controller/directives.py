"""Pending control directives for workers (pause / resume / drain).

An admin action enqueues a directive for a node; the node receives it in its next
heartbeat response and applies it.

Two backends, selected by ``configure(redis_url)``:

* **in-memory** (default) - transient, single controller process.
* **Redis** - shared across processes, so pause/resume works when the controller
  runs with several uvicorn workers or several controller hosts. Enabled by
  setting ``PDCI_REDIS_URL``. If Redis is configured but unreachable we fall back
  to memory (directives are a convenience signal, not durable state) and log it.
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict

log = logging.getLogger("pdci.controller.directives")

_VALID = {"pause", "resume", "drain"}
_KEY_PREFIX = "pdci:directives:"

_lock = threading.Lock()
_pending: dict[str, list[str]] = defaultdict(list)
_redis = None  # redis.Redis client when enabled


def configure(redis_url: str) -> None:
    """Switch to the Redis backend when a URL is given and reachable."""
    global _redis
    _redis = None
    if not redis_url:
        return
    try:
        import redis  # type: ignore

        client = redis.Redis.from_url(redis_url, decode_responses=True)
        client.ping()
        _redis = client
        log.info("directives: using Redis backend")
    except Exception as exc:  # noqa: BLE001 - fall back to memory, never fail closed
        log.warning("directives: Redis unavailable (%s); using in-memory backend", exc)
        _redis = None


def redis_enabled() -> bool:
    return _redis is not None


def enqueue(node_id: str, directive: str) -> None:
    if directive not in _VALID:
        raise ValueError(f"unknown directive {directive!r}; valid: {sorted(_VALID)}")

    if _redis is not None:
        key = _KEY_PREFIX + node_id
        try:
            current = _redis.lrange(key, 0, -1)
            # Collapse contradictory pause/resume signals.
            if directive in ("pause", "resume"):
                kept = [d for d in current if d not in ("pause", "resume")]
                _redis.delete(key)
                if kept:
                    _redis.rpush(key, *kept)
                current = kept
            if directive not in current:
                _redis.rpush(key, directive)
            _redis.expire(key, 300)
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("directives: Redis enqueue failed (%s); using memory", exc)

    with _lock:
        if directive in ("pause", "resume"):
            _pending[node_id] = [d for d in _pending[node_id] if d not in ("pause", "resume")]
        if directive not in _pending[node_id]:
            _pending[node_id].append(directive)


def drain(node_id: str) -> list[str]:
    if _redis is not None:
        key = _KEY_PREFIX + node_id
        try:
            pipe = _redis.pipeline()
            pipe.lrange(key, 0, -1)
            pipe.delete(key)
            out, _ = pipe.execute()
            return list(out)
        except Exception as exc:  # noqa: BLE001
            log.warning("directives: Redis drain failed (%s); using memory", exc)

    with _lock:
        out = _pending.pop(node_id, [])
    return list(out)


def peek(node_id: str) -> list[str]:
    if _redis is not None:
        try:
            return list(_redis.lrange(_KEY_PREFIX + node_id, 0, -1))
        except Exception as exc:  # noqa: BLE001
            log.warning("directives: Redis peek failed (%s); using memory", exc)
    with _lock:
        return list(_pending.get(node_id, []))
