# Security hardening: enrollment keys, revocation, audit & mutual TLS

This is the Phase-6 security layer from the blueprint (§14). It adds four things
on top of the shared-token auth:

1. **Per-worker revocable identities** — each worker gets its own key, not the
   shared token. You can kick one machine out without rotating the cluster.
2. **Admin / enrollment split** — worker machines hold only a low-privilege
   *join secret*, never the admin credential.
3. **Tamper-evident audit log** — every security action is hash-chained and
   HMAC-signed; editing the DB breaks the chain.
4. **Mutual TLS (optional)** — controller and workers authenticate each other
   with certificates on an encrypted channel.

You can adopt them in order; each works on its own.

---

## 1. Two tokens instead of one

| Token | Who holds it | Can do |
|-------|--------------|--------|
| `PDCI_AUTH_TOKEN` (admin) | operator / dashboard only | everything: submit/cancel tasks, revoke nodes, read audit |
| `PDCI_ENROLLMENT_TOKEN` (join secret) | every worker machine | only enroll and get its own node key |

Set **both** on the controller, distinct:

```bash
PDCI_AUTH_TOKEN=$(python -c "import secrets;print(secrets.token_urlsafe(32))")
PDCI_ENROLLMENT_TOKEN=$(python -c "import secrets;print(secrets.token_urlsafe(32))")
```

On each worker set only the enrollment token:

```bash
PDCI_WORKER_ENROLLMENT_TOKEN=<the join secret>
```

> If you leave `PDCI_ENROLLMENT_TOKEN` unset it falls back to the admin token —
> convenient on one machine, but on a LAN always set a separate one so a
> compromised worker can't act as admin.

### What the worker does automatically
On startup it `POST`s to `/nodes/register` with the enrollment token and receives
a unique **node key**. From then on it authenticates every call with
`X-PDCI-Node-Id` / `X-PDCI-Node-Key` headers — the enrollment token is not used
again. Nothing to configure; it's transparent.

---

## 2. Revoking / reinstating a worker

Lock a machine out instantly (its key stops working, it can't re-enroll, and its
in-flight tasks are recovered onto other nodes):

```bash
curl -X POST -H "Authorization: Bearer $PDCI_AUTH_TOKEN" \
  https://CONTROLLER:8080/api/v1/nodes/<node_id>/revoke
```

Let it back in (mints a fresh key; the worker re-enrolls on its next attempt):

```bash
curl -X POST -H "Authorization: Bearer $PDCI_AUTH_TOKEN" \
  https://CONTROLLER:8080/api/v1/nodes/<node_id>/reinstate
```

## 3. Per-worker permissions (admin side)

Restrict what a node may run, or disable it, regardless of what it advertises:

```bash
# only let node "naruto" run hashing + word counts:
curl -X PUT -H "Authorization: Bearer $PDCI_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"allowed_task_types":["hash_file","word_count"],"allowed_task_types_set":true}' \
  https://CONTROLLER:8080/api/v1/nodes/naruto/permissions

# temporarily take a node out of scheduling without revoking it:
curl -X PUT -H "Authorization: Bearer $PDCI_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"enabled":false}' https://CONTROLLER:8080/api/v1/nodes/naruto/permissions
```

## 4. Audit log

```bash
curl -H "Authorization: Bearer $PDCI_AUTH_TOKEN" https://CONTROLLER:8080/api/v1/audit
curl -H "Authorization: Bearer $PDCI_AUTH_TOKEN" https://CONTROLLER:8080/api/v1/audit/verify
```

`verify` recomputes the whole hash chain and returns `{"ok": true}` when intact,
or the id of the first tampered/missing row. Set a dedicated `PDCI_AUDIT_KEY` so
the chain can't be forged even by someone who later learns the admin token.

---

## 5. Mutual TLS (optional, strongest)

Generate a tiny private CA, a controller cert, and one client cert per worker
(needs `openssl`; on Windows use Git Bash):

```bash
./packaging/make-certs.sh 10.20.0.3 naruto desktop
```

**Controller** (`.env`):

```bash
PDCI_HOST=0.0.0.0
PDCI_TLS_CERTFILE=certs/server.crt
PDCI_TLS_KEYFILE=certs/server.key
PDCI_TLS_CA_CERTFILE=certs/ca.crt
PDCI_TLS_REQUIRE_CLIENT_CERT=true
```

**Each worker** (`.env` or `pdci-worker.ini`), using its OWN cert + the shared CA:

```bash
PDCI_WORKER_CONTROLLER_URL=https://10.20.0.3:8080
PDCI_WORKER_CONTROLLER_CAFILE=certs/ca.crt
PDCI_WORKER_CLIENT_CERTFILE=certs/naruto.crt
PDCI_WORKER_CLIENT_KEYFILE=certs/naruto.key
```

Now the controller refuses any connection without a client cert signed by your
CA, and each worker refuses to talk to anything but your controller. Keep every
`*.key` secret; `ca.crt` is safe to copy everywhere.

> mTLS proves *which machine* is connecting; the enrollment/node-key layer proves
> *which registered worker identity* it is and lets you revoke one. Use both for
> the strongest posture — they are complementary, not redundant.
