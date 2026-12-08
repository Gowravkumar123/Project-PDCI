# Start a PDCI worker (Windows PowerShell).
# Point it at a remote controller and match the token, e.g.:
#   $env:PDCI_WORKER_CONTROLLER_URL = "http://192.168.1.10:8080"
#   $env:PDCI_WORKER_AUTH_TOKEN = "<same token as the controller>"
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
python -m pdci.worker.main
