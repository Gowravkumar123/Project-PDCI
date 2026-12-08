# Deploying the PDCI controller on a Hetzner Cloud server

This runs the **controller** on a Hetzner VPS (Ubuntu 24.04). Your **workers**
stay on your own machines and connect *outbound* to the controller — the
pull-based design means workers need no inbound ports, so home NAT/firewalls are
fine.

> **Security first.** A public cloud server is not a trusted LAN. Never run PDCI
> on the open internet with the dev token and plain HTTP. Pick **one** of the two
> network models below. Option 1 (private overlay) is strongly recommended for a
> personal cluster — nothing but SSH is ever exposed publicly.

---

## 0. Provision the server

In the Hetzner Cloud console (or `hcloud` CLI):

1. Create a server: **CX22** (2 vCPU / 4 GB) is plenty for a controller; Ubuntu 24.04; add your SSH key.
2. Attach a **Hetzner Cloud Firewall**:
   - Inbound: TCP **22** (SSH) from *your IP only*.
   - Option 2 only: inbound TCP **443** from your IP(s) or anywhere.
   - Everything else denied. (Outbound: allow all.)
3. Note the server's public IPv4.

Then do the common base setup (section 1), then your chosen network model
(section 2A or 2B), then connect workers (section 3).

---

## 1. Base setup (run once, as root over SSH)

```bash
ssh root@YOUR_SERVER_IP

# Dedicated low-privilege user and install dir
adduser --system --group --home /opt/pdci pdci
apt update && apt install -y python3 python3-venv python3-pip git ufw

# OS firewall (defense in depth; Hetzner firewall is the first layer)
ufw default deny incoming && ufw default allow outgoing
ufw allow 22/tcp
ufw --force enable

# Get the code and install into a venv owned by the pdci user
cd /opt/pdci
git clone https://github.com/Gowravkumar123/Project-PDCI.git app
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install ./app          # add ".[pdf,gpu]" extras if needed
chown -R pdci:pdci /opt/pdci

# Generate a strong shared token — save it; workers need the same value
.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Create `/opt/pdci/.env` (fill in the token from above):

```ini
PDCI_PORT=8080
PDCI_AUTH_TOKEN=PASTE_THE_LONG_TOKEN_HERE
PDCI_DATABASE_URL=sqlite:////opt/pdci/pdci.db
PDCI_STALE_AFTER_S=30
PDCI_OFFLINE_AFTER_S=60
# PDCI_HOST is set per network model below.
```

> Over a WAN, heartbeats/pulls have more latency than on a LAN. The defaults
> above loosen the stale/offline thresholds a little; tune to taste.

Install the systemd unit:

```bash
cp /opt/pdci/app/deploy/systemd/pdci-controller.service /etc/systemd/system/
# the shipped unit already points at /opt/pdci/.venv/bin/pdci-controller and /opt/pdci/.env
systemctl daemon-reload
```

---

## 2A. Recommended: private overlay with Tailscale (no public port)

The controller is reachable only over an encrypted WireGuard overlay; the public
internet sees nothing but SSH.

On the **server** and on **every worker machine**, install Tailscale and join
the same tailnet:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up            # authenticate in the browser link it prints
tailscale ip -4              # note each machine's 100.x.y.z address
```

Bind the controller to the server's Tailscale address. Add to `/opt/pdci/.env`:

```ini
PDCI_HOST=100.x.y.z          # the server's `tailscale ip -4`
```

Start it:

```bash
systemctl enable --now pdci-controller
journalctl -u pdci-controller -f
```

Traffic is already encrypted by WireGuard, so plain HTTP over the tailnet is
fine (the controller may log a "plaintext" note — safe here). Workers use
`http://100.x.y.z:8080`. **Done — skip 2B.**

---

## 2B. Alternative: public HTTPS with nginx + Let's Encrypt

Use this if you don't want an overlay. Requires a domain name pointing at the
server (DNS **A record**: `pdci.example.com -> YOUR_SERVER_IP`).

Bind the controller to loopback (nginx will proxy to it). In `/opt/pdci/.env`:

```ini
PDCI_HOST=127.0.0.1
```

```bash
systemctl enable --now pdci-controller      # now listening on 127.0.0.1:8080

apt install -y nginx certbot python3-certbot-nginx
ufw allow 443/tcp
```

Create `/etc/nginx/sites-available/pdci`:

```nginx
server {
    listen 80;
    server_name pdci.example.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        # dashboard polls; allow upgrades/keepalive
        proxy_http_version 1.1;
    }
}
```

```bash
ln -s /etc/nginx/sites-available/pdci /etc/nginx/sites-enabled/
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

# Obtain + auto-renew TLS; certbot rewrites the vhost to listen on 443
certbot --nginx -d pdci.example.com --redirect -m you@example.com --agree-tos -n
```

Workers now use `https://pdci.example.com`. Keep the Hetzner firewall rule for
443 as tight as you can (ideally your home IP only).

---

## 3. Connect your workers (on your own machines)

Install PDCI (see the README), then point each worker at the controller and give
it the **same token**:

```bash
# Linux/macOS
export PDCI_WORKER_CONTROLLER_URL=http://100.x.y.z:8080     # 2A (Tailscale)
# export PDCI_WORKER_CONTROLLER_URL=https://pdci.example.com # 2B (public HTTPS)
export PDCI_WORKER_AUTH_TOKEN=PASTE_THE_SAME_TOKEN
export PDCI_WORKER_MODE=idle
pdci-worker
```

```powershell
# Windows
$env:PDCI_WORKER_CONTROLLER_URL = "http://100.x.y.z:8080"
$env:PDCI_WORKER_AUTH_TOKEN     = "PASTE_THE_SAME_TOKEN"
pdci-worker        # or: python -m pdci.worker.main
```

Verify from anywhere with the token:

```bash
pdci --controller https://pdci.example.com --token <token> summary
pdci --controller https://pdci.example.com --token <token> nodes
```

Or open the dashboard (`https://pdci.example.com/` or `http://100.x.y.z:8080/`)
and paste the token.

### (Optional) a worker on the Hetzner box too

If you want the server to also do compute, add a second unit:

```bash
cp /opt/pdci/app/deploy/systemd/pdci-worker.service /etc/systemd/system/
# in /opt/pdci/.env add:  PDCI_WORKER_CONTROLLER_URL=http://127.0.0.1:8080
#                         PDCI_WORKER_AUTH_TOKEN=<same token>
systemctl enable --now pdci-worker
```

---

## Hardening checklist

- [ ] Strong random `PDCI_AUTH_TOKEN`; identical on controller and all workers; **not** in git.
- [ ] Private overlay (2A) **or** TLS + tight firewall (2B) — never plaintext on a public IP.
- [ ] Hetzner Cloud Firewall + `ufw`: inbound limited to SSH (your IP) and, for 2B, 443.
- [ ] SSH: key-only auth, root login disabled; consider `fail2ban`.
- [ ] Run controller/worker as the non-root `pdci` user (the shipped units do).
- [ ] `certbot` auto-renew is active (2B): `systemctl list-timers | grep certbot`.
- [ ] Back up `/opt/pdci/pdci.db` if task history matters; or move to managed PostgreSQL.
- [ ] One controller process only — do **not** run uvicorn/gunicorn with multiple workers (in-process scheduler).

## Updating later

```bash
cd /opt/pdci/app && sudo -u pdci git pull
sudo /opt/pdci/.venv/bin/pip install ./ 
sudo systemctl restart pdci-controller
```
