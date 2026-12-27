#!/usr/bin/env python3
# Managed by Ansible (nas_docker)
# Standby-safe Docker container metadata, semantic version, health & restart exporter.
# Uses RAM tmpfs (/run) for image-digest -> version caching so repeated runs do zero
# 'docker exec' calls and never touch /mnt/HDD-01.

import datetime
import json
import os
import re
import subprocess
import sys

CACHE_PATH = "/run/nas-container-versions.cache.json"
METRICS_DIR = "/var/lib/node_exporter/textfile_collector"
PROM_TARGET = os.path.join(METRICS_DIR, "containers.prom")

UBUNTU_BASE_VERSIONS = {"20.04", "22.04", "24.04", "26.04"}

VERSION_PROBES = [
    ("grafana", ["grafana", "cli", "--version"], r"version\s+([0-9][^\s]+)"),
    ("prometheus", ["/bin/prometheus", "--version"], r"version\s+([0-9][^\s]+)"),
    ("loki", ["/usr/bin/loki", "-version"], r"version\s+([0-9][^\s]+)"),
    ("alloy", ["alloy", "--version"], r"version\s+(v?[0-9][^\s]+)"),
    ("node-exporter", ["/bin/node_exporter", "--version"], r"version\s+([0-9][^\s]+)"),
    ("blackbox-exporter", ["/bin/blackbox_exporter", "--version"], r"version\s+([0-9][^\s]+)"),
    ("cadvisor", ["/usr/bin/cadvisor", "-version"], r"version\s+(v?[0-9][^\s]+)"),
]


def load_cache():
    if os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_cache(cache):
    try:
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, CACHE_PATH)
    except Exception:
        pass


def clean_image_name(img_ref):
    base = img_ref.split("@")[0]
    for prefix in ("docker.io/library/", "docker.io/"):
        if base.startswith(prefix):
            base = base[len(prefix):]
    return base


def parse_started_at(ts_str):
    if not ts_str or ts_str.startswith("0001-01-01"):
        return None
    # Trim nanoseconds to microseconds for fromisoformat compatibility
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$", ts_str)
    if not m:
        return None
    base, frac, tz = m.groups()
    if tz == "Z":
        tz = "+00:00"
    frac_us = (frac or "0")[:6].ljust(6, "0")
    try:
        return datetime.datetime.fromisoformat(f"{base}.{frac_us}{tz}")
    except Exception:
        return None


def probe_binary_version(container_name, img_clean):
    target_hint = f"{container_name} {img_clean}".lower()
    for keyword, cmd, pattern in VERSION_PROBES:
        if keyword in target_hint:
            try:
                out = subprocess.check_output(
                    ["docker", "exec", container_name] + cmd,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=3,
                )
                m = re.search(pattern, out)
                if m:
                    return m.group(1)
            except Exception:
                pass
    return ""


def resolve_version(c, cache):
    name = c["Name"].lstrip("/")
    img_ref = c.get("Config", {}).get("Image", "")
    img_clean = clean_image_name(img_ref)
    img_id = c.get("Image", "")
    running = bool(c.get("State", {}).get("Running"))

    if img_id and img_id in cache:
        return cache[img_id], False

    labels = c.get("Config", {}).get("Labels") or {}
    envs = dict(
        e.split("=", 1) for e in (c.get("Config", {}).get("Env") or []) if "=" in e
    )

    ver = ""
    oci_ver = (labels.get("org.opencontainers.image.version") or "").strip()
    if oci_ver and oci_ver not in UBUNTU_BASE_VERSIONS:
        ver = re.sub(r"-pgvector[0-9.]+-pgvectors[0-9.]+$", "", oci_ver)
    elif "PG_VERSION" in envs:
        ver = envs["PG_VERSION"].split("-")[0]
    elif "REDIS_VERSION" in envs:
        ver = envs["REDIS_VERSION"]
    elif "VALKEY_VERSION" in envs:
        ver = envs["VALKEY_VERSION"]
    else:
        tag = img_clean.split(":")[-1] if ":" in img_clean else ""
        if tag and re.match(r"^v?\d+\.\d+", tag):
            ver = tag

    if not ver and running:
        ver = probe_binary_version(name, img_clean)

    dirty = False
    if ver and img_id:
        cache[img_id] = ver
        dirty = True
    elif not ver:
        ver = img_id.replace("sha256:", "")[:12] or "unknown"

    return ver, dirty


def prom_escape(val):
    return str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def collect():
    names_out = subprocess.check_output(
        ["docker", "ps", "-a", "--format", "{{.Names}}"], text=True
    ).splitlines()
    names = [n.strip() for n in names_out if n.strip()]
    if not names:
        return {}

    inspected = json.loads(
        subprocess.check_output(["docker", "inspect"] + names, text=True)
    )
    cache = load_cache()
    cache_dirty = False
    now = datetime.datetime.now(datetime.timezone.utc)

    active_digests = set()
    result = {}

    for c in sorted(inspected, key=lambda x: x.get("Name", "")):
        name = c["Name"].lstrip("/")
        labels = c.get("Config", {}).get("Labels") or {}
        if labels.get("com.docker.compose.oneoff") == "True":
            continue

        img_ref = c.get("Config", {}).get("Image", "")
        img_clean = clean_image_name(img_ref)
        img_id = c.get("Image", "")
        active_digests.add(img_id)

        stack = labels.get("com.docker.compose.project") or name
        ver, dirty = resolve_version(c, cache)
        if dirty:
            cache_dirty = True

        state = c.get("State") or {}
        running = bool(state.get("Running"))
        health = (state.get("Health") or {}).get("Status", "")

        # Status codes: 2=Healthy, 1=Running (no healthcheck), 3=Starting, 0=Stopped, -1=Unhealthy
        if not running:
            status_code = 0
        elif health == "healthy":
            status_code = 2
        elif health == "unhealthy":
            status_code = -1
        elif health == "starting":
            status_code = 3
        else:
            status_code = 1

        uptime_sec = 0
        if running:
            started_dt = parse_started_at(state.get("StartedAt", ""))
            if started_dt:
                uptime_sec = max(0, int((now - started_dt).total_seconds()))

        restarts = int(c.get("RestartCount") or 0)

        result[name] = {
            "name": name,
            "stack": stack,
            "image": img_clean,
            "version": ver,
            "digest": img_id,
            "short_digest": img_id.replace("sha256:", "")[:12],
            "container_id": (c.get("Id") or "")[:12],
            "running": running,
            "health": health or ("running" if running else state.get("Status", "stopped")),
            "status_code": status_code,
            "uptime_seconds": uptime_sec,
            "restarts": restarts,
        }

    # Prune stale digests from cache
    stale = [k for k in list(cache.keys()) if k not in active_digests]
    if stale:
        for k in stale:
            cache.pop(k, None)
        cache_dirty = True

    if cache_dirty:
        save_cache(cache)

    return result


def write_prom(containers):
    os.makedirs(METRICS_DIR, exist_ok=True)
    lines = [
        "# HELP nas_container_info Docker container metadata and resolved semantic version",
        "# TYPE nas_container_info gauge",
    ]
    for c in containers.values():
        lines.append(
            f'nas_container_info{{name="{prom_escape(c["name"])}",'
            f'stack="{prom_escape(c["stack"])}",'
            f'image="{prom_escape(c["image"])}",'
            f'version="{prom_escape(c["version"])}"}} 1'
        )

    lines += [
        "# HELP nas_container_status Docker container state (2=healthy, 1=running, 3=starting, 0=stopped, -1=unhealthy)",
        "# TYPE nas_container_status gauge",
    ]
    for c in containers.values():
        lines.append(
            f'nas_container_status{{name="{prom_escape(c["name"])}"}} {c["status_code"]}'
        )

    lines += [
        "# HELP nas_container_uptime_seconds Docker container current uptime in seconds (0 if stopped)",
        "# TYPE nas_container_uptime_seconds gauge",
    ]
    for c in containers.values():
        lines.append(
            f'nas_container_uptime_seconds{{name="{prom_escape(c["name"])}"}} {c["uptime_seconds"]}'
        )

    lines += [
        "# HELP nas_container_restarts Docker container RestartCount since creation",
        "# TYPE nas_container_restarts gauge",
    ]
    for c in containers.values():
        lines.append(
            f'nas_container_restarts{{name="{prom_escape(c["name"])}"}} {c["restarts"]}'
        )

    tmp = PROM_TARGET + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, PROM_TARGET)


def main():
    args = set(sys.argv[1:])
    containers = collect()
    if "--no-prom" not in args and os.geteuid() == 0:
        write_prom(containers)
    if "--json" in args:
        print(json.dumps(containers, sort_keys=True))


if __name__ == "__main__":
    main()
