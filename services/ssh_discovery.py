"""Nexus v2.6 — SSH Discovery: resolve real hostnames / OS for scanned nodes.

Tier-1 subnet scanning (fleet_discovery) only learns a node's IP, so remote
nodes show up named by their IP, and the same physical host reachable on two
fabrics can't be recognised as one. This service SSHes into each known online
node with the fleet key, reads ``hostname -s`` + ``uname``, and reconciles the
result into ``fleet_nodes``:

  * an IP-named node is RENAMED to its real hostname (+ os_family / arch);
  * if two nodes resolve to the same hostname (same box on two fabrics) they are
    MERGED into one, carrying both fabric addresses.

It is read-only on the target (a single ``hostname; uname`` command over the
authorised fleet SSH channel) and an honest no-op when disabled, when paramiko
is missing, or when no usable key is configured — it never fabricates a name.
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import paramiko
except Exception:  # pragma: no cover - import guard
    paramiko = None

from models import db as mdb

log = logging.getLogger("nexus.ssh_discovery")

# Where the fleet key usually lives when ssh_discovery_key_path is left blank.
_KEY_CANDIDATES = [
    "/Users/pr0t31n/.ssh/fleet_ed25519",
    os.path.expanduser("~/.ssh/fleet_ed25519"),
    "/var/root/.ssh/fleet_ed25519",
]
_UNAME_OS = {"linux": "linux", "darwin": "darwin", "freebsd": "freebsd"}
_INITIAL_DELAY_S = 25  # let the first port scan populate nodes before probing


class SSHDiscovery:
    def __init__(self, socketio=None, fleet_discovery=None):
        self._socketio = socketio
        self._fleet_discovery = fleet_discovery
        self._thread = None
        self._running = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="nexus-ssh-discovery",
        )
        self._thread.start()

    def stop(self):
        self._running = False

    def trigger(self):
        """Run a pass out-of-band (e.g. right after a manual scan)."""
        threading.Thread(
            target=self._safe_run, daemon=True, name="nexus-ssh-disc-trigger",
        ).start()

    # ------------------------------------------------------------------
    # Config (read live each pass so Settings changes take effect)
    # ------------------------------------------------------------------
    def _enabled(self) -> bool:
        return mdb.get_setting("ssh_discovery_enabled", "1") == "1"

    def _user(self) -> str:
        return (mdb.get_setting("ssh_discovery_user", "root") or "root").strip() or "root"

    def _key_path(self) -> str:
        configured = (mdb.get_setting("ssh_discovery_key_path", "") or "").strip()
        if configured:
            configured = os.path.expanduser(configured)
            return configured if os.path.isfile(configured) else ""
        for p in _KEY_CANDIDATES:
            if p and os.path.isfile(p):
                return p
        return ""

    # ------------------------------------------------------------------
    # Loop
    # ------------------------------------------------------------------
    def _loop(self):
        time.sleep(_INITIAL_DELAY_S)
        while self._running:
            self._safe_run()
            try:
                interval = max(300, int(mdb.get_setting("ssh_discovery_interval_s", "7200") or 7200))
            except (TypeError, ValueError):
                interval = 7200
            for _ in range(interval // 5):
                if not self._running:
                    return
                time.sleep(5)

    def _safe_run(self):
        try:
            self.run_once()
        except Exception:
            log.exception("SSH discovery pass failed")

    # ------------------------------------------------------------------
    # The work
    # ------------------------------------------------------------------
    def run_once(self):
        if not self._enabled():
            return
        if paramiko is None:
            log.warning("SSH discovery enabled but paramiko is not installed — skipping")
            return
        key_path = self._key_path()
        if not key_path:
            log.info("SSH discovery: no usable fleet key found — skipping "
                     "(set ssh_discovery_key_path in Settings)")
            return

        with self._lock:
            user = self._user()
            local_ips = self._local_ips()
            nodes = mdb.get_fleet_nodes(status="online")
            # Only SSH into genuine fabric members — nodes that were discovered
            # on a configured network fabric (they carry a node_network_addresses
            # row). This deliberately excludes the local host and any box that
            # merely turned up in a port scan but isn't on a fabric, so Nexus
            # never auto-connects as root to a host it wasn't pointed at.
            targets = [
                n for n in nodes
                if (n.get("ip_primary") or "")
                and n["ip_primary"] not in local_ips
                and not n["ip_primary"].startswith("127.")
                and mdb.get_node_addresses(n["id"])
            ]
            if not targets:
                return

            # Probe concurrently (network-bound), reconcile sequentially — the
            # UNIQUE(hostname) rename/merge must not race against itself.
            results = []
            with ThreadPoolExecutor(max_workers=8) as ex:
                futs = {ex.submit(_probe, n["ip_primary"], user, key_path): n for n in targets}
                for fut in as_completed(futs):
                    node = futs[fut]
                    try:
                        info = fut.result()
                    except Exception:
                        info = None
                    if info:
                        results.append((node, info))

            changed = False
            for node, info in results:
                try:
                    if self._reconcile(node, info):
                        changed = True
                except Exception:
                    log.exception("SSH discovery reconcile failed for node %s", node.get("id"))

        if changed and self._socketio and self._fleet_discovery:
            try:
                self._socketio.emit("fleet_update", self._fleet_discovery.fleet_payload())
            except Exception:
                log.debug("fleet_update emit after SSH discovery failed", exc_info=True)

    def _reconcile(self, node: dict, info: dict) -> bool:
        new_host = (info.get("hostname") or "").strip()
        if not new_host:
            return False

        updates = {}
        if info.get("os_family") and info["os_family"] != (node.get("os_family") or ""):
            updates["os_family"] = info["os_family"]
        if info.get("arch") and info["arch"] != (node.get("arch") or ""):
            updates["arch"] = info["arch"]

        cur_host = node.get("hostname") or ""
        if new_host == cur_host:
            if updates:
                mdb.update_fleet_node(node["id"], **updates)
                return True
            return False

        existing = mdb.get_fleet_node_by_hostname(new_host)
        if existing and existing["id"] != node["id"]:
            # Same physical host already tracked under its real name -> merge
            # this (IP-named) node into it, keeping both fabric addresses.
            carry = {}
            for k in ("os_family", "arch"):
                if info.get(k) and not (existing.get(k) or ""):
                    carry[k] = info[k]
            if not (existing.get("ip_primary") or ""):
                carry["ip_primary"] = node.get("ip_primary") or ""
            if carry:
                mdb.update_fleet_node(existing["id"], **carry)
            mdb.merge_fleet_nodes(node["id"], existing["id"])
            log.info("SSH discovery: merged node %s (%s) into %s (%s)",
                     node["id"], cur_host, existing["id"], new_host)
            return True

        # Clean rename.
        updates["hostname"] = new_host
        mdb.update_fleet_node(node["id"], **updates)
        log.info("SSH discovery: renamed node %s '%s' -> '%s'", node["id"], cur_host, new_host)
        return True

    # ------------------------------------------------------------------
    def _local_ips(self) -> set:
        if self._fleet_discovery and hasattr(self._fleet_discovery, "_get_local_ips"):
            try:
                return set(self._fleet_discovery._get_local_ips())
            except Exception:
                pass
        ips = {"127.0.0.1"}
        try:
            ips.add(socket.gethostbyname(socket.gethostname()))
        except Exception:
            pass
        return ips


def _probe(ip: str, user: str, key_path: str) -> dict | None:
    """SSH in and read hostname/uname. Read-only; returns None on any failure."""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            ip, username=user, key_filename=key_path,
            timeout=5, banner_timeout=5, auth_timeout=5,
            look_for_keys=False, allow_agent=False,
        )
        _in, out, _err = client.exec_command("hostname -s; uname -s; uname -m", timeout=6)
        parts = out.read().decode("utf-8", "replace").split()
    except Exception as e:
        log.debug("SSH probe %s failed: %s", ip, e)
        return None
    finally:
        try:
            client.close()
        except Exception:
            pass

    if not parts:
        return None
    host = parts[0].strip()
    uname_s = parts[1].strip().lower() if len(parts) > 1 else ""
    arch = parts[2].strip() if len(parts) > 2 else ""
    if not host or host.lower() in ("localhost", "(none)"):
        return None
    return {
        "hostname": host,
        "os_family": _UNAME_OS.get(uname_s, uname_s),
        "arch": arch,
    }
