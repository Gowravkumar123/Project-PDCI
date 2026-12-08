# Start the PDCI controller (Windows PowerShell).
# For a LAN cluster, set a strong token and bind to all interfaces first, e.g.:
#   $env:PDCI_AUTH_TOKEN = (python -c "import secrets;print(secrets.token_urlsafe(32))")
#   $env:PDCI_HOST = "0.0.0.0"
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
python -m pdci.controller.main
