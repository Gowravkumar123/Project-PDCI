"""Worker entrypoint:  python -m pdci.worker.main

Must be run as a script (the ``if __name__ == "__main__"`` guard) because the
agent uses a ProcessPoolExecutor, which re-imports this module in child
processes on Windows.
"""

from __future__ import annotations

import logging
import multiprocessing

from ..config import WorkerSettings
from .agent import WorkerAgent


def main() -> None:
    # Safe no-op when run normally; prevents recursive process spawning when the
    # worker is launched via an installed console script on Windows.
    multiprocessing.freeze_support()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    settings = WorkerSettings()
    agent = WorkerAgent(settings)
    agent.run()


if __name__ == "__main__":
    main()
