"""Keeps nginx's list of trusted Cloudflare proxies current. Standard library only.

Writes an nginx include (set_real_ip_from ... / real_ip_header CF-Connecting-IP), tests it with `nginx -t` and
reloads nginx only if it changed. On any failure the previous file stays in place and nginx is not reloaded.
The API response is cached: it is fetched about once a day, and the cache is used otherwise or if fetching fails.
Runs as root from nazar-cloudflare-sync.service; a root-owned copy lives in /usr/local/lib/nazar-ops/.
"""
from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

API_URL = "https://api.cloudflare.com/client/v4/ips"
DEFAULT_OUTPUT = "/etc/nginx/snippets/nazar-cloudflare-realip.conf"
CACHE_PATH = "/var/cache/nazar-ops/cloudflare-ips.json"
# Less than 24h, so that a daily timer with a random delay never skips a day.
MAX_AGE = 20 * 3600
MAX_BYTES = 256 * 1024
MAX_RANGES = 500
# Anything broader than this is treated as a bad response, never as something to trust.
MIN_PREFIX = {4: 8, 6: 16}

log = logging.getLogger("cloudflare-ip-sync")


class SyncError(Exception):
    pass


def fetch(url: str = API_URL, attempts: int = 3, timeout: int = 15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "nazar-ops-cloudflare-sync", "Accept": "application/json"})
    for n in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # TLS is verified by default
                body = resp.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise SyncError("response is unreasonably large")
            return body
        except (OSError, ValueError, http.client.HTTPException) as e:
            if n == attempts:
                raise SyncError(f"could not fetch {url}: {e}") from e
            log.warning("fetch attempt %d failed: %s", n, e)
            time.sleep(5 * n)
    raise SyncError("no fetch attempts made")


def parse(body: bytes) -> list:
    """Returns sorted, validated networks (IPv4 first). Raises SyncError on anything unexpected."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as e:
        raise SyncError(f"response is not JSON: {e}") from e
    if not isinstance(data, dict) or data.get("success") is not True or not isinstance(data.get("result"), dict):
        raise SyncError("API did not report success with a result object")
    nets = []
    for key, version in (("ipv4_cidrs", 4), ("ipv6_cidrs", 6)):
        items = data["result"].get(key)
        if not isinstance(items, list) or not items or len(items) > MAX_RANGES:
            raise SyncError(f"{key} is missing, empty or too long")
        found = set()
        for item in items:
            if not isinstance(item, str) or "/" not in item or "%" in item:
                raise SyncError(f"{key}: not a CIDR: {item!r}")
            try:
                net = ipaddress.ip_network(item, strict=True)
            except ValueError as e:
                raise SyncError(f"{key}: invalid CIDR {item!r}: {e}") from e
            if net.version != version:
                raise SyncError(f"{key}: wrong IP version: {item}")
            if net.prefixlen < MIN_PREFIX[version] or not net.is_global:
                raise SyncError(f"{key}: refusing to trust {item}")
            found.add(net)
        nets.extend(sorted(found))
    return nets


def cloudflare_ranges(cache_path: str = CACHE_PATH, max_age: float = MAX_AGE, fetcher=fetch, write: bool = True) -> list:
    """Validated Cloudflare networks.

    A cache younger than max_age is returned without any network call. Otherwise the API is fetched and the cache
    renewed (if write is true and we are allowed to). If that fails, the old cache is returned, however old.
    Raises SyncError only when there is neither a good response nor a good cache.
    """
    cache = Path(cache_path)
    cached, age = None, 0.0
    try:
        cached = parse(cache.read_bytes())
        age = time.time() - cache.stat().st_mtime
    except FileNotFoundError:
        pass
    except (OSError, SyncError) as e:
        log.warning("ignoring unusable cache %s: %s", cache, e)
    if cached and 0 <= age < max_age:
        return cached
    try:
        body = fetcher()
        nets = parse(body)
    except SyncError as e:
        if not cached:
            raise
        log.warning("refresh failed, using cached ranges (%.0f hours old): %s", age / 3600, e)
        return cached
    if write:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.parent.chmod(0o755)  # the panel user must be able to read it
            _atomic_write(cache, body)
        except OSError as e:
            log.warning("could not save the cache %s: %s", cache, e)
    return nets


def render(nets: list) -> str:
    # No timestamp: identical ranges must give an identical file.
    lines = ["# Managed by nazar-cloudflare-sync. Do not edit: changes are overwritten.",
             f"# Source: {API_URL}"]
    lines += [f"set_real_ip_from {n};" for n in nets]
    lines.append("real_ip_header CF-Connecting-IP;")
    return "\n".join(lines) + "\n"


def _atomic_write(path: Path, content: bytes) -> None:
    # The leading dot and .tmp suffix keep the temporary file out of nginx's include pattern.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o644)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _run(cmd: list) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SyncError(f"could not run {' '.join(cmd)}: {e}") from e


NGINX_TEST = ["nginx", "-t"]
NGINX_ACTIVE = ["systemctl", "is-active", "--quiet", "nginx"]
NGINX_RELOAD = ["systemctl", "reload", "nginx"]


def sync(output: str = DEFAULT_OUTPUT, fetcher=fetch, test_cmd=NGINX_TEST, active_cmd=NGINX_ACTIVE,
         reload_cmd=NGINX_RELOAD, cache_path: str = CACHE_PATH, force: bool = False) -> bool:
    """Returns True if the file or nginx was updated, False if nothing needed doing."""
    import fcntl  # Linux only; imported here so serverconf can import this module anywhere

    path = Path(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    # "pending" survives a failed reload or a crash, so the next run finishes the job.
    pending = path.parent / f".{path.name}.pending"
    with open(path.parent / f".{path.name}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        new = render(cloudflare_ranges(cache_path, 0 if force else MAX_AGE, fetcher)).encode()
        old = path.read_bytes() if path.exists() else None
        if old == new and not pending.exists():
            log.info("Cloudflare ranges unchanged; nginx not reloaded")
            return False

        pending.touch()
        if old != new:
            _atomic_write(path, new)
        try:
            result = _run(test_cmd)
            if result.returncode != 0:
                raise SyncError(f"nginx -t failed: {result.stderr.strip()}")
        except SyncError:
            if old != new:
                if old is None:
                    path.unlink()
                else:
                    _atomic_write(path, old)
                pending.unlink()
                log.error("previous configuration restored")
            raise

        if _run(active_cmd).returncode != 0:
            log.warning("nginx is not running; the new ranges apply when it starts")
        else:
            result = _run(reload_cmd)
            if result.returncode != 0:
                raise SyncError(f"nginx reload failed (will retry next run): {result.stderr.strip()}")
            log.info("nginx reloaded")
        pending.unlink()
        log.info("Cloudflare ranges installed in %s (%d ranges)", path, new.count(b"set_real_ip_from "))
        return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output", default=DEFAULT_OUTPUT, help="nginx include file to maintain")
    ap.add_argument("--cache", default=CACHE_PATH, help="where the last good API response is kept")
    ap.add_argument("--force", action="store_true", help="fetch now even if the cache is recent")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    try:
        sync(a.output, cache_path=a.cache, force=a.force)
    except (SyncError, OSError) as e:
        log.error("sync failed: %s", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())