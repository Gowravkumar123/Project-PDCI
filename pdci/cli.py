"""PDCI command-line client:  pdci <command> [options]

A thin, scriptable client over the controller API for interacting with the
cluster from any machine: inspect nodes/resources, submit and watch tasks,
cancel tasks, and pause/resume workers.

Connection (either flag or environment variable):
    --controller / PDCI_CONTROLLER_URL   (default http://127.0.0.1:8080)
    --token      / PDCI_AUTH_TOKEN        (default pdci-dev-token)

Examples:
    pdci summary
    pdci nodes
    pdci submit sleep --seconds 3 --count 10 --watch
    pdci submit prime_count --n 2000000 --count 50 --mem-mb 64 --watch
    pdci submit echo --payload message=hello --payload tries=3
    pdci cancel 1a2b3c4d
    pdci pause DESKTOP-ABC-123     /     pdci resume DESKTOP-ABC-123
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from typing import Any

import httpx


# --------------------------------------------------------------------------- #
# Client helpers
# --------------------------------------------------------------------------- #
def make_client(args) -> httpx.Client:
    base = args.controller or os.environ.get("PDCI_CONTROLLER_URL", "http://127.0.0.1:8080")
    token = args.token or os.environ.get("PDCI_AUTH_TOKEN", "pdci-dev-token")
    return httpx.Client(
        base_url=base,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )


def _die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def _request(client: httpx.Client, method: str, path: str, **kw) -> Any:
    try:
        r = client.request(method, path, **kw)
    except httpx.HTTPError as exc:
        _die(f"cannot reach controller: {exc}")
    if r.status_code == 401:
        _die("unauthorized — check --token / PDCI_AUTH_TOKEN")
    if r.status_code >= 400:
        detail = ""
        try:
            detail = r.json().get("detail", "")
        except Exception:
            detail = r.text[:200]
        _die(f"{r.status_code} {path}: {detail}")
    return r.json()


def _mb(v: float) -> str:
    return f"{v/1024:.1f}GB" if v >= 1024 else f"{int(v)}MB"


def _coerce(value: str) -> Any:
    """Parse a --payload value: JSON first, then int/float/bool, else string."""
    low = value.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none"):
        return None
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return value


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_summary(client, args) -> None:
    s = _request(client, "GET", "/api/v1/cluster/summary")
    print(f"Nodes:    {s['nodes_online']} online / {s['nodes_total']} total")
    print(f"CPU:      {s['total_cpu_logical']} logical cores")
    print(f"RAM:      {_mb(s['available_ram_mb'])} available / {_mb(s['total_ram_mb'])} total")
    print(f"GPUs:     {s['total_gpus']}")
    by = s["tasks_by_state"]
    if by:
        print("Tasks:    " + "  ".join(f"{k}={v}" for k, v in sorted(by.items())))
    else:
        print("Tasks:    none")


def cmd_nodes(client, args) -> None:
    nodes = _request(client, "GET", "/api/v1/nodes")["nodes"]
    if not nodes:
        print("no nodes registered")
        return
    hdr = f"{'NODE':28} {'OS':8} {'STATUS':8} {'CPU%':>5} {'RAM AVAIL':>10} {'CORES*':>7} {'MODE':11} POWER"
    print(hdr)
    print("-" * len(hdr))
    for n in nodes:
        mode = (n.get("policy") or {}).get("mode", "-")
        cores = n["available_to_cluster"]["cpu_cores"]
        power = "AC" if n["on_ac_power"] else "battery"
        print(f"{n['node_id'][:28]:28} {n['os']:8} {n['status']:8} "
              f"{n['cpu_percent']:5.0f} {_mb(n['available_ram_mb']):>10} "
              f"{cores:7.2f} {mode:11} {power}")
    print("\n* CORES = cores currently available to the cluster after owner limits/reservations")


def cmd_resources(client, args) -> None:
    av = _request(client, "GET", "/api/v1/resources/available")
    t = av["total"]
    print(f"Available to cluster:  {t['cpu_cores']:.2f} cores   "
          f"{_mb(t['ram_mb'])} RAM   {_mb(t['free_vram_mb'])} VRAM")
    for n in av["per_node"]:
        print(f"  {n['node_id'][:30]:30} {n['cpu_cores']:6.2f} cores  {_mb(n['ram_mb']):>9} RAM")


def _build_payload(args) -> dict:
    payload: dict[str, Any] = {}
    for item in args.payload or []:
        if "=" not in item:
            _die(f"--payload must be KEY=VALUE, got {item!r}")
        k, v = item.split("=", 1)
        payload[k] = _coerce(v)
    if args.n is not None:
        payload["n"] = args.n
    if args.seconds is not None:
        payload["seconds"] = args.seconds
    if args.message is not None:
        payload["message"] = args.message
    if args.path is not None:
        payload["path"] = args.path
    return payload


def cmd_submit(client, args) -> None:
    payload = _build_payload(args)
    requirements = {
        "cpu_cores": args.cpu,
        "memory_mb": args.mem_mb,
        "requires_gpu": args.requires_gpu,
        "gpu_vram_mb": args.gpu_vram_mb,
        "os": args.os,
    }
    batch_id = args.batch or (f"cli-{uuid.uuid4().hex[:8]}" if args.count > 1 else None)
    ids = []
    for i in range(args.count):
        body = {
            "task_type": args.task_type,
            "payload": {**payload, **({"i": i} if args.count > 1 else {})},
            "requirements": requirements,
            "priority": args.priority,
            "max_retries": args.max_retries,
            "batch_id": batch_id,
        }
        if args.count > 1 and batch_id:
            body["idempotency_key"] = f"{batch_id}:{i}"
        res = _request(client, "POST", "/api/v1/tasks", json=body)
        ids.append(res["task_id"])

    if args.count == 1:
        print(f"submitted task {ids[0]}  ({args.task_type})")
    else:
        print(f"submitted {args.count} '{args.task_type}' tasks as batch {batch_id}")

    if args.watch:
        _watch(client, batch_id=batch_id, task_ids=ids)


def cmd_task(client, args) -> None:
    t = _request(client, "GET", f"/api/v1/tasks/{args.task_id}")
    print(json.dumps(t, indent=2))


def cmd_cancel(client, args) -> None:
    t = _request(client, "POST", f"/api/v1/tasks/{args.task_id}/cancel")
    print(f"task {args.task_id} -> {t['state']}")


def cmd_pause(client, args) -> None:
    _request(client, "POST", f"/api/v1/workers/{args.node_id}/pause")
    print(f"pause queued for {args.node_id} (applies on its next heartbeat)")


def cmd_resume(client, args) -> None:
    _request(client, "POST", f"/api/v1/workers/{args.node_id}/resume")
    print(f"resume queued for {args.node_id} (applies on its next heartbeat)")


def cmd_watch(client, args) -> None:
    _watch(client, batch_id=args.batch, task_ids=None)


def _watch(client, batch_id: str | None, task_ids: list[str] | None) -> None:
    print("watching (Ctrl-C to stop) ...")
    last = None
    start = time.time()
    try:
        while True:
            if batch_id:
                tasks = _request(client, "GET", f"/api/v1/tasks?batch_id={batch_id}&limit=2000")["tasks"]
            else:
                tasks = _request(client, "GET", "/api/v1/tasks?limit=200")["tasks"]
                if task_ids:
                    wanted = set(task_ids)
                    tasks = [t for t in tasks if t["task_id"] in wanted]
            st: dict[str, int] = {}
            for t in tasks:
                st[t["state"]] = st.get(t["state"], 0) + 1
            if st != last:
                elapsed = time.time() - start
                print(f"[{elapsed:6.1f}s] " + "  ".join(f"{k}={v}" for k, v in sorted(st.items())))
                last = dict(st)
            total = len(tasks)
            done = st.get("succeeded", 0) + st.get("failed", 0) + st.get("cancelled", 0)
            if total and done >= total:
                print("done.")
                return
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nstopped watching")


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pdci", description="PDCI cluster client")
    p.add_argument("--controller", default=None, help="controller base URL (or PDCI_CONTROLLER_URL)")
    p.add_argument("--token", default=None, help="bearer token (or PDCI_AUTH_TOKEN)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("summary", help="cluster summary").set_defaults(func=cmd_summary)
    sub.add_parser("nodes", help="list nodes").set_defaults(func=cmd_nodes)
    sub.add_parser("resources", help="available resources").set_defaults(func=cmd_resources)

    s = sub.add_parser("submit", help="submit one or more tasks")
    s.add_argument("task_type", help="e.g. echo, sleep, prime_count, pdf_metadata")
    s.add_argument("--payload", action="append", metavar="KEY=VALUE", help="payload field (repeatable)")
    s.add_argument("--n", type=int, help="shortcut: payload n (prime_count)")
    s.add_argument("--seconds", type=float, help="shortcut: payload seconds (sleep)")
    s.add_argument("--message", help="shortcut: payload message (echo)")
    s.add_argument("--path", help="shortcut: payload path (pdf_metadata, within worker sandbox)")
    s.add_argument("--count", type=int, default=1, help="submit N copies as a batch")
    s.add_argument("--batch", help="explicit batch id")
    s.add_argument("--cpu", type=float, default=1.0, help="declared cpu_cores")
    s.add_argument("--mem-mb", type=float, default=256.0, help="declared memory_mb")
    s.add_argument("--requires-gpu", action="store_true")
    s.add_argument("--gpu-vram-mb", type=float, default=0.0)
    s.add_argument("--os", default="any", choices=["any", "windows", "linux", "macos"])
    s.add_argument("--priority", type=int, default=100)
    s.add_argument("--max-retries", type=int, default=2)
    s.add_argument("--watch", action="store_true", help="follow until complete")
    s.set_defaults(func=cmd_submit)

    t = sub.add_parser("task", help="show one task")
    t.add_argument("task_id")
    t.set_defaults(func=cmd_task)

    c = sub.add_parser("cancel", help="cancel a task")
    c.add_argument("task_id")
    c.set_defaults(func=cmd_cancel)

    w = sub.add_parser("watch", help="watch tasks (optionally a batch)")
    w.add_argument("--batch", help="batch id")
    w.set_defaults(func=cmd_watch)

    pa = sub.add_parser("pause", help="pause a worker (no new tasks)")
    pa.add_argument("node_id")
    pa.set_defaults(func=cmd_pause)

    re = sub.add_parser("resume", help="resume a paused worker")
    re.add_argument("node_id")
    re.set_defaults(func=cmd_resume)

    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    with make_client(args) as client:
        args.func(client, args)


if __name__ == "__main__":
    main()
