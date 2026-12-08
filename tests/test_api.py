"""API surface + auth tests (FastAPI TestClient).

The app is used WITHOUT the lifespan context manager so the background
scheduler/reaper threads do not run; placement is driven explicitly where
needed. This keeps the assertions deterministic.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from pdci.controller import db
from pdci.controller.app import create_app
from pdci.controller.db import session_scope
from pdci.controller.scheduler import schedule_once
from pdci.protocol import ResourceSnapshot


def _make_client(settings):
    db.reset_engine()
    app = create_app(settings)
    return TestClient(app), app


def _auth(settings):
    return {"Authorization": f"Bearer {settings.auth_token}"}


def _snapshot():
    return ResourceSnapshot(
        cpu_logical=8, cpu_physical=8, cpu_percent=5.0,
        total_ram_mb=16000, available_ram_mb=15000,
    ).model_dump(mode="json")


def test_auth_required(settings):
    client, _ = _make_client(settings)
    assert client.get("/api/v1/nodes").status_code == 401
    assert client.get("/api/v1/nodes", headers=_auth(settings)).status_code == 200


def test_register_heartbeat_and_list(settings):
    client, _ = _make_client(settings)
    reg = {
        "node_id": "w1", "hostname": "w1", "os": "linux",
        "capabilities": ["prime_count"],
        "policy": {"mode": "idle", "max_cpu_percent": 100, "memory_reserve_mb": 512},
        "resources": _snapshot(),
    }
    r = client.post("/api/v1/nodes/register", json=reg, headers=_auth(settings))
    assert r.status_code == 200 and r.json()["accepted"]

    hb = {"node_id": "w1", "status": "online", "resources": _snapshot()}
    r = client.post("/api/v1/nodes/heartbeat", json=hb, headers=_auth(settings))
    assert r.status_code == 200 and r.json()["acknowledged"]

    r = client.get("/api/v1/nodes", headers=_auth(settings))
    nodes = r.json()["nodes"]
    assert len(nodes) == 1 and nodes[0]["node_id"] == "w1"
    assert nodes[0]["status"] == "online"


def test_heartbeat_unknown_node_404(settings):
    client, _ = _make_client(settings)
    hb = {"node_id": "ghost", "status": "online", "resources": _snapshot()}
    r = client.post("/api/v1/nodes/heartbeat", json=hb, headers=_auth(settings))
    assert r.status_code == 404


def test_full_task_flow(settings):
    client, _ = _make_client(settings)
    reg = {
        "node_id": "w1", "hostname": "w1", "os": "linux",
        "capabilities": ["prime_count"],
        "policy": {"mode": "idle", "max_cpu_percent": 100, "memory_reserve_mb": 512},
        "resources": _snapshot(),
    }
    client.post("/api/v1/nodes/register", json=reg, headers=_auth(settings))

    sub = {"task_type": "prime_count", "payload": {"n": 1000},
           "requirements": {"cpu_cores": 1, "memory_mb": 128, "os": "any"}}
    r = client.post("/api/v1/tasks", json=sub, headers=_auth(settings))
    assert r.status_code == 200
    task_id = r.json()["task_id"]
    assert r.json()["state"] == "queued"

    # Drive the scheduler explicitly.
    with session_scope() as s:
        assert schedule_once(s, settings) == 1

    # Worker pulls, claims, runs, reports.
    r = client.get("/api/v1/workers/w1/tasks", headers=_auth(settings))
    pulled = r.json()["tasks"]
    assert len(pulled) == 1 and pulled[0]["task_id"] == task_id

    r = client.post(f"/api/v1/tasks/{task_id}/claim",
                    json={"node_id": "w1"}, headers=_auth(settings))
    assert r.status_code == 200 and r.json()["state"] == "running"

    result = {"node_id": "w1", "success": True, "result": {"primes": 168}, "duration_s": 0.1}
    r = client.post(f"/api/v1/tasks/{task_id}/result", json=result, headers=_auth(settings))
    assert r.status_code == 200 and r.json()["state"] == "succeeded"

    r = client.get(f"/api/v1/tasks/{task_id}", headers=_auth(settings))
    assert r.json()["result"] == {"primes": 168}


def test_cancel_task(settings):
    client, _ = _make_client(settings)
    sub = {"task_type": "prime_count", "payload": {}}
    r = client.post("/api/v1/tasks", json=sub, headers=_auth(settings))
    task_id = r.json()["task_id"]
    r = client.post(f"/api/v1/tasks/{task_id}/cancel", headers=_auth(settings))
    assert r.status_code == 200 and r.json()["state"] == "cancelled"


def test_cluster_summary(settings):
    client, _ = _make_client(settings)
    r = client.get("/api/v1/cluster/summary", headers=_auth(settings))
    assert r.status_code == 200
    body = r.json()
    assert "nodes_total" in body and "tasks_by_state" in body


def test_pause_resume_directive_flow(settings):
    client, _ = _make_client(settings)
    reg = {
        "node_id": "w1", "hostname": "w1", "os": "linux",
        "capabilities": ["prime_count"],
        "policy": {"mode": "idle", "max_cpu_percent": 100, "memory_reserve_mb": 512},
        "resources": _snapshot(),
    }
    client.post("/api/v1/nodes/register", json=reg, headers=_auth(settings))

    # Pausing an unknown worker 404s.
    assert client.post("/api/v1/workers/ghost/pause", headers=_auth(settings)).status_code == 404

    # Queue a pause; it is delivered on the next heartbeat, then drained.
    assert client.post("/api/v1/workers/w1/pause", headers=_auth(settings)).status_code == 200
    hb = {"node_id": "w1", "status": "online", "resources": _snapshot()}
    r = client.post("/api/v1/nodes/heartbeat", json=hb, headers=_auth(settings))
    assert r.json()["directives"] == ["pause"]
    # Second heartbeat: already drained.
    r = client.post("/api/v1/nodes/heartbeat", json=hb, headers=_auth(settings))
    assert r.json()["directives"] == []

    # Resume works the same way.
    assert client.post("/api/v1/workers/w1/resume", headers=_auth(settings)).status_code == 200
    r = client.post("/api/v1/nodes/heartbeat", json=hb, headers=_auth(settings))
    assert r.json()["directives"] == ["resume"]
