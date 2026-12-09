#!/usr/bin/env bash
# Generate a tiny private CA, a controller (server) cert, and one client cert per
# worker, for PDCI mutual TLS. Requires `openssl` (preinstalled on Linux/macOS;
# on Windows run this from Git Bash, which ships it).
#
#   ./packaging/make-certs.sh <controller-host-or-ip> [worker1 worker2 ...]
#
# Example:
#   ./packaging/make-certs.sh 10.20.0.3 naruto desktop
#
# Output goes to ./certs/ :
#   ca.crt                 -> copy to the controller AND every worker
#   server.crt/server.key  -> controller only
#   <worker>.crt/.key      -> that worker only
#
# Then on the controller set:
#   PDCI_TLS_CERTFILE=certs/server.crt
#   PDCI_TLS_KEYFILE=certs/server.key
#   PDCI_TLS_CA_CERTFILE=certs/ca.crt
#   PDCI_TLS_REQUIRE_CLIENT_CERT=true
# and on each worker set PDCI_WORKER_CONTROLLER_CAFILE / CLIENT_CERTFILE / CLIENT_KEYFILE.
set -euo pipefail

HOST="${1:-}"
if [ -z "$HOST" ]; then
  echo "usage: $0 <controller-host-or-ip> [worker-name ...]" >&2
  exit 1
fi
shift || true
WORKERS=("$@")

OUT="certs"
DAYS=825
mkdir -p "$OUT"
cd "$OUT"

echo ">> CA"
openssl genrsa -out ca.key 4096 2>/dev/null
openssl req -x509 -new -nodes -key ca.key -sha256 -days 3650 \
  -subj "/CN=PDCI Local CA" -out ca.crt 2>/dev/null

# Server cert with a SAN for the controller host (IP or DNS).
if [[ "$HOST" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  SAN="IP:$HOST"
else
  SAN="DNS:$HOST"
fi

echo ">> server cert for $HOST ($SAN)"
openssl genrsa -out server.key 2048 2>/dev/null
openssl req -new -key server.key -subj "/CN=$HOST" -out server.csr 2>/dev/null
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -days "$DAYS" -sha256 -extfile <(printf "subjectAltName=%s\nextendedKeyUsage=serverAuth\n" "$SAN") \
  -out server.crt 2>/dev/null
rm -f server.csr

for w in "${WORKERS[@]}"; do
  echo ">> client cert for worker '$w'"
  openssl genrsa -out "$w.key" 2048 2>/dev/null
  openssl req -new -key "$w.key" -subj "/CN=$w" -out "$w.csr" 2>/dev/null
  openssl x509 -req -in "$w.csr" -CA ca.crt -CAkey ca.key -CAcreateserial \
    -days "$DAYS" -sha256 -extfile <(printf "extendedKeyUsage=clientAuth\n") \
    -out "$w.crt" 2>/dev/null
  rm -f "$w.csr"
done

rm -f ca.srl
echo
echo "Done. Files in $(pwd):"
ls -1
echo
echo "Keep every *.key secret. Distribute ca.crt widely; give each worker only its own cert+key."
