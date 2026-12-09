"""Admin login + observability (metrics, history, checkpoints)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from pdci.config import ControllerSettings
from pdci.controller import db, metrics
from pdci.controller.app import create_app
from pdci.controller.db import session_scope
from pdci.controller.scheduler import schedule_once
from pdci.protocol import ResourceSnapshot


def _client(settings):
    db.reset_engine()
    return TestClient(create_app(settings))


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


def _base(tmp_path, **extra):
    return ControllerSettings(
        database_url=f"sqlite:///{tmp_path / 'obs.db'}",
        auth_token="admin-secret",
        enrollment_token="join-secret",
        audit_key="audit-secret",
        **extra,
    )


def _enroll_node(client, settings, node_id="w1", caps=("prime_count",)):
    key = client.post("/api/v1/nodes/register", json=_reg(node_id, caps), headers=_enroll(settings)).json()["node_key"]
    hb = {"node_id": node_id, "status": "online", "resources": _snapshot()}
    client.post("/api/v1/nodes/heartbeat", json=hb, headers=_node(node_id, key))
    return key


# --------------------------------------------------------------------------- #
# Admin login
# --------------------------------------------------------------------------- #
def test_login_disabled_by_default(tmp_path):
    settings = _base(tmp_path)
    client = _client(settings)
    assert client.get("/api/v1/auth/config").json()["login_enabled"] is False
    assert client.post("/api/v1/auth/login", json={"username": "x", "password": "y"}).status_code == 400


def test_login_success_and_session_grants_admin(tmp_path):
    settings = _base(tmp_path, admin_username="admin", admin_password="s3cret")
    client = _client(settings)

    assert client.get("/api/v1/auth/config").json()["login_enabled"] is True

    # Wrong password rejected.
    assert client.post("/api/v1/auth/login", json={"username": "admin", "password": "nope"}).status_code == 401

    # Correct login returns a session token that authorizes admin endpoints.
    r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "s3cret"})
    assert r.status_code == 200
    token = r.json()["token"]
    sess = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/auth/me", headers=sess).status_code == 200
    assert client.get("/api/v1/nodes", headers=sess).status_code == 200

    # A tampered session token is rejected.
    bad = {"Authorization": f"Bearer {token[:-3]}xyz"}
    assert client.get("/api/v1/nodes", headers=bad).status_code == 401


def test_login_with_password_hash(tmp_path):
    from pdci.controller.security import hash_password

    settings = _base(tmp_path, admin_username="root", admin_password_hash=hash_password("hunter2"))
    client = _client(settings)
    assert client.post("/api/v1/auth/login", json={"username": "root", "password": "hunter2"}).status_code == 200
    assert client.post("/api/v1/auth/login", json={"username": "root", "password": "wrong"}).status_code == 401


# --------------------------------------------------------------------------- #
# Prometheus metrics
# --------------------------------------------------------------------------- #
def test_metrics_requires_admin_then_exposes(tmp_path):
    settings = _base(tmp_path)
    client = _client(settings)
    # Default: not public.
    assert client.get("/api/v1/metrics").status_code == 401

    before = metrics.snapshot_counters().get("pdci_tasks_submitted_total", 0)
    _enroll_node(client, settings)
    client.post("/api/v1/tasks", json={"task_type": "prime_count"}, headers=_admin(settings))

    r = client.get("/api/v1/metrics", headers=_admin(settings))
    assert r.status_code == 200
    assert "pdci_nodes_total" in r.text
    assert 'pdci_tasks{state="queued"}' in r.text

    after = metrics.snapshot_counters().get("pdci_tasks_submitted_total", 0)
    assert after == before + 1


def test_metrics_public_toggle(tmp_path):
    settings = _base(tmp_path, metrics_public=True)
    client = _client(settings)
    assert client.get("/api/v1/metrics").status_code == 200


# --------------------------------------------------------------------------- #
# Resource-usage history
# --------------------------------------------------------------------------- #
def test_node_history_returns_samples(tmp_path):
    settings = _base(tmp_path)
    client = _client(settings)
    key = _enroll_node(client, settings)
    # A couple more heartbeats produce more history rows.
    hb = {"node_id": "w1", "status": "online", "resources": _snapshot()}
    client.post("/api/v1/nodes/heartbeat", json=hb, headers=_node("w1", key))

    r = client.get("/api/v1/nodes/w1/history", headers=_admin(settings))
    assert r.status_code == 200
    assert len(r.json()["samples"]) >= 1
    assert "cpu_percent" in r.json()["samples"][0]


# --------------------------------------------------------------------------- #
# Task checkpoints
# --------------------------------------------------------------------------- #
def test_checkpoint_saved_and_returned_on_pull(tmp_path):
    settings = _base(tmp_path)
    client = _client(settings)
    key = _enroll_node(client, settings)

    tid = client.post(
        "/api/v1/tasks", json={"task_type": "prime_count"}, headers=_admin(settings)
    ).json()["task_id"]
    with session_scope() as s:
        assert schedule_once(s, settings) == 1

    # Worker records a checkpoint (completed batches), then it is handed back on pull.
    r = client.post(
        f"/api/v1/tasks/{tid}/checkpoint",
        json={"node_id": "w1", "marker": {"done_batches": [0, 1, 2]}},
        headers=_node("w1", key),
    )
    assert r.status_code == 200

    pulled = client.get("/api/v1/workers/w1/tasks", headers=_node("w1", key)).json()["tasks"]
    assert pulled[0]["checkpoint"] == {"done_batches": [0, 1, 2]}

    # Admin can list the checkpoint history.
    cps = client.get(f"/api/v1/tasks/{tid}/checkpoints", headers=_admin(settings)).json()["checkpoints"]
    assert cps and cps[0]["marker"] == {"done_batches": [0, 1, 2]}
