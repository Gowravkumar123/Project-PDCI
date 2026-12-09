"""S3-compatible object storage for durable task artifacts (blueprint §13).

A worker with ``PDCI_WORKER_ENABLE_S3=true`` can move files between its sandbox
and an S3-compatible bucket (AWS S3, MinIO, Backblaze B2, ...). This gives durable
shared inputs/outputs independent of which worker runs a task.

Security model is preserved:
* Only typed jobs (``s3_get``/``s3_put``/``s3_list``/``s3_stat``), never arbitrary code.
* Local paths are confined to the worker sandbox via ``resolve_in_sandbox``.
* Credentials come from ``PDCI_WORKER_S3_*`` env (or the standard AWS chain) and
  are never logged.

Requires boto3 (``pip install "pdci[s3]"``); degrades to a clear error if missing.
"""

from __future__ import annotations

import os
import platform

from .handlers import resolve_in_sandbox


def _cfg() -> dict:
    return {
        "endpoint_url": os.environ.get("PDCI_WORKER_S3_ENDPOINT_URL", "") or None,
        "region": os.environ.get("PDCI_WORKER_S3_REGION", "") or None,
        "access_key": os.environ.get("PDCI_WORKER_S3_ACCESS_KEY_ID", "") or None,
        "secret_key": os.environ.get("PDCI_WORKER_S3_SECRET_ACCESS_KEY", "") or None,
        "default_bucket": os.environ.get("PDCI_WORKER_S3_BUCKET", ""),
    }


def _client():
    try:
        import boto3  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError('boto3 not installed; `pip install "pdci[s3]"`') from exc
    cfg = _cfg()
    return boto3.client(
        "s3",
        endpoint_url=cfg["endpoint_url"],
        region_name=cfg["region"],
        aws_access_key_id=cfg["access_key"],
        aws_secret_access_key=cfg["secret_key"],
    )


def _bucket(payload: dict) -> str:
    bucket = payload.get("bucket") or _cfg()["default_bucket"]
    if not bucket:
        raise ValueError("no bucket given and PDCI_WORKER_S3_BUCKET is not set")
    return bucket


def get(payload: dict) -> dict:
    """Download an object into the sandbox. payload: {key, dest, bucket?}."""
    key = payload.get("key")
    dest = payload.get("dest")
    if not key or not dest:
        raise ValueError("s3_get requires 'key' and 'dest'")
    real = resolve_in_sandbox(str(dest))
    os.makedirs(os.path.dirname(real) or ".", exist_ok=True)
    bucket = _bucket(payload)
    _client().download_file(bucket, key, real)
    size = os.path.getsize(real)
    return {"bucket": bucket, "key": key, "dest": real, "bytes": size, "host": platform.node()}


def put(payload: dict) -> dict:
    """Upload a sandbox file to the bucket. payload: {path, key, bucket?}."""
    path = payload.get("path")
    key = payload.get("key")
    if not path or not key:
        raise ValueError("s3_put requires 'path' and 'key'")
    real = resolve_in_sandbox(str(path))
    if not os.path.isfile(real):
        raise FileNotFoundError(f"no such file in sandbox: {path!r}")
    bucket = _bucket(payload)
    _client().upload_file(real, bucket, key)
    return {"bucket": bucket, "key": key, "path": real,
            "bytes": os.path.getsize(real), "host": platform.node()}


def list_objects(payload: dict) -> dict:
    """List object keys. payload: {prefix?, bucket?, max?}."""
    bucket = _bucket(payload)
    prefix = payload.get("prefix", "")
    max_keys = int(payload.get("max", 1000))
    resp = _client().list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=max_keys)
    keys = [
        {"key": o["Key"], "bytes": o["Size"], "last_modified": o["LastModified"].isoformat()}
        for o in resp.get("Contents", [])
    ]
    return {"bucket": bucket, "prefix": prefix, "count": len(keys), "objects": keys,
            "host": platform.node()}


def stat(payload: dict) -> dict:
    """Head an object. payload: {key, bucket?}."""
    key = payload.get("key")
    if not key:
        raise ValueError("s3_stat requires 'key'")
    bucket = _bucket(payload)
    head = _client().head_object(Bucket=bucket, Key=key)
    return {
        "bucket": bucket, "key": key,
        "bytes": head.get("ContentLength"),
        "etag": head.get("ETag", "").strip('"'),
        "content_type": head.get("ContentType"),
        "host": platform.node(),
    }
