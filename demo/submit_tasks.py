"""PDCI proof-of-concept driver (blueprint section 18).

Submits a batch of independent CPU-bound tasks, watches them run across the
registered workers, and reports throughput. Use it to demonstrate:

  * resource-aware scheduling across multiple workers
  * failure recovery  (kill a worker mid-run; unfinished tasks are rescheduled
    without duplicating completed results)
  * speedup vs a single machine

Usage:
    python demo/submit_tasks.py --tasks 200 --n 300000
    python demo/submit_tasks.py --tasks 200 --n 300000 --baseline

Run with -I is unnecessary; this is first-party code.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import uuid

# Make the project root importable when run as `python demo/submit_tasks.py`.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx


def _payload(args, i: int) -> dict:
    if args.task_type == "sleep":
        return {"seconds": args.seconds, "i": i}
    return {"n": args.n, "i": i}


def submit_batch(client: httpx.Client, args, batch_id: str) -> list[str]:
    ids = []
    for i in range(args.tasks):
        body = {
            "task_type": args.task_type,
            "payload": _payload(args, i),
            "requirements": {
                "cpu_cores": args.cpu,
                "memory_mb": args.mem_mb,
                "os": "any",
            },
            "priority": 100,
            "max_retries": 3,
            "batch_id": batch_id,
            "idempotency_key": f"{batch_id}:{i}",
        }
        r = client.post("/api/v1/tasks", json=body)
        r.raise_for_status()
        ids.append(r.json()["task_id"])
    return ids


def poll_until_done(client: httpx.Client, batch_id: str, total: int) -> dict:
    start = time.time()
    last_done = -1
    while True:
        r = client.get(f"/api/v1/tasks?batch_id={batch_id}&limit=2000")
        r.raise_for_status()
        tasks = r.json()["tasks"]
        states: dict[str, int] = {}
        for t in tasks:
            states[t["state"]] = states.get(t["state"], 0) + 1
        done = states.get("succeeded", 0) + states.get("failed", 0) + states.get("cancelled", 0)
        if done != last_done:
            elapsed = time.time() - start
            print(f"  [{elapsed:6.1f}s] {dict(sorted(states.items()))}  ({done}/{total} final)")
            last_done = done
        if done >= total:
            return {"elapsed": time.time() - start, "states": states, "tasks": tasks}
        time.sleep(1.0)


def main() -> None:
    ap = argparse.ArgumentParser(description="PDCI proof-of-concept task driver")
    ap.add_argument("--controller", default="http://127.0.0.1:8080")
    ap.add_argument("--token", default="pdci-dev-token")
    ap.add_argument("--tasks", type=int, default=100, help="number of tasks to submit")
    ap.add_argument("--task-type", default="prime_count", choices=["prime_count", "sleep"])
    ap.add_argument("--n", type=int, default=300_000, help="prime_count upper bound per task")
    ap.add_argument("--seconds", type=float, default=2.0, help="duration for the 'sleep' task type")
    ap.add_argument("--cpu", type=float, default=1.0, help="declared cpu_cores per task")
    ap.add_argument("--mem-mb", type=float, default=64.0, help="declared memory_mb per task")
    ap.add_argument("--baseline", action="store_true", help="also time the same work locally, serially")
    args = ap.parse_args()

    client = httpx.Client(
        base_url=args.controller,
        headers={"Authorization": f"Bearer {args.token}"},
        timeout=30.0,
    )

    # Confirm cluster is up.
    summary = client.get("/api/v1/cluster/summary").json()
    print(f"Cluster: {summary['nodes_online']} node(s) online, "
          f"{summary['total_cpu_logical']} cores total.\n")
    if summary["nodes_online"] == 0:
        print("No workers online. Start at least one worker first "
              "(python -m pdci.worker.main).")
        return

    batch_id = f"poc-{uuid.uuid4().hex[:8]}"
    desc = f"n={args.n}" if args.task_type == "prime_count" else f"{args.seconds}s each"
    print(f"Submitting {args.tasks} '{args.task_type}' tasks ({desc}) as batch {batch_id} ...")
    submit_batch(client, args, batch_id)

    print("Watching progress (kill a worker now to see recovery):")
    outcome = poll_until_done(client, batch_id, args.tasks)

    succeeded = outcome["states"].get("succeeded", 0)
    failed = outcome["states"].get("failed", 0)
    print(f"\nDistributed run: {args.tasks} tasks in {outcome['elapsed']:.1f}s "
          f"({succeeded} succeeded, {failed} failed).")

    if args.baseline:
        print("\nRunning the same workload locally, serially, for comparison ...")
        from pdci.worker.handlers import run_task  # noqa: WPS433

        t0 = time.time()
        for i in range(args.tasks):
            run_task(args.task_type, _payload(args, i))
        serial = time.time() - t0
        print(f"Single-machine serial run: {serial:.1f}s")
        if outcome["elapsed"] > 0:
            print(f"Speedup: {serial / outcome['elapsed']:.2f}x")

    client.close()


if __name__ == "__main__":
    main()
