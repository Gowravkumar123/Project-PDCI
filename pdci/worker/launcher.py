"""Standalone worker launcher - the entry used for the frozen ``.exe`` build.

It makes the worker usable on a machine with no Python and no command line:
double-click the exe, enter the controller URL and shared token once (saved to
``pdci-worker.ini`` next to the exe), and it keeps running as a worker.

Config precedence: environment variables > ``pdci-worker.ini`` next to the exe >
interactive prompt. The resolved values are exported as ``PDCI_WORKER_*`` so the
normal ``WorkerSettings`` picks them up.
"""

from __future__ import annotations

import configparser
import multiprocessing
import os
import sys
from pathlib import Path

CONFIG_NAME = "pdci-worker.ini"


def _base_dir() -> Path:
    # Next to the exe when frozen; the working dir otherwise.
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def _config_path() -> Path:
    return _base_dir() / CONFIG_NAME


def _load_section() -> dict:
    cp = configparser.ConfigParser()
    p = _config_path()
    if p.exists():
        try:
            cp.read(p, encoding="utf-8")
        except (OSError, configparser.Error):
            return {}
    return dict(cp["worker"]) if cp.has_section("worker") else {}


def _save_section(values: dict) -> None:
    cp = configparser.ConfigParser()
    cp["worker"] = {k: str(v) for k, v in values.items() if v not in (None, "")}
    try:
        with open(_config_path(), "w", encoding="utf-8") as f:
            cp.write(f)
    except OSError:
        pass  # non-fatal; env vars still drive the run


def _interactive() -> bool:
    return bool(sys.stdin) and sys.stdin.isatty()


def _ask(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        val = input(f"  {label}{suffix}: ").strip()
    except EOFError:
        val = ""
    return val or default


def resolve_config() -> tuple[str, str]:
    sec = _load_section()
    url = os.environ.get("PDCI_WORKER_CONTROLLER_URL") or sec.get("controller_url", "")
    token = os.environ.get("PDCI_WORKER_AUTH_TOKEN") or sec.get("auth_token", "")
    mode = os.environ.get("PDCI_WORKER_MODE") or sec.get("mode", "idle")
    reserve = os.environ.get("PDCI_WORKER_MEMORY_RESERVE_MB") or sec.get("memory_reserve_mb", "2048")
    on_batt = os.environ.get("PDCI_WORKER_ALLOW_ON_BATTERY") or sec.get("allow_on_battery", "false")

    if (not url or not token) and _interactive():
        print("=== PDCI worker setup (saved to pdci-worker.ini for next time) ===")
        url = _ask("Controller URL", url or "http://CONTROLLER_HOST:8080")
        token = _ask("Shared token", token)
        mode = _ask("Mode (normal/idle/performance)", mode)
        on_batt = _ask("Run on battery? (true/false)", on_batt)
        print()

    _save_section({
        "controller_url": url,
        "auth_token": token,
        "mode": mode,
        "memory_reserve_mb": reserve,
        "allow_on_battery": on_batt,
    })

    # Export for WorkerSettings.
    if url:
        os.environ["PDCI_WORKER_CONTROLLER_URL"] = url
    if token:
        os.environ["PDCI_WORKER_AUTH_TOKEN"] = token
    os.environ["PDCI_WORKER_MODE"] = mode
    os.environ["PDCI_WORKER_MEMORY_RESERVE_MB"] = str(reserve)
    os.environ["PDCI_WORKER_ALLOW_ON_BATTERY"] = str(on_batt)
    return url, token


def main() -> None:
    # MUST be first: lets multiprocessing child processes re-exec the frozen exe
    # without re-running the setup prompt (PyInstaller + ProcessPoolExecutor).
    multiprocessing.freeze_support()

    import logging

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    url, token = resolve_config()
    if not url or not token:
        print("No controller URL / token set. Edit pdci-worker.ini or set "
              "PDCI_WORKER_CONTROLLER_URL and PDCI_WORKER_AUTH_TOKEN.")
        if _interactive():
            input("Press Enter to exit...")
        return

    from ..config import WorkerSettings
    from .agent import WorkerAgent

    print(f"Connecting to controller at {url} ...")
    try:
        WorkerAgent(WorkerSettings()).run()
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # noqa: BLE001 - keep a visible message in the console exe
        print(f"\nWorker stopped with error: {exc}")
        if _interactive():
            input("Press Enter to exit...")


if __name__ == "__main__":
    main()
