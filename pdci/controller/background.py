"""Background threads: the scheduler tick and the stale-worker reaper.

Kept as plain daemon threads (not asyncio tasks) because the DB layer is
synchronous SQLAlchemy. Each loop uses its own short-lived session.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from sqlalchemy import delete, select

from ..config import ControllerSettings
from .db import session_scope
from .models import Node, NodeHeartbeat, ResourceUsageHistory
from .scheduler import schedule_once
from .services import requeue_tasks_for_node

log = logging.getLogger("pdci.controller.background")


class BackgroundLoops:
    def __init__(self, settings: ControllerSettings) -> None:
        self.settings = settings
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # -- lifecycle ---------------------------------------------------------- #
    def start(self) -> None:
        self._stop.clear()
        self._threads = [
            threading.Thread(target=self._scheduler_loop, name="pdci-scheduler", daemon=True),
            threading.Thread(target=self._reaper_loop, name="pdci-reaper", daemon=True),
        ]
        for t in self._threads:
            t.start()
        log.info("background loops started")

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=2.0)
        log.info("background loops stopped")

    # -- loops -------------------------------------------------------------- #
    def _scheduler_loop(self) -> None:
        while not self._stop.wait(self.settings.scheduler_tick_s):
            try:
                with session_scope() as session:
                    placed = schedule_once(session, self.settings)
                if placed:
                    log.debug("scheduled %d task(s)", placed)
            except Exception:  # pragma: no cover - keep the loop alive
                log.exception("scheduler tick failed")

    def _reaper_loop(self) -> None:
        while not self._stop.wait(self.settings.reaper_tick_s):
            try:
                self._reap_once()
            except Exception:  # pragma: no cover
                log.exception("reaper tick failed")

    def _reap_once(self) -> None:
        now = datetime.utcnow()
        stale_cut = now - timedelta(seconds=self.settings.stale_after_s)
        offline_cut = now - timedelta(seconds=self.settings.offline_after_s)

        with session_scope() as session:
            rows = session.execute(
                select(Node, NodeHeartbeat).join(
                    NodeHeartbeat, Node.node_id == NodeHeartbeat.node_id
                )
            ).all()

            for node, hb in rows:
                if hb.last_seen < offline_cut:
                    if node.status != "offline":
                        node.status = "offline"
                        hb.status = "offline"
                        log.warning("node %s offline; recovering its tasks", node.node_id)
                    recovered = requeue_tasks_for_node(session, node.node_id)
                    if recovered:
                        log.warning(
                            "recovered %d task(s) from lost node %s", recovered, node.node_id
                        )
                elif hb.last_seen < stale_cut:
                    if node.status != "stale":
                        node.status = "stale"
                        hb.status = "stale"
                        log.info("node %s is stale", node.node_id)

            # Retention: keep resource_usage_history bounded.
            retention_h = max(1, self.settings.history_retention_hours)
            cutoff = now - timedelta(hours=retention_h)
            session.execute(
                delete(ResourceUsageHistory).where(ResourceUsageHistory.captured_at < cutoff)
            )
