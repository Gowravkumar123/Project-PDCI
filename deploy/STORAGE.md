# Shared storage

Give the cluster shared inputs, outputs and durable artifacts (blueprint §13), so
any worker can run a task regardless of which machine holds the data. Two options,
usable together:

1. **Shared filesystem (SMB/NFS)** — a NAS/share every worker mounts at the same
   path. File handlers (`hash_file`, `word_count`, `csv_stats`, `pdf_metadata`,
   `gzip_file`, `image_thumbnail`) read/write under it directly.
2. **S3-compatible object store (MinIO / AWS S3 / B2)** — durable artifacts and
   large immutable inputs, via the `s3_get` / `s3_put` / `s3_list` / `s3_stat`
   tasks.

PDCI keeps a **registry** of the volumes you use (informational), but does not
mount them for you — you mount the share / set the S3 env on each worker.

---

## 1. Shared filesystem (SMB / NFS)

Mount the same share on every worker, then point `PDCI_WORKER_SHARED_DIR` at it.
Paths under it become reachable by file handlers (in addition to the per-worker
sandbox); anything outside both is still refused.

**Linux (NFS):**
```bash
sudo mount -t nfs nas:/export/pdci /mnt/pdci
PDCI_WORKER_SHARED_DIR=/mnt/pdci python -m pdci.worker.main
```

**Windows (SMB):**
```powershell
net use Z: \\nas\pdci /persistent:yes
$env:PDCI_WORKER_SHARED_DIR = "Z:\"
python -m pdci.worker.main
```

Now a task like `csv_stats` with `{"path": "/mnt/pdci/sales.csv"}` works on any
worker, because they all see the same file.

> Keep the controller DB and important inputs backed up — a laptop that sleeps or
> disconnects should never be the only copy (blueprint §13).

## 2. S3-compatible object store

Spin up MinIO (or use AWS S3 / Backblaze B2):
```bash
docker run -d -p 9000:9000 -p 9001:9001 \
  -e MINIO_ROOT_USER=pdci -e MINIO_ROOT_PASSWORD=pdci-secret \
  quay.io/minio/minio server /data --console-address ":9001"
# create a bucket "pdci-artifacts" in the console at :9001
```

Enable S3 on the workers that should move artifacts (needs `pip install "pdci[s3]"`):
```bash
PDCI_WORKER_ENABLE_S3=true
PDCI_WORKER_S3_ENDPOINT_URL=http://localhost:9000   # omit for AWS S3
PDCI_WORKER_S3_ACCESS_KEY_ID=pdci
PDCI_WORKER_S3_SECRET_ACCESS_KEY=pdci-secret
PDCI_WORKER_S3_BUCKET=pdci-artifacts
python -m pdci.worker.main
```

The worker now advertises `s3_get`, `s3_put`, `s3_list`, `s3_stat`.

**Typical pipeline** — fetch an input, process it, store the output:
```bash
# 1. pull an input object onto a worker
curl -X POST -H "Authorization: Bearer $PDCI_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"s3_get","payload":{"key":"inputs/data.csv","dest":"data.csv"}}' \
  http://CONTROLLER:8080/api/v1/tasks
# 2. process it (csv_stats on the same worker's sandbox) ...
# 3. push a result object
curl -X POST -H "Authorization: Bearer $PDCI_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"s3_put","payload":{"path":"result.json","key":"outputs/result.json"}}' \
  http://CONTROLLER:8080/api/v1/tasks
```

Security: these are typed jobs; local paths are confined to the worker sandbox;
credentials come from `PDCI_WORKER_S3_*` and are never logged.

## 3. Register volumes (so people/agents can discover them)

```bash
# SMB share
curl -X PUT -H "Authorization: Bearer $PDCI_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"kind":"smb","location":"\\\\nas\\pdci","note":"household NAS"}' \
  http://CONTROLLER:8080/api/v1/storage/volumes/nas

# S3 bucket
curl -X PUT -H "Authorization: Bearer $PDCI_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"kind":"s3","location":"s3://pdci-artifacts"}' \
  http://CONTROLLER:8080/api/v1/storage/volumes/artifacts

curl -H "Authorization: Bearer $PDCI_AUTH_TOKEN" http://CONTROLLER:8080/api/v1/storage/volumes
```
