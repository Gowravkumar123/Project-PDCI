"""Typed task handlers (the Python runtime).

A handler is a plain function ``(payload: dict) -> dict``. Workers advertise the
handler names they support as their capabilities, and the controller only
schedules a task to a worker that has the matching handler. There is no
arbitrary-code or shell path - this is the "authenticated, typed jobs" model
from the blueprint's security section.

Add your own handlers with the ``@handler`` decorator.
"""

from __future__ import annotations

import csv as _csv
import gzip
import hashlib
import math
import os
import platform
import shutil
import time
from collections.abc import Callable

HandlerFn = Callable[[dict], dict]

_REGISTRY: dict[str, HandlerFn] = {}


def handler(name: str) -> Callable[[HandlerFn], HandlerFn]:
    def deco(fn: HandlerFn) -> HandlerFn:
        _REGISTRY[name] = fn
        return fn

    return deco


def get_handler(name: str) -> HandlerFn | None:
    return _REGISTRY.get(name)


def registered_handlers() -> list[str]:
    return sorted(_REGISTRY)


def run_task(task_type: str, payload: dict) -> dict:
    """Entry point executed inside the worker process pool.

    Top-level (module scope) so ``ProcessPoolExecutor`` can pickle it on
    Windows (spawn start method). Re-imports populate ``_REGISTRY`` in the child.
    """
    fn = get_handler(task_type)
    if fn is None:
        raise RuntimeError(f"no registered handler for task type '{task_type}'")
    result = fn(payload or {})
    if not isinstance(result, dict):
        return {"value": result}
    return result


# --------------------------------------------------------------------------- #
# Built-in handlers
# --------------------------------------------------------------------------- #
@handler("echo")
def _echo(payload: dict) -> dict:
    return {"echo": payload, "host": platform.node()}


@handler("sleep")
def _sleep(payload: dict) -> dict:
    """Sleep for payload['seconds']; handy for scheduling/recovery demos."""
    seconds = float(payload.get("seconds", 1.0))
    time.sleep(seconds)
    return {"slept_s": seconds, "host": platform.node()}


@handler("prime_count")
def _prime_count(payload: dict) -> dict:
    """CPU-bound: count primes <= n. Deterministic work for speedup benchmarks."""
    n = int(payload.get("n", 100_000))
    if n < 2:
        return {"n": n, "primes": 0}
    sieve = bytearray([1]) * (n + 1)
    sieve[0] = sieve[1] = 0
    for i in range(2, int(math.isqrt(n)) + 1):
        if sieve[i]:
            sieve[i * i :: i] = bytearray(len(sieve[i * i :: i]))
    count = sum(sieve)
    return {"n": n, "primes": count, "host": platform.node()}


def _data_dir() -> str:
    """The worker's filesystem sandbox root (shared via env to pool children)."""
    return os.path.realpath(os.environ.get("PDCI_WORKER_DATA_DIR", "./pdci_data"))


def _allowed_roots() -> list[str]:
    """Directories a task may touch: the local sandbox, plus an optional shared
    storage mount (an SMB/NFS share every worker mounts at the same place), so
    inputs/outputs can live on a NAS and any worker can reach them."""
    roots = [_data_dir()]
    shared = os.environ.get("PDCI_WORKER_SHARED_DIR", "").strip()
    if shared:
        roots.append(os.path.realpath(shared))
    return roots


def resolve_in_sandbox(path: str) -> str:
    """Resolve ``path`` and confine it to the worker data dir (or the shared mount).

    Relative paths are taken relative to the data dir. Absolute paths and any
    ``..`` traversal are allowed only if they still resolve inside an allowed
    root. Raises ``PermissionError`` otherwise. This enforces the blueprint's
    "restrict each job's filesystem access" rule so a task cannot read arbitrary
    files on the owner's machine.
    """
    roots = _allowed_roots()
    base = roots[0]
    candidate = path if os.path.isabs(path) else os.path.join(base, path)
    real = os.path.realpath(candidate)
    for root in roots:
        try:
            if os.path.commonpath([root, real]) == root:
                return real
        except ValueError:
            continue  # e.g. different drive on Windows
    raise PermissionError(f"path escapes worker sandbox/shared storage: {path!r}")


@handler("pdf_metadata")
def _pdf_metadata(payload: dict) -> dict:
    """Extract basic metadata/page count from a PDF (blueprint PoC workload).

    The path is confined to the worker's data dir. Requires pypdf; degrades to a
    clear error if it is not installed so the rest of the system still runs.
    """
    path = payload.get("path")
    if not path:
        raise ValueError("pdf_metadata requires 'path'")
    path = resolve_in_sandbox(str(path))
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("pypdf not installed; `pip install pypdf`") from exc

    reader = PdfReader(path)
    meta = reader.metadata or {}
    return {
        "path": path,
        "pages": len(reader.pages),
        "title": str(meta.get("/Title", "")) if meta else "",
        "author": str(meta.get("/Author", "")) if meta else "",
        "host": platform.node(),
    }


# --------------------------------------------------------------------------- #
# Useful task pack  (real workloads, not demos)
#
# These keep the typed-job security model: each is an explicit, reviewed
# function. File handlers confine paths to the worker sandbox; the network
# handler caps what it reads. Add your own alongside them.
# --------------------------------------------------------------------------- #
@handler("http_fetch")
def _http_fetch(payload: dict) -> dict:
    """Fetch a URL and report status/size/title. Good for bulk link-checking or
    lightweight scraping fanned out across machines.

    payload: {"url": str, "timeout"?: float, "max_bytes"?: int}
    Note: fetches run from the worker's network. On a private cluster that is
    fine; do not expose this to untrusted submitters (SSRF to internal hosts).
    """
    import re
    import httpx

    url = payload.get("url")
    if not url:
        raise ValueError("http_fetch requires 'url'")
    timeout = float(payload.get("timeout", 15.0))
    max_bytes = int(payload.get("max_bytes", 2_000_000))

    t0 = time.time()
    with httpx.Client(follow_redirects=True, timeout=timeout) as c:
        r = c.get(url)
        content = r.content[:max_bytes]
    elapsed_ms = round((time.time() - t0) * 1000, 1)

    title = ""
    ctype = r.headers.get("content-type", "")
    if "html" in ctype.lower():
        m = re.search(rb"<title[^>]*>(.*?)</title>", content, re.I | re.S)
        if m:
            title = m.group(1).decode("utf-8", "replace").strip()[:200]

    return {
        "url": str(r.url),
        "status": r.status_code,
        "ok": r.is_success,
        "bytes": len(content),
        "content_type": ctype,
        "title": title,
        "elapsed_ms": elapsed_ms,
        "host": platform.node(),
    }


@handler("hash_file")
def _hash_file(payload: dict) -> dict:
    """Compute a checksum of a file in the sandbox (dedup / integrity checks).

    payload: {"path": str, "algo"?: "sha256"|"md5"|...}
    """
    path = payload.get("path")
    if not path:
        raise ValueError("hash_file requires 'path'")
    algo = str(payload.get("algo", "sha256"))
    real = resolve_in_sandbox(str(path))
    try:
        h = hashlib.new(algo)
    except ValueError as exc:
        raise ValueError(f"unknown hash algorithm {algo!r}") from exc

    size = 0
    with open(real, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
            size += len(chunk)
    return {"path": real, "algo": algo, "digest": h.hexdigest(), "bytes": size,
            "host": platform.node()}


@handler("word_count")
def _word_count(payload: dict) -> dict:
    """Count lines/words/characters in a text file in the sandbox.

    payload: {"path": str, "encoding"?: str}
    """
    path = payload.get("path")
    if not path:
        raise ValueError("word_count requires 'path'")
    real = resolve_in_sandbox(str(path))
    enc = str(payload.get("encoding", "utf-8"))
    lines = words = chars = 0
    with open(real, "r", encoding=enc, errors="replace") as f:
        for line in f:
            lines += 1
            words += len(line.split())
            chars += len(line)
    return {"path": real, "lines": lines, "words": words, "chars": chars,
            "host": platform.node()}


@handler("csv_stats")
def _csv_stats(payload: dict) -> dict:
    """Summarise a CSV in the sandbox: row count, columns, and numeric stats.

    payload: {"path": str, "column"?: str, "delimiter"?: str}
    If 'column' is given, stats are only for that column; otherwise every column
    that is fully numeric is summarised.
    """
    path = payload.get("path")
    if not path:
        raise ValueError("csv_stats requires 'path'")
    real = resolve_in_sandbox(str(path))
    delim = str(payload.get("delimiter", ","))
    want = payload.get("column")

    rows = 0
    numeric: dict[str, list[float]] = {}
    non_numeric: set[str] = set()
    headers: list[str] = []
    with open(real, "r", encoding="utf-8", errors="replace", newline="") as f:
        reader = _csv.DictReader(f, delimiter=delim)
        headers = reader.fieldnames or []
        cols = [want] if want else headers
        for row in reader:
            rows += 1
            for col in cols:
                if col is None or col in non_numeric:
                    continue
                val = (row.get(col) or "").strip()
                if val == "":
                    continue
                try:
                    numeric.setdefault(col, []).append(float(val))
                except ValueError:
                    non_numeric.add(col)
                    numeric.pop(col, None)

    stats = {}
    for col, vals in numeric.items():
        if not vals:
            continue
        n = len(vals)
        stats[col] = {
            "count": n,
            "sum": round(sum(vals), 6),
            "min": min(vals),
            "max": max(vals),
            "mean": round(sum(vals) / n, 6),
        }
    return {"path": real, "rows": rows, "columns": headers, "numeric_stats": stats,
            "host": platform.node()}


@handler("gzip_file")
def _gzip_file(payload: dict) -> dict:
    """Gzip-compress a file in the sandbox; report the compression ratio.

    payload: {"path": str}  ->  writes <path>.gz
    """
    path = payload.get("path")
    if not path:
        raise ValueError("gzip_file requires 'path'")
    real = resolve_in_sandbox(str(path))
    out = real + ".gz"
    with open(real, "rb") as src, gzip.open(out, "wb") as dst:
        shutil.copyfileobj(src, dst)
    before = os.path.getsize(real)
    after = os.path.getsize(out)
    return {"path": real, "output": out, "bytes_in": before, "bytes_out": after,
            "ratio": round(after / before, 4) if before else 0.0,
            "host": platform.node()}


@handler("image_thumbnail")
def _image_thumbnail(payload: dict) -> dict:
    """Make a thumbnail of an image in the sandbox (bulk image processing).

    payload: {"path": str, "size"?: [w, h]}. Requires Pillow (install the
    'images' extra); degrades to a clear error if it is missing.
    """
    path = payload.get("path")
    if not path:
        raise ValueError("image_thumbnail requires 'path'")
    real = resolve_in_sandbox(str(path))
    size = payload.get("size", [256, 256])
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Pillow not installed; `pip install pillow`") from exc

    with Image.open(real) as img:
        img.thumbnail((int(size[0]), int(size[1])))
        stem, _ext = os.path.splitext(real)
        out = f"{stem}.thumb.png"
        img.save(out, "PNG")
        w, h = img.size
    return {"path": real, "output": out, "width": w, "height": h,
            "host": platform.node()}


# --------------------------------------------------------------------------- #
# Remote GPU / model serving (blueprint section 10). Registered only when the
# worker opts in (PDCI_WORKER_ENABLE_LLM) so non-GPU workers never advertise -
# and so never get scheduled - LLM task types they cannot serve.
# --------------------------------------------------------------------------- #
def _llm_enabled() -> bool:
    return os.environ.get("PDCI_WORKER_ENABLE_LLM", "").strip().lower() in ("1", "true", "yes", "on")


if _llm_enabled():
    from . import llm as _llm

    @handler("llm_generate")
    def _llm_generate(payload: dict) -> dict:
        return _llm.generate(payload)

    @handler("llm_embed")
    def _llm_embed(payload: dict) -> dict:
        return _llm.embed(payload)

    @handler("llm_models")
    def _llm_models(payload: dict) -> dict:
        return _llm.list_models(payload)


# --------------------------------------------------------------------------- #
# S3-compatible object storage (blueprint §13), registered only when the worker
# opts in (PDCI_WORKER_ENABLE_S3) and has boto3 + credentials configured.
# --------------------------------------------------------------------------- #
def _s3_enabled() -> bool:
    return os.environ.get("PDCI_WORKER_ENABLE_S3", "").strip().lower() in ("1", "true", "yes", "on")


if _s3_enabled():
    from . import objectstore as _obj

    @handler("s3_get")
    def _s3_get(payload: dict) -> dict:
        return _obj.get(payload)

    @handler("s3_put")
    def _s3_put(payload: dict) -> dict:
        return _obj.put(payload)

    @handler("s3_list")
    def _s3_list(payload: dict) -> dict:
        return _obj.list_objects(payload)

    @handler("s3_stat")
    def _s3_stat(payload: dict) -> dict:
        return _obj.stat(payload)
