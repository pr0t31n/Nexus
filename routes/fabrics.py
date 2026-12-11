"""Nexus v2.1 — Fabric routes: CRUD, test, health, types."""
from __future__ import annotations

import ipaddress
import json

from flask import Blueprint, current_app, jsonify, request, session

from models import db as mdb
from config import FABRIC_TYPES, FABRIC_TYPE_FIELDS

fabrics_bp = Blueprint("fabrics", __name__)


# ---------------------------------------------------------------------------
# List all fabrics
# ---------------------------------------------------------------------------

@fabrics_bp.route("/api/fabrics")
def api_fabrics():
    fabrics = mdb.get_fabrics()
    for f in fabrics:
        f["node_count"] = mdb.get_fabric_node_count(f["id"])
    return jsonify({"fabrics": fabrics})


# ---------------------------------------------------------------------------
# Create fabric (Add Network wizard)
# ---------------------------------------------------------------------------

@fabrics_bp.route("/api/fabrics", methods=["POST"])
def api_fabric_create():
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    data = request.get_json(force=True, silent=True) or {}
    name = str(data.get("name", "")).strip()
    ftype = str(data.get("fabric_type", "")).strip()
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    if not ftype or not _valid_fabric_type(ftype):
        return jsonify({"ok": False, "error": f"Invalid fabric_type: {ftype}"}), 400

    subnets = data.get("subnets", [])
    err = _validate_subnets(subnets)
    if err:
        return jsonify({"ok": False, "error": err}), 400

    existing = mdb.get_conn().execute(
        "SELECT id FROM network_fabrics WHERE name = ?", (name,)
    ).fetchone()
    if existing:
        return jsonify({"ok": False, "error": f"Fabric '{name}' already exists"}), 409

    config = data.get("config", {})
    config_public, config_enc = _split_config(ftype, config)

    fid = mdb.create_fabric(
        name=name,
        fabric_type=ftype,
        subnets=json.dumps(subnets),
        config=json.dumps(config_public),
        config_enc=_encrypt_config(config_enc),
        priority=int(data.get("priority", 100)),
        probe_interval=int(data.get("probe_interval", 300)),
        default_role=str(data.get("default_role", "")).strip(),
    )
    mdb.audit("fabric_create", f"Created fabric '{name}' ({ftype})",
              username=session.get("username", "system"),
              ip=request.remote_addr or "")
    return jsonify({"ok": True, "id": fid})


# ---------------------------------------------------------------------------
# Get single fabric (masks secrets)
# ---------------------------------------------------------------------------

@fabrics_bp.route("/api/fabrics/<int:fabric_id>")
def api_fabric(fabric_id: int):
    f = mdb.get_fabric(fabric_id)
    if not f:
        return jsonify({"error": "Fabric not found"}), 404
    f["node_count"] = mdb.get_fabric_node_count(fabric_id)
    f.pop("config_enc", None)
    return jsonify(f)


# ---------------------------------------------------------------------------
# Update fabric
# ---------------------------------------------------------------------------

@fabrics_bp.route("/api/fabrics/<int:fabric_id>", methods=["PUT"])
def api_fabric_update(fabric_id: int):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    f = mdb.get_fabric(fabric_id)
    if not f:
        return jsonify({"error": "Fabric not found"}), 404
    data = request.get_json(force=True, silent=True) or {}

    updates = {}
    if "name" in data:
        new_name = str(data["name"]).strip()
        if new_name and new_name != f["name"]:
            dup = mdb.get_conn().execute(
                "SELECT id FROM network_fabrics WHERE name = ? AND id != ?",
                (new_name, fabric_id),
            ).fetchone()
            if dup:
                return jsonify({"ok": False, "error": f"Name '{new_name}' already in use"}), 409
            updates["name"] = new_name

    if "subnets" in data:
        err = _validate_subnets(data["subnets"])
        if err:
            return jsonify({"ok": False, "error": err}), 400
        updates["subnets"] = json.dumps(data["subnets"])

    if "config" in data:
        config_public, config_enc = _split_config(f["fabric_type"], data["config"])
        updates["config"] = json.dumps(config_public)
        updates["config_enc"] = _encrypt_config(config_enc)

    for key in ("priority", "probe_interval", "enabled", "default_role"):
        if key in data:
            updates[key] = data[key]

    if updates:
        mdb.update_fabric(fabric_id, **updates)
        if "default_role" in updates:
            mdb.reclassify_all()

    mdb.audit("fabric_update", f"Updated fabric '{f['name']}'",
              username=session.get("username", "system"),
              ip=request.remote_addr or "")
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Delete fabric
# ---------------------------------------------------------------------------

@fabrics_bp.route("/api/fabrics/zerotier-roles", methods=["POST"])
def api_zerotier_roles():
    """Fetch a ZeroTier Central network's role-tag enum names live, so the UI
    can build a ZeroTier-role -> Nexus-role mapping. Accepts {network_id,
    api_token} (wizard) or {fabric_id} (existing fabric; decrypts its config)."""
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    d = request.get_json(force=True, silent=True) or {}
    token = (d.get("api_token") or "").strip()
    nid = (d.get("network_id") or "").strip()
    if d.get("fabric_id"):
        fab = mdb.get_fabric(int(d["fabric_id"]))
        fm = current_app.config.get("fabric_manager")
        if fab and fm:
            cfg = fm.get_decrypted_config(fab)
            token = token or cfg.get("api_token", "")
            nid = nid or cfg.get("network_id", "")
    if not token or not nid:
        return jsonify({"ok": False, "error": "network_id and api_token required"}), 400
    from services.fabric_adapters.zerotier import ZeroTierAdapter
    tag_id, enums = ZeroTierAdapter()._resolve_role_tag(
        token, nid, (d.get("role_tag_name") or "role"))
    if tag_id is None:
        return jsonify({"ok": False, "error": "No 'role' tag found on this network"}), 404
    roles = sorted(enums.keys(), key=lambda k: enums[k])
    return jsonify({"ok": True, "tag_id": tag_id, "roles": roles, "enums": enums})


@fabrics_bp.route("/api/fabrics/<int:fabric_id>", methods=["DELETE"])
def api_fabric_delete(fabric_id: int):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    f = mdb.get_fabric(fabric_id)
    if not f:
        return jsonify({"error": "Fabric not found"}), 404
    mdb.delete_fabric(fabric_id)
    mdb.audit("fabric_delete", f"Deleted fabric '{f['name']}'",
              username=session.get("username", "system"),
              ip=request.remote_addr or "")
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Test connection (wizard step 3)
# ---------------------------------------------------------------------------

@fabrics_bp.route("/api/fabrics/test", methods=["POST"])
def api_fabric_test():
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    data = request.get_json(force=True, silent=True) or {}
    ftype = str(data.get("fabric_type", "")).strip()
    config = data.get("config", {})
    if not ftype or not _valid_fabric_type(ftype):
        return jsonify({"ok": False, "error": f"Invalid fabric_type: {ftype}"}), 400

    fm = current_app.config.get("fabric_manager")
    if fm:
        result = fm.test_fabric_connection(ftype, config)
        return jsonify(result)

    return jsonify({
        "ok": True,
        "checks": [{"label": "Adapter not loaded", "passed": False,
                     "detail": f"No adapter for {ftype} (Phase 2 ships 3 adapters)"}],
    })


# ---------------------------------------------------------------------------
# Trigger immediate health check on a fabric
# ---------------------------------------------------------------------------

@fabrics_bp.route("/api/fabrics/<int:fabric_id>/health", methods=["POST"])
def api_fabric_health(fabric_id: int):
    f = mdb.get_fabric(fabric_id)
    if not f:
        return jsonify({"error": "Fabric not found"}), 404
    fm = current_app.config.get("fabric_manager")
    if fm:
        result = fm.check_fabric_health(fabric_id)
        return jsonify(result)
    return jsonify({"ok": False, "error": "Fabric manager not initialised"}), 503


# ---------------------------------------------------------------------------
# Enable/disable fabric toggle
# ---------------------------------------------------------------------------

@fabrics_bp.route("/api/fabrics/<int:fabric_id>/toggle", methods=["POST"])
def api_fabric_toggle(fabric_id: int):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    f = mdb.get_fabric(fabric_id)
    if not f:
        return jsonify({"error": "Fabric not found"}), 404
    new_state = not bool(f.get("enabled", 1))
    mdb.toggle_fabric(fabric_id, new_state)
    action = "enabled" if new_state else "disabled"
    mdb.audit("fabric_toggle", f"Fabric '{f['name']}' {action}",
              username=session.get("username", "system"),
              ip=request.remote_addr or "")
    return jsonify({"ok": True, "enabled": new_state})


# ---------------------------------------------------------------------------
# Fabric types (for Add Network wizard step 1)
# ---------------------------------------------------------------------------

@fabrics_bp.route("/api/local-interfaces")
def api_local_interfaces():
    """Local network interfaces on the Nexus host (name + current IPv4), for the
    Direct-LAN wizard. Cross-platform (macOS + Linux) via psutil; honest empty
    list if psutil is unavailable."""
    return jsonify({"interfaces": _list_local_interfaces()})


def _list_local_interfaces() -> list[dict]:
    try:
        import socket as _sock
        import psutil
    except Exception:
        return []
    try:
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
    except Exception:
        return []
    af_link = getattr(psutil, "AF_LINK", None)
    out = []
    for name, addr_list in addrs.items():
        if name == "lo" or name.startswith("lo"):
            continue  # loopback (lo / lo0)
        st = stats.get(name)
        if st is not None and not st.isup:
            continue  # skip down interfaces
        ip = ""
        cidr = ""
        has_mac = False
        for a in addr_list:
            if a.family == _sock.AF_INET and a.address and not a.address.startswith("127."):
                if not ip:
                    ip = a.address
                    if getattr(a, "netmask", None):
                        try:
                            cidr = str(ipaddress.ip_network(f"{a.address}/{a.netmask}", strict=False))
                        except ValueError:
                            cidr = ""
            elif af_link is not None and a.family == af_link and a.address \
                    and a.address not in ("", "00:00:00:00:00:00"):
                has_mac = True
        # Show interfaces that carry an IPv4 or are a real hardware NIC (has a
        # MAC) — a plugged-in NIC without an IP yet is still selectable. Drops
        # the point-to-point tunnel noise (utunN etc. with neither).
        if ip or has_mac:
            out.append({"name": name, "ip": ip, "cidr": cidr})
    # Interfaces that actually have an IPv4 first, then alphabetical.
    out.sort(key=lambda d: (d["ip"] == "", d["name"]))
    return out


@fabrics_bp.route("/api/fabric-types")
def api_fabric_types():
    fm = current_app.config.get("fabric_manager")
    if fm and hasattr(fm, "get_fabric_types"):
        return jsonify({"types": fm.get_fabric_types()})

    types = []
    for category, type_ids in FABRIC_TYPES.items():
        for tid in type_ids:
            entry = {
                "type_id": tid,
                "category": category,
                "display_name": _type_display_name(tid),
                "fields": FABRIC_TYPE_FIELDS.get(tid, []),
                "has_adapter": tid in _PHASE2_ADAPTERS,
            }
            types.append(entry)
    return jsonify({"types": types})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_PHASE2_ADAPTERS = {"openvpn_cloak", "amneziawg", "direct_lan"}


def _valid_fabric_type(ftype: str) -> bool:
    for types in FABRIC_TYPES.values():
        if ftype in types:
            return True
    return False


def _validate_subnets(subnets: list) -> str | None:
    if not isinstance(subnets, list):
        return "subnets must be a list"
    for s in subnets:
        try:
            ipaddress.ip_network(str(s), strict=False)
        except ValueError:
            return f"Invalid CIDR: {s}"
    return None


def _type_display_name(tid: str) -> str:
    names = {
        "openvpn_cloak": "OpenVPN + Cloak",
        "amneziawg": "AmneziaWG",
        "wireguard": "WireGuard",
        "ipsec_ikev2": "IPSec / IKEv2",
        "openvpn": "OpenVPN",
        "cloudflare_tunnel": "Cloudflare Tunnel",
        "tailscale": "Tailscale",
        "headscale": "Headscale",
        "zerotier": "ZeroTier",
        "nebula": "Nebula",
        "netbird": "NetBird",
        "netmaker": "Netmaker",
        "aws_vpc": "AWS VPC",
        "azure_vnet": "Azure VNet",
        "gcp_vpc": "GCP VPC",
        "linode_vpc": "Linode VPC",
        "digitalocean_vpc": "DigitalOcean VPC",
        "direct_lan": "Direct LAN",
        "proxmox": "Proxmox",
    }
    return names.get(tid, tid.replace("_", " ").title())


def _split_config(ftype: str, config: dict) -> tuple[dict, dict]:
    secret_fields = set()
    for fd in FABRIC_TYPE_FIELDS.get(ftype, []):
        if fd.get("secret"):
            secret_fields.add(fd["name"])
    public = {k: v for k, v in config.items() if k not in secret_fields}
    secret = {k: v for k, v in config.items() if k in secret_fields}
    return public, secret


def _encrypt_config(secret_config: dict) -> str:
    if not secret_config:
        return ""
    try:
        from services import credential_store
        return credential_store.encrypt(json.dumps(secret_config))
    except Exception:
        return json.dumps(secret_config)
