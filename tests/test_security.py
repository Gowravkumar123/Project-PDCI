"""Security-hardening tests: per-worker revocable keys, controller-side worker
permissions, and the tamper-evident audit log (blueprint section 14)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from pdci.config import ControllerSettings
from pdci.controller import audit, db
from pdci.controller.app import create_app
from pdci.controller.db import session_scope
from pdci.controller.models import AuditLog
from pdci.controller.scheduler import schedule_once
from pdci.protocol import ResourceSnapshot


def _make_client(settings):
    db.reset_engine()
    app = create_app(settings)
    return TestClient(app)


def _admin(settings):
    return {"Authorization": f"Bearer {settings.auth_token}"}


def _enroll(settings):
    return {"Authorization": f"Bearer {settings.effective_enrollment_token()}"}


def _node(node_id, key):
    return {"X-PDCI-Node-Id": node_id, "X-PDCI-Node-Key": key}


def _snapshot():
    return ResourceSnapshot(
        cpu_logical=8, cpu_physical=8, cpu_percent=5.0,
        total_ram_mb=16000, available_ram_mb=15000,
    ).model_dump(mode="json")


def _reg(node_id="w1", caps=("prime_count",)):
    return {
        "node_id": node_id, "hostname": node_id, "os": "linux",
        "capabilities": list(caps),
        "policy": {"mode": "idle", "max_cpu_percent": 100, "memory_reserve_mb": 512},
        "resources": _snapshot(),
    }


def _sep_settings(tmp_path):
    """Admin and enrollment tokens are distinct, as on a hardened LAN."""
    return ControllerSettings(
        database_url=f"sqlite:///{tmp_path / 'sec.db'}",
        auth_token="admin-secret",
        enrollment_token="join-secret",
        audit_key="audit-secret",
    )


# --------------------------------------------------------------------------- #
# Enrollment + per-worker node key
# --------------------------------------------------------------------------- #
def test_enrollment_mints_node_key_and_key_authorizes(tmp_path):
    settings = _sep_settings(tmp_path)
    client = _make_client(settings)

    # Enrollment token enrolls and returns a unique node key.
    r = client.post("/api/v1/nodes/register", json=_reg(), headers=_enroll(settings))
    assert r.status_code == 200
    key = r.json()["node_key"]
    assert key and len(key) > 20

    # The node key authorizes worker endpoints (no admin token needed).
    hb = {"node_id": "w1", "status": "online", "resources": _snapshot()}
    assert client.post("/api/v1/nodes/heartbeat", json=hb, headers=_node("w1", key)).status_code == 200

    # A wrong key is rejected.
    assert client.post("/api/v1/nodes/heartbeat", json=hb, headers=_node("w1", "nope")).status_code == 401


def test_enrollment_token_cannot_submit_tasks(tmp_path):
    """The join secret is low privilege: it may enroll but not act as admin."""
    settings = _sep_settings(tmp_path)
    client = _make_client(settings)
    client.post("/api/v1/nodes/register", json=_reg(), headers=_enroll(settings))

    sub = {"task_type": "prime_count", "payload": {}}
    assert client.post("/api/v1/tasks", json=sub, headers=_enroll(settings)).status_code == 401
    assert client.post("/api/v1/tasks", json=sub, headers=_admin(settings)).status_code == 200


def test_node_cannot_impersonate_another_node(tmp_path):
    settings = _sep_settings(tmp_path)
    client = _make_client(settings)
    k1 = client.post("/api/v1/nodes/register", json=_reg("w1"), headers=_enroll(settings)).json()["node_key"]
    client.post("/api/v1/nodes/register", json=_reg("w2"), headers=_enroll(settings))

    # w1's key may not pull w2's tasks.
    r = client.get("/api/v1/workers/w2/tasks", headers=_node("w1", k1))
    assert r.status_code == 403


# --------------------------------------------------------------------------- #
# Revocation
# --------------------------------------------------------------------------- #
def test_revoke_blocks_node_and_prevents_reenroll(tmp_path):
    settings = _sep_settings(tmp_path)
    client = _make_client(settings)
    key = client.post("/api/v1/nodes/register", json=_reg(), headers=_enroll(settings)).json()["node_key"]

    # Admin revokes the node.
    assert client.post("/api/v1/nodes/w1/revoke", headers=_admin(settings)).status_code == 200

    # Its key no longer works...
    hb = {"node_id": "w1", "status": "online", "resources": _snapshot()}
    assert client.post("/api/v1/nodes/heartbeat", json=hb, headers=_node("w1", key)).status_code == 401
    # ...and it cannot re-enroll until reinstated.
    assert client.post("/api/v1/nodes/register", json=_reg(), headers=_enroll(settings)).status_code == 403

    # Reinstating mints a fresh key that works again.
    r = client.post("/api/v1/nodes/w1/reinstate", headers=_admin(settings))
    assert r.status_code == 200
    new_key = r.json()["node_key"]
    assert new_key != key
    r2 = client.post("/api/v1/nodes/register", json=_reg(), headers=_enroll(settings))
    assert r2.status_code == 200


def test_revoked_node_is_ineligible_for_scheduling(tmp_path):
    settings = _sep_settings(tmp_path)
    client = _make_client(settings)
    key = client.post("/api/v1/nodes/register", json=_reg(), headers=_enroll(settings)).json()["node_key"]
    hb = {"node_id": "w1", "status": "online", "resources": _snapshot()}
    client.post("/api/v1/nodes/heartbeat", json=hb, headers=_node("w1", key))

    client.post("/api/v1/nodes/w1/revoke", headers=_admin(settings))
    client.post("/api/v1/tasks", json={"task_type": "prime_count"}, headers=_admin(settings))

    with session_scope() as s:
        assert schedule_once(s, settings) == 0  # nothing placed on a revoked node


# --------------------------------------------------------------------------- #
# Controller-side worker permissions
# --------------------------------------------------------------------------- #
def test_permission_restricts_allowed_task_types(tmp_path):
    settings = _sep_settings(tmp_path)
    client = _make_client(settings)
    key = client.post(
        "/api/v1/nodes/register", json=_reg(caps=("prime_count", "echo")), headers=_enroll(settings)
    ).json()["node_key"]
    hb = {"node_id": "w1", "status": "online", "resources": _snapshot()}
    client.post("/api/v1/nodes/heartbeat", json=hb, headers=_node("w1", key))

    # Admin restricts the node to "echo" only.
    r = client.put(
        "/api/v1/nodes/w1/permissions",
        json={"allowed_task_types": ["echo"], "allowed_task_types_set": True},
        headers=_admin(settings),
    )
    assert r.status_code == 200 and r.json()["allowed_task_types"] == ["echo"]

    # A prime_count task now cannot be placed on w1.
    client.post("/api/v1/tasks", json={"task_type": "prime_count"}, headers=_admin(settings))
    with session_scope() as s:
        assert schedule_once(s, settings) == 0

    # But an echo task can.
    client.post("/api/v1/tasks", json={"task_type": "echo"}, headers=_admin(settings))
    with session_scope() as s:
        assert schedule_once(s, settings) == 1


def test_disabled_node_gets_no_tasks(tmp_path):
    settings = _sep_settings(tmp_path)
    client = _make_client(settings)
    key = client.post("/api/v1/nodes/register", json=_reg(), headers=_enroll(settings)).json()["node_key"]
    hb = {"node_id": "w1", "status": "online", "resources": _snapshot()}
    client.post("/api/v1/nodes/heartbeat", json=hb, headers=_node("w1", key))

    client.put("/api/v1/nodes/w1/permissions", json={"enabled": False}, headers=_admin(settings))
    client.post("/api/v1/tasks", json={"task_type": "prime_count"}, headers=_admin(settings))
    with session_scope() as s:
        assert schedule_once(s, settings) == 0


# --------------------------------------------------------------------------- #
# Tamper-evident audit log
# --------------------------------------------------------------------------- #
def test_audit_chain_records_and_verifies(tmp_path):
    settings = _sep_settings(tmp_path)
    client = _make_client(settings)
    client.post("/api/v1/nodes/register", json=_reg(), headers=_enroll(settings))
    client.post("/api/v1/tasks", json={"task_type": "prime_count"}, headers=_admin(settings))

    entries = client.get("/api/v1/audit", headers=_admin(settings)).json()["entries"]
    actions = {e["action"] for e in entries}
    assert "node_enroll" in actions and "task_submit" in actions

    assert client.get("/api/v1/audit/verify", headers=_admin(settings)).json()["ok"] is True


def test_audit_tampering_is_detected(tmp_path):
    settings = _sep_settings(tmp_path)
    client = _make_client(settings)
    client.post("/api/v1/nodes/register", json=_reg(), headers=_enroll(settings))
    client.post("/api/v1/tasks", json={"task_type": "prime_count"}, headers=_admin(settings))
    assert client.get("/api/v1/audit/verify", headers=_admin(settings)).json()["ok"] is True

    # Tamper with a stored row directly in the database.
    with session_scope() as s:
        row = s.query(AuditLog).order_by(AuditLog.id.asc()).first()
        row.detail = "forged"

    report = client.get("/api/v1/audit/verify", headers=_admin(settings)).json()
    assert report["ok"] is False and "broken_at" in report


def test_audit_key_required_to_forge(tmp_path):
    """An attacker without the audit key cannot recompute a valid entry hash."""
    settings = _sep_settings(tmp_path)
    _make_client(settings)
    with session_scope() as s:
        audit.record(s, actor="admin", action="x")
        row = s.query(AuditLog).order_by(AuditLog.id.desc()).first()
        good = row.entry_hash

    # Recomputing with the wrong key yields a different hash.
    audit.configure("attacker-guess")
    with session_scope() as s:
        from pdci.controller.audit import _compute_hash
        row = s.query(AuditLog).order_by(AuditLog.id.desc()).first()
        forged = _compute_hash(row.prev_hash, row.at, row.actor, row.action, row.node_id, row.task_id, row.detail)
    assert forged != good
    # Restore for any later test in this process.
    audit.configure(settings.effective_audit_key())
