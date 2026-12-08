# Running PDCI as a background service on Windows

Two common ways to keep the controller or a worker running without an open
terminal. Install PDCI first (see the README's *Install on another machine*).

> **Application Control note:** if loading compiled DLLs from a `.venv` is blocked
> on the machine, install into the base interpreter instead of a venv and use its
> `Scripts\pdci-worker.exe` path below.

## Option A — Task Scheduler (built in, no extra tools)

Run a worker at logon (adjust the path to your installed console script and set
env vars via a small wrapper `.cmd`).

Create `run-worker.cmd`:

```bat
@echo off
set PDCI_WORKER_CONTROLLER_URL=http://CONTROLLER_HOST:8080
set PDCI_WORKER_AUTH_TOKEN=your-long-random-token
set PDCI_WORKER_MODE=idle
"%LOCALAPPDATA%\Python\pythoncore-3.11-64\Scripts\pdci-worker.exe"
```

Register it (runs at logon, restarts if it stops):

```powershell
schtasks /Create /TN "PDCI Worker" /SC ONLOGON /RL LIMITED ^
  /TR "C:\pdci\run-worker.cmd" /F
# Start it now without logging off:
schtasks /Run /TN "PDCI Worker"
# Remove later:
schtasks /Delete /TN "PDCI Worker" /F
```

Use `/RL LIMITED` (not elevated) so the worker runs with least privilege.

## Option B — NSSM (runs as a true Windows service)

[NSSM](https://nssm.cc) wraps any program as a service with auto-restart.

```powershell
nssm install PDCIWorker "%LOCALAPPDATA%\Python\pythoncore-3.11-64\Scripts\pdci-worker.exe"
nssm set PDCIWorker AppEnvironmentExtra ^
  PDCI_WORKER_CONTROLLER_URL=http://CONTROLLER_HOST:8080 ^
  PDCI_WORKER_AUTH_TOKEN=your-long-random-token ^
  PDCI_WORKER_MODE=idle
nssm start PDCIWorker
# Logs, stop, remove:
nssm set PDCIWorker AppStdout C:\pdci\worker.log
nssm stop PDCIWorker
nssm remove PDCIWorker confirm
```

Do the same with `pdci-controller.exe` for the controller machine.

## Firewall (controller machine only)

Allow the controller port on the private network only:

```powershell
New-NetFirewallRule -DisplayName "PDCI Controller 8080 (LAN)" -Direction Inbound ^
  -Action Allow -Protocol TCP -LocalPort 8080 -Profile Private
```

Never open the port on the Public profile or forward it from your router.
