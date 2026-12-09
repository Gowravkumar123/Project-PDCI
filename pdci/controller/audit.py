"""Tamper-evident audit trail (blueprint section 14).

Every security-relevant action is appended to ``audit_log`` as a link in a hash
chain: ``entry_hash = HMAC-SHA256(audit_key, prev_hash + canonical(entry))``.

* Editing, deleting or reordering any row breaks the chain (``verify`` catches it).
* The HMAC key means an attacker with only database access cannot forge or
  rewrite entries without also knowing ``PDCI_AUDIT_KEY``.

The chain computation is serialised with a process-wide lock so concurrent
requests cannot read the same ``prev_hash`` and fork the chain.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import AuditLog

GENESIS = "GENESIS"

_key: bytes = b""
_lock = threading.Lock()


def configure(key: str) -> None:
    global _key
    _key = key.encode("utf-8")


def _normalise_detail(detail: Any) -> str | None:
    if detail is None or isinstance(detail, str):
        return detail
    return json.dumps(detail, sort_keys=True, separators=(",", ":"), default=str)


def _compute_hash(
    prev_hash: str,
    at: datetime,
    actor: str,
    action: str,
    node_id: str | None,
    task_id: str | None,
    detail: str | None,
) -> str:
    canonical = json.dumps(
        {
            "prev": prev_hash,
            "at": at.isoformat(),
            "actor": actor,
            "action": action,
            "node_id": node_id,
            "task_id": task_id,
            "detail": detail,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hmac.new(_key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def record(
    session: Session,
    *,
    actor: str,
    action: str,
    node_id: str | None = None,
    task_id: str | None = None,
    detail: Any = None,
) -> None:
    """Append one entry. Call within the request/transaction that performed the
    action, so a rollback discards the audit entry too."""
    detail_s = _normalise_detail(detail)
    with _lock:
        last = (
            session.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(1))
            .scalars()
            .first()
        )
        prev = last.entry_hash if last is not None else GENESIS
        at = datetime.utcnow()
        entry_hash = _compute_hash(prev, at, actor, action, node_id, task_id, detail_s)
        session.add(
            AuditLog(
                at=at,
                actor=actor,
                action=action,
                node_id=node_id,
                task_id=task_id,
                detail=detail_s,
                prev_hash=prev,
                entry_hash=entry_hash,
            )
        )
        session.flush()


def verify(session: Session) -> dict:
    """Recompute the whole chain. Returns a report dict with ``ok`` and, on
    failure, the id and reason of the first broken link."""
    rows = session.execute(select(AuditLog).order_by(AuditLog.id.asc())).scalars().all()
    prev = GENESIS
    for row in rows:
        if row.prev_hash != prev:
            return {
                "ok": False,
                "entries": len(rows),
                "broken_at": row.id,
                "reason": "prev_hash does not match the previous entry (row inserted, deleted or reordered)",
            }
        expected = _compute_hash(
            prev, row.at, row.actor, row.action, row.node_id, row.task_id, row.detail
        )
        if not hmac.compare_digest(expected, row.entry_hash):
            return {
                "ok": False,
                "entries": len(rows),
                "broken_at": row.id,
                "reason": "entry_hash does not match its contents (row was tampered with)",
            }
        prev = row.entry_hash
    return {"ok": True, "entries": len(rows), "head": prev}
