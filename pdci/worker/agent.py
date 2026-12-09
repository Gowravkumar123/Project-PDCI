"""Worker agent lifecycle (blueprint section 6).

Responsibilities:
* register with the controller and advertise capabilities + owner policy
* send heartbeats with fresh telemetry
* pull tasks reserved for this node, claim them, execute them, upload results

Execution model: CPU-bound handlers run in a ``ProcessPoolExecutor`` so a single
worker genuinely uses multiple cores (and multiple workers use multiple
machines). Only typed, registered handlers run - never arbitrary code.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ProcessPoolExecutor

import httpx

from ..config import WorkerSettings
from ..protocol import (
    Heartbeat,
    NodeRegistration,
    NodeStatus,
    ParticipationMode,
    ParticipationPolicy,
    TaskResult,
)
from . import collectors
from .handlers import registered_handlers, run_task

log = logging.getLogger("pdci.worker")


class WorkerAgent:
    def __init__(self, settings: WorkerSettings) -> None:
        self.settings = settings
        self.node_id = collectors.derive_node_id(settings.node_id)
        self.os = collectors.detect_os()

        import os as _os

        self.max_concurrent = settings.max_concurrent_tasks or (_os.cpu_count() or 2)

        # TLS: verify may be a CA bundle path (string) or a bool; cert is this
        # worker's client cert for mutual TLS (optional).
        verify: bool | str = settings.controller_cafile or settings.tls_verify
        cert = None
        if settings.client_certfile and settings.client_keyfile:
            cert = (settings.client_certfile, settings.client_keyfile)

        self._client = httpx.Client(
            base_url=settings.controller_url,
            timeout=15.0,
            verify=verify,
            cert=cert,
        )
        # Minted at enrollment; sent on every later call. None => fall back to the
        # enrollment token as a bearer (compatibility with an older controller).
        self._node_key: str | None = None
        self._stop = threading.Event()
        self._pool: ProcessPoolExecutor | None = None
        # task_id -> (Future, start_time)
        self._inflight: dict[str, tuple[Future, float]] = {}
        # Paused via a controller directive (owner can also pause via config mode).
        self._paused = False

    # -- policy ------------------------------------------------------------- #
    def _policy(self) -> ParticipationPolicy:
        if self._paused:
            mode = ParticipationMode.paused
        else:
            try:
                mode = ParticipationMode(self.settings.mode)
            except ValueError:
                mode = ParticipationMode.normal
        return ParticipationPolicy(
            mode=mode,
            max_cpu_percent=self.settings.max_cpu_percent,
            memory_reserve_mb=self.settings.memory_reserve_mb,
            allow_gpu=self.settings.allow_gpu,
            allow_on_battery=self.settings.allow_on_battery,
            allowed_task_types=None,
        )

    # -- auth --------------------------------------------------------------- #
    def _apply_auth_headers(self) -> None:
        """After enrollment, authenticate with the per-worker node key; otherwise
        fall back to the enrollment token as a bearer (older controller)."""
        if self._node_key:
            self._client.headers.update(
                {"X-PDCI-Node-Id": self.node_id, "X-PDCI-Node-Key": self._node_key}
            )
            self._client.headers.pop("Authorization", None)
        else:
            self._client.headers["Authorization"] = (
                f"Bearer {self.settings.effective_enrollment_token()}"
            )

    # -- registration / heartbeat ------------------------------------------ #
    def register(self) -> None:
        snap = collectors.collect_snapshot(cpu_interval=0.3)
        reg = NodeRegistration(
            node_id=self.node_id,
            hostname=collectors.derive_node_id().rsplit("-", 1)[0],
            os=self.os,
            arch="x86_64",
            capabilities=registered_handlers(),
            owner=self.settings.owner,
            policy=self._policy(),
            resources=snap,
        )
        # Enroll with the enrollment token; later calls use the minted node key.
        enroll_headers = {
            "Authorization": f"Bearer {self.settings.effective_enrollment_token()}"
        }
        resp = self._client.post(
            "/api/v1/nodes/register", json=reg.model_dump(mode="json"), headers=enroll_headers
        )
        if resp.status_code == 403:
            log.error("controller refused enrollment (node revoked?). Stopping.")
            self._stop.set()
            return
        resp.raise_for_status()
        data = resp.json()
        self._node_key = data.get("node_key") or None
        self._apply_auth_headers()
        log.info(
            "registered node %s (os=%s, cores=%d, handlers=%s)",
            self.node_id,
            self.os.value,
            snap.cpu_logical,
            ",".join(reg.capabilities),
        )
        # Honour controller-advised intervals if provided.
        self.settings.heartbeat_interval_s = data.get(
            "heartbeat_interval_s", self.settings.heartbeat_interval_s
        )
        self.settings.poll_interval_s = data.get(
            "poll_interval_s", self.settings.poll_interval_s
        )

    def _heartbeat_once(self) -> None:
        snap = collectors.collect_snapshot(cpu_interval=0.3)
        hb = Heartbeat(node_id=self.node_id, status=NodeStatus.online, policy=self._policy(), resources=snap)
        try:
            resp = self._client.post("/api/v1/nodes/heartbeat", json=hb.model_dump(mode="json"))
            if resp.status_code == 404:
                log.warning("controller forgot us; re-registering")
                self.register()
                return
            if resp.status_code == 401:
                log.error("controller rejected our credentials (revoked?). Stopping worker.")
                self._stop.set()
                return
            if resp.status_code == 200:
                self._apply_directives(resp.json().get("directives", []))
        except httpx.HTTPError as exc:
            log.warning("heartbeat failed: %s", exc)

    def _apply_directives(self, pending: list[str]) -> None:
        for d in pending:
            if d == "pause" and not self._paused:
                self._paused = True
                log.warning("received PAUSE directive; not accepting new tasks")
            elif d == "resume" and self._paused:
                self._paused = False
                log.info("received RESUME directive; accepting tasks again")
            elif d == "drain":
                self._paused = True
                log.warning("received DRAIN directive; finishing running tasks, no new ones")

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.settings.heartbeat_interval_s):
            self._heartbeat_once()

    # -- task execution ----------------------------------------------------- #
    def _capacity(self) -> int:
        return self.max_concurrent - len(self._inflight)

    def _pull_and_dispatch(self) -> None:
        if self._paused or self._capacity() <= 0:
            return
        try:
            resp = self._client.get(f"/api/v1/workers/{self.node_id}/tasks")
            if resp.status_code == 401:
                log.error("controller rejected our credentials (revoked?). Stopping worker.")
                self._stop.set()
                return
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("pull failed: %s", exc)
            return

        for t in resp.json().get("tasks", []):
            if self._capacity() <= 0:
                break
            task_id = t["task_id"]
            if task_id in self._inflight:
                continue
            # Claim it (reserved -> running).
            try:
                c = self._client.post(
                    f"/api/v1/tasks/{task_id}/claim", json={"node_id": self.node_id}
                )
                if c.status_code != 200:
                    continue
            except httpx.HTTPError as exc:
                log.warning("claim failed for %s: %s", task_id, exc)
                continue

            assert self._pool is not None
            fut = self._pool.submit(run_task, t["task_type"], t.get("payload", {}))
            self._inflight[task_id] = (fut, time.time())
            log.info("started task %s (%s)", task_id, t["task_type"])

    def _collect_results(self) -> None:
        done = [tid for tid, (fut, _) in self._inflight.items() if fut.done()]
        for task_id in done:
            fut, started = self._inflight.pop(task_id)
            duration = time.time() - started
            try:
                result = fut.result()
                payload = TaskResult(
                    node_id=self.node_id, success=True, result=result, duration_s=duration
                )
                log.info("task %s succeeded in %.2fs", task_id, duration)
            except Exception as exc:  # noqa: BLE001
                payload = TaskResult(
                    node_id=self.node_id,
                    success=False,
                    error=f"{type(exc).__name__}: {exc}",
                    duration_s=duration,
                )
                log.warning("task %s failed: %s", task_id, exc)
            try:
                self._client.post(
                    f"/api/v1/tasks/{task_id}/result", json=payload.model_dump(mode="json")
                )
            except httpx.HTTPError as exc:
                log.warning("failed to report result for %s: %s", task_id, exc)

    # -- run ---------------------------------------------------------------- #
    def run(self) -> None:
        import os as _os

        # Publish the filesystem sandbox root so pool children inherit it, and
        # make sure it exists. Handlers confine all file access to this dir.
        data_dir = _os.path.realpath(self.settings.data_dir)
        _os.makedirs(data_dir, exist_ok=True)
        _os.environ["PDCI_WORKER_DATA_DIR"] = data_dir
        log.info("task filesystem sandbox: %s", data_dir)

        self._pool = ProcessPoolExecutor(max_workers=self.max_concurrent)
        self.register()

        hb = threading.Thread(target=self._heartbeat_loop, name="pdci-worker-hb", daemon=True)
        hb.start()
        log.info("worker %s online: up to %d concurrent task(s)", self.node_id, self.max_concurrent)

        try:
            while not self._stop.is_set():
                self._pull_and_dispatch()
                self._collect_results()
                time.sleep(max(0.2, self.settings.poll_interval_s / 2))
        except KeyboardInterrupt:
            log.info("shutting down worker")
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._stop.set()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
        self._client.close()
