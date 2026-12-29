"""Generates the server configuration (systemd units, sudoers rule, nginx site) from a few values.
Pure standard library; writes nothing by itself (it may fetch Cloudflare's ranges if the cache is old). It is used by BOTH the installer (scripts/install.sh) and the
panel (Settings > Server), and they can never disagree.

    python3 app/services/serverconf.py --domain example.com --out /tmp/conf      # writes files + manifest.tsv
"""
import argparse
import json
import re
import sys
from pathlib import Path

try:
    from ... import cloudflare_ip_sync as cf      # imported by the panel
except ImportError:
    import cloudflare_ip_sync as cf             # run as a script by install.sh

_PATH = re.compile(r"^/[A-Za-z0-9_./-]*$")
_NAME = re.compile(r"^[A-Za-z0-9_.@-]{1,60}$")
_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
# A start command that listens publicly, or trusts forwarded headers from anyone, would allow IP spoofing.
_UNSAFE_CMD = re.compile(r"""(--host[= ]+["']?(0\.0\.0\.0|::)(?![\w.:])|--forwarded-allow-ips[= ]+["']?[^ ]*(\*|/0))""")

# The sync job runs as root, so it must run a root-owned copy, never a file the service user could edit.
SYNC_SCRIPT = "/usr/local/lib/nazar-ops/cloudflare_ip_sync.py"
# The trailing * makes nginx accept the include even before the first successful sync has created the file.
REALIP_INCLUDE = "/etc/nginx/snippets/nazar-cloudflare-realip*.conf"

OPS_UNIT = """[Unit]
Description=Nazar Ops panel (releases, deployments, public downloads)
After=network.target mysql.service mariadb.service
Wants=mariadb.service

[Service]
User={{USER}}
Group={{USER}}
WorkingDirectory={{OPS_DIR}}
Environment=PYTHONUNBUFFERED=1
ExecStart={{OPS_DIR}}/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port {{OPS_PORT}} --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=always
RestartSec=3
# Deployments run as child processes: keep them alive if only this panel restarts.
KillMode=process
PrivateTmp=true

[Install]
WantedBy=multi-user.target
"""

PANEL_UNIT = """[Unit]
Description=Nazar e Aalam API + admin panel (deployed by Nazar Ops)
After=network.target

[Service]
User={{USER}}
Group={{USER}}
# `current` is a symlink that Nazar Ops switches atomically to each new release.
WorkingDirectory={{DEPLOY_ROOT}}/current
ExecStart={{PANEL_CMD}}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"""

SYNC_UNIT = """[Unit]
Description=Sync Cloudflare IP ranges into nginx (Nazar Ops)
Wants=network-online.target
After=network-online.target nginx.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I {{SYNC_SCRIPT}}
TimeoutStartSec=180
PrivateTmp=true
ProtectHome=true
NoNewPrivileges=true
"""

SYNC_TIMER = """[Unit]
Description=Daily Cloudflare IP range sync (Nazar Ops)

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
# Catch up after downtime.
Persistent=true

[Install]
WantedBy=timers.target
"""

SUDOERS = """# Lets the ops panel restart ONLY the panel service, without a password.
{{USER}} ALL=(root) NOPASSWD: /usr/bin/systemctl restart {{SERVICE}}, /bin/systemctl restart {{SERVICE}}, /usr/bin/systemctl is-active {{SERVICE}}, /bin/systemctl is-active {{SERVICE}}
"""

NGINX = """# Nazar Ops: ops panel on {{OPS_HOST}}, public downloads on {{OPS_HOST}}/applications, your API/admin on {{DOMAIN}}
# HTTPS: run  sudo certbot --nginx -d {{DOMAIN}} -d {{OPS_HOST}}  (certbot edits this file for you).

server {
    listen 80;
    listen [::]:80;
    server_name {{OPS_HOST}};

    include {{REALIP_INCLUDE}};   # real visitor IP when proxied by Cloudflare

    client_max_body_size {{MAX_UPLOAD}}m;      # app build uploads (APK / IPA)
    proxy_read_timeout 300s;
    proxy_request_buffering off;               # stream big uploads straight to the app

    location / {
        proxy_pass http://127.0.0.1:{{OPS_PORT}};
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}

server {
    listen 80;
    listen [::]:80;
    server_name {{DOMAIN}};

    include {{REALIP_INCLUDE}};   # real visitor IP when proxied by Cloudflare

    client_max_body_size 50m;

    # everything else: your nazar_e_aalam_panel (API + admin panel)
    location / {
        proxy_pass http://127.0.0.1:{{PANEL_PORT}};
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
"""


def _fill(tpl: str, vals: dict) -> str:
    for k, v in vals.items():
        tpl = tpl.replace("{{" + k + "}}", str(v))
    return tpl


def render(domain: str, sub: str = "ops", user: str = "nazar", ops_dir: str = "/opt/nazar-ops", ops_port: int = 8100,
           panel_port: int = 8000, deploy_root: str = "/srv/nazar_e_aalam_panel", service: str = "nazar-panel",
           panel_cmd: str = "", max_upload_mb: int = 800, nginx_path: str = "/etc/nginx/sites-available/nazar-ops", cf_cache: str = cf.CACHE_PATH) -> dict:
    """Returns {"files": [{key,name,path,mode,description,content}], "commands": [str]}. Raises ValueError on bad input."""
    domain, sub = (domain or "").strip().lower(), (sub or "").strip().lower()
    if not _HOST.match(domain) or "." not in domain and domain != "localhost":
        raise ValueError("Enter a domain like example.com")
    if not re.match(r"^[a-z0-9-]{1,40}$", sub):
        raise ValueError("Subdomain may contain letters, digits and dashes only")
    if not _USER.match(user):
        raise ValueError("Invalid Linux user name")
    if not _NAME.match(service):
        raise ValueError("Invalid service name")
    for label, p in (("Install folder", ops_dir), ("Deploy root", deploy_root), ("nginx path", nginx_path)):
        if not _PATH.match(p) or ".." in p:
            raise ValueError(f"{label} must be an absolute path without spaces")
    for label, n in (("Ops port", ops_port), ("Panel port", panel_port)):
        if not isinstance(n, int) or not 1 <= n <= 65535:
            raise ValueError(f"{label} must be between 1 and 65535")
    if ops_port == panel_port:
        raise ValueError("The ops port and the panel port must differ")
    ops_dir, deploy_root = ops_dir.rstrip("/"), deploy_root.rstrip("/")
    panel_cmd = (panel_cmd or "").strip() or (
        f"{deploy_root}/current/.venv/bin/uvicorn main:app --host 127.0.0.1 --port {panel_port} --proxy-headers --forwarded-allow-ips=127.0.0.1")
    if "\n" in panel_cmd or "\r" in panel_cmd or len(panel_cmd) > 400:
        raise ValueError("The panel start command must be a single line")
    if _UNSAFE_CMD.search(panel_cmd):
        raise ValueError("The panel must listen on 127.0.0.1 and must not trust forwarded headers from everyone")
    v = dict(DOMAIN=domain, OPS_HOST=f"{sub}.{domain}", USER=user, OPS_DIR=ops_dir, OPS_PORT=ops_port, PANEL_PORT=panel_port,
             DEPLOY_ROOT=deploy_root, SERVICE=service, PANEL_CMD=panel_cmd,
             SYNC_SCRIPT=SYNC_SCRIPT, REALIP_INCLUDE=REALIP_INCLUDE, MAX_UPLOAD=max(10, int(max_upload_mb) + 100))
    files = [
        dict(key="nazar-ops.service", name="nazar-ops.service", path="/etc/systemd/system/nazar-ops.service", mode="644",
             description="The ops panel itself (this app)", content=_fill(OPS_UNIT, v)),
        dict(key="panel.service", name=f"{service}.service", path=f"/etc/systemd/system/{service}.service", mode="644",
             description="Your API + admin panel, deployed into the `current` release folder", content=_fill(PANEL_UNIT, v)),
        dict(key="nazar-cloudflare-sync.service", name="nazar-cloudflare-sync.service",
             path="/etc/systemd/system/nazar-cloudflare-sync.service", mode="644",
             description="Fetches Cloudflare's IP ranges and reloads nginx if they changed", content=_fill(SYNC_UNIT, v)),
        dict(key="nazar-cloudflare-sync.timer", name="nazar-cloudflare-sync.timer",
             path="/etc/systemd/system/nazar-cloudflare-sync.timer", mode="644",
             description="Runs the Cloudflare sync once a day", content=SYNC_TIMER),
        dict(key="sudoers", name="nazar-ops (sudoers)", path="/etc/sudoers.d/nazar-ops", mode="440",
             description="Allows the panel to restart only that one service", content=_fill(SUDOERS, v)),
        dict(key="nginx.conf", name="nginx site", path=nginx_path, mode="644",
             description="Routes ops.<domain> (including /applications) and <domain>", content=_fill(NGINX, v)),
    ]
    # Same content as the daily sync writes. Left out if there is neither a response nor a cache yet.
    try:
        # write=False: only the root sync job writes the cache. One short attempt keeps the panel responsive.
        nets = cf.cloudflare_ranges(cf_cache, fetcher=lambda: cf.fetch(attempts=1, timeout=5), write=False)
        files.insert(-1, dict(key="cloudflare-realip.conf", name="Cloudflare real IP ranges", path=cf.DEFAULT_OUTPUT,
                              mode="644", description="Proxies nginx trusts for the visitor's IP (updated daily)",
                              content=cf.render(nets)))
    except cf.SyncError as e:
        print(f"warning: Cloudflare ranges not available yet: {e}", file=sys.stderr)
    cmds = [f"sudo useradd --system --create-home --shell /usr/sbin/nologin {user}   # once",
            f"sudo mkdir -p {deploy_root} && sudo chown {user}: {deploy_root}",
            "sudo systemctl daemon-reload",
            f"sudo systemctl enable --now nazar-ops && sudo systemctl enable {service}",
            f"sudo install -D -o root -g root -m 755 {ops_dir}/app/services/cloudflare_ip_sync.py {SYNC_SCRIPT}",
            "sudo nginx -t && sudo systemctl reload nginx",
            "sudo systemctl enable --now nazar-cloudflare-sync.timer && sudo systemctl start nazar-cloudflare-sync.service",
            f"sudo certbot --nginx -d {domain} -d {v['OPS_HOST']}   # HTTPS"]
    return {"files": files, "commands": cmds, "ops_host": v["OPS_HOST"]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--domain", required=True)
    ap.add_argument("--sub", default="ops")
    ap.add_argument("--user", default="nazar")
    ap.add_argument("--ops-dir", default="/opt/nazar-ops")
    ap.add_argument("--ops-port", type=int, default=8100)
    ap.add_argument("--panel-port", type=int, default=8000)
    ap.add_argument("--deploy-root", default="/srv/nazar_e_aalam_panel")
    ap.add_argument("--service", default="nazar-panel")
    ap.add_argument("--panel-cmd", default="")
    ap.add_argument("--max-upload-mb", type=int, default=800)
    ap.add_argument("--nginx-path", default="/etc/nginx/sites-available/nazar-ops")
    ap.add_argument("--cf-cache", default=cf.CACHE_PATH)
    ap.add_argument("--out", required=True, help="directory to write the files and manifest.tsv into")
    a = ap.parse_args()
    try:
        r = render(a.domain, a.sub, a.user, a.ops_dir, a.ops_port, a.panel_port, a.deploy_root, a.service, a.panel_cmd,
                   a.max_upload_mb, a.nginx_path, a.cf_cache)
    except ValueError as e:
        print("error: " + str(e), file=sys.stderr)
        return 2
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "manifest.tsv", "w") as m:
        for f in r["files"]:
            (out / f["key"]).write_text(f["content"])
            m.write(f"{f['key']}\t{f['path']}\t{f['mode']}\n")
    json.dump({"ops_host": r["ops_host"]}, open(out / "info.json", "w"))
    return 0


if __name__ == "__main__":
    sys.exit(main())