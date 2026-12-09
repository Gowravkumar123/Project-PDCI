"""Shared storage: object-store handlers, shared-mount sandbox, volume registry."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from pdci.config import ControllerSettings
from pdci.controller import db
from pdci.controller.app import create_app
from pdci.worker import handlers, objectstore


# --------------------------------------------------------------------------- #
# Object store (S3) handlers with a fake boto3 client
# --------------------------------------------------------------------------- #
class _FakeS3:
    def __init__(self):
        self.uploaded = []

    def upload_file(self, path, bucket, key):
        self.uploaded.append((path, bucket, key))

    def download_file(self, bucket, key, dest):
        with open(dest, "wb") as f:
            f.write(b"downloaded-bytes")

    def list_objects_v2(self, Bucket, Prefix="", MaxKeys=1000):
        return {"Contents": [{"Key": "a.txt", "Size": 3, "LastModified": datetime(2026, 1, 1)}]}

    def head_object(self, Bucket, Key):
        return {"ContentLength": 42, "ETag": '"abc"', "ContentType": "text/plain"}


def test_s3_put(tmp_path, monkeypatch):
    monkeypatch.setenv("PDCI_WORKER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PDCI_WORKER_S3_BUCKET", "mybucket")
    f = tmp_path / "out.txt"
    f.write_text("hello")
    fake = _FakeS3()
    monkeypatch.setattr(objectstore, "_client", lambda: fake)

    out = objectstore.put({"path": "out.txt", "key": "results/out.txt"})
    assert out["bucket"] == "mybucket" and out["key"] == "results/out.txt"
    assert out["bytes"] == 5
    assert fake.uploaded and fake.uploaded[0][1:] == ("mybucket", "results/out.txt")


def test_s3_get(tmp_path, monkeypatch):
    monkeypatch.setenv("PDCI_WORKER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PDCI_WORKER_S3_BUCKET", "mybucket")
    monkeypatch.setattr(objectstore, "_client", lambda: _FakeS3())

    out = objectstore.get({"key": "in.txt", "dest": "inputs/in.txt"})
    assert out["bytes"] == len(b"downloaded-bytes")
    assert (tmp_path / "inputs" / "in.txt").read_bytes() == b"downloaded-bytes"


def test_s3_list_and_stat(tmp_path, monkeypatch):
    monkeypatch.setenv("PDCI_WORKER_S3_BUCKET", "mybucket")
    monkeypatch.setattr(objectstore, "_client", lambda: _FakeS3())
    lst = objectstore.list_objects({"prefix": ""})
    assert lst["count"] == 1 and lst["objects"][0]["key"] == "a.txt"
    st = objectstore.stat({"key": "a.txt"})
    assert st["bytes"] == 42 and st["etag"] == "abc"


def test_s3_requires_bucket(monkeypatch):
    monkeypatch.delenv("PDCI_WORKER_S3_BUCKET", raising=False)
    monkeypatch.setattr(objectstore, "_client", lambda: _FakeS3())
    with pytest.raises(ValueError):
        objectstore.list_objects({})


def test_s3_handlers_registered_only_when_enabled(monkeypatch):
    import importlib

    monkeypatch.setenv("PDCI_WORKER_ENABLE_S3", "true")
    importlib.reload(handlers)
    try:
        for h in ("s3_get", "s3_put", "s3_list", "s3_stat"):
            assert h in handlers.registered_handlers()
    finally:
        monkeypatch.delenv("PDCI_WORKER_ENABLE_S3", raising=False)
        importlib.reload(handlers)
    assert "s3_get" not in handlers.registered_handlers()


# --------------------------------------------------------------------------- #
# Shared-mount sandbox
# --------------------------------------------------------------------------- #
def test_shared_dir_is_an_allowed_root(tmp_path, monkeypatch):
    local = tmp_path / "local"
    shared = tmp_path / "shared"
    outside = tmp_path / "outside"
    for d in (local, shared, outside):
        d.mkdir()
    (shared / "data.csv").write_text("x")
    monkeypatch.setenv("PDCI_WORKER_DATA_DIR", str(local))
    monkeypatch.setenv("PDCI_WORKER_SHARED_DIR", str(shared))

    # A file on the shared mount resolves fine...
    resolved = handlers.resolve_in_sandbox(str(shared / "data.csv"))
    assert resolved.endswith("data.csv")
    # ...but something outside both roots is still rejected.
    with pytest.raises(PermissionError):
        handlers.resolve_in_sandbox(str(outside / "secret"))


# --------------------------------------------------------------------------- #
# Storage-volume registry (controller)
# --------------------------------------------------------------------------- #
def _client(tmp_path):
    settings = ControllerSettings(
        database_url=f"sqlite:///{tmp_path / 'stor.db'}", auth_token="admin-secret"
    )
    db.reset_engine()
    return TestClient(create_app(settings))


def _admin():
    return {"Authorization": "Bearer admin-secret"}


def test_storage_volume_registry_crud(tmp_path):
    client = _client(tmp_path)

    # Register an SMB share and an S3 bucket.
    r = client.put(
        "/api/v1/storage/volumes/nas",
        json={"kind": "smb", "location": "\\\\nas\\pdci", "note": "household NAS"},
        headers=_admin(),
    )
    assert r.status_code == 200 and r.json()["kind"] == "smb"
    client.put(
        "/api/v1/storage/volumes/artifacts",
        json={"kind": "s3", "location": "s3://pdci-artifacts"},
        headers=_admin(),
    )

    vols = client.get("/api/v1/storage/volumes", headers=_admin()).json()["volumes"]
    assert {v["name"] for v in vols} == {"nas", "artifacts"}

    # Invalid kind rejected.
    assert client.put(
        "/api/v1/storage/volumes/bad", json={"kind": "ftp", "location": "x"}, headers=_admin()
    ).status_code == 422

    # Delete.
    assert client.delete("/api/v1/storage/volumes/nas", headers=_admin()).status_code == 200
    assert client.delete("/api/v1/storage/volumes/nope", headers=_admin()).status_code == 404
    vols = client.get("/api/v1/storage/volumes", headers=_admin()).json()["volumes"]
    assert {v["name"] for v in vols} == {"artifacts"}


def test_storage_requires_admin(tmp_path):
    client = _client(tmp_path)
    assert client.get("/api/v1/storage/volumes").status_code == 401
