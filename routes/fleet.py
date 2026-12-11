"""Nexus v2.1 — Fleet routes: discovery, nodes, checkin."""
from __future__ import annotations

import ipaddress
import json
import threading

from flask import Blueprint, current_app, jsonify, request, session

from models import db as mdb
from config import TOOL_REGISTRY

fleet_bp = Blueprint("fleet", __name__)


# ---------------------------------------------------------------------------
# Full fleet payload
# ---------------------------------------------------------------------------

@fleet_bp.route("/api/fleet")
def api_fleet():
    nodes = mdb.get_fleet_nodes()
    for n in nodes:
        n["tools"] = mdb.get_tool_instances(n["id"])
        n["addresses"] = mdb.get_node_addresses(n["id"])
    fabrics = mdb.get_fabrics()
    return jsonify({
        "nodes": nodes,
        "fabrics": fabrics,
        "stats": mdb.fleet_stats(),
        "last_scan": _last_scan_iso(),
        "roles": mdb.get_roles(),
    })


# ---------------------------------------------------------------------------
# Manual scan trigger
# ---------------------------------------------------------------------------

@fleet_bp.route("/api/fleet/scan", methods=["POST"])
def api_fleet_scan():
    fd = current_app.config.get("fleet_discovery")
    if fd:
        threading.Thread(target=fd.full_scan, daemon=True).start()
        return jsonify({"ok": True, "status": "scan_started"})
    return jsonify({"ok": False, "error": "Fleet discovery not initialised"}), 503


# ---------------------------------------------------------------------------
# Fleet nodes — list with search/filter
# ---------------------------------------------------------------------------

@fleet_bp.route("/api/fleet/nodes")
def api_fleet_nodes():
    search = request.args.get("search", "").strip()
    status = request.args.get("status", "").strip()
    fabric = request.args.get("fabric", "").strip()
    role = request.args.get("role", "").strip()

    fabric_id = 0
    if fabric:
        try:
            fabric_id = int(fabric)
        except ValueError:
            pass

    nodes = mdb.search_fleet_nodes(
        search=search, status=status,
        fabric_id=fabric_id, role=role,
    )
    for n in nodes:
        n["tools"] = mdb.get_tool_instances(n["id"])
        n["addresses"] = mdb.get_node_addresses(n["id"])
    return jsonify({"nodes": nodes})


# ---------------------------------------------------------------------------
# Single node detail
# ---------------------------------------------------------------------------

@fleet_bp.route("/api/fleet/nodes/<int:node_id>")
def api_fleet_node(node_id: int):
    node = mdb.get_fleet_node(node_id)
    if not node:
        return jsonify({"error": "Node not found"}), 404
    node["tools"] = mdb.get_tool_instances(node_id)
    node["addresses"] = mdb.get_node_addresses(node_id)
    node["credentials"] = mdb.get_credentials(node_id)
    return jsonify(node)


# ---------------------------------------------------------------------------
# Update node
# ---------------------------------------------------------------------------

@fleet_bp.route("/api/fleet/nodes/<int:node_id>", methods=["POST", "PATCH"])
def api_fleet_node_update(node_id: int):
    node = mdb.get_fleet_node(node_id)
    if not node:
        return jsonify({"error": "Node not found"}), 404
    data = request.get_json(force=True, silent=True) or {}
    # 'role' is intentionally NOT a plain field — a role change must go through
    # the classification engine so it is recorded as a sticky manual pin (see
    # the dedicated /role endpoint below). Everything else is a direct update.
    allowed = {"display_name", "device_type", "notes", "vm_role",
               "enrolled", "os_family", "arch"}
    updates = {k: v for k, v in data.items() if k in allowed}
    if not updates:
        return jsonify({"ok": False, "error": "No valid fields to update"}), 400
    mdb.update_fleet_node(node_id, **updates)
    mdb.audit("node_update", f"Updated node {node['hostname']}: {list(updates.keys())}",
              username=session.get("username", "system"),
              ip=request.remote_addr or "")
    return jsonify({"ok": True, "updated": list(updates.keys())})


# ---------------------------------------------------------------------------
# Roles & classification
# ---------------------------------------------------------------------------

def _broadcast_fleet() -> None:
    """Push a fresh fleet payload to all clients after a change."""
    fd = current_app.config.get("fleet_discovery")
    fm = current_app.config.get("fabric_manager")
    if fd and fm and getattr(fm, "socketio", None):
        try:
            fm.socketio.emit("fleet_update", fd.fleet_payload())
        except Exception:
            pass


@fleet_bp.route("/api/roles")
def api_roles():
    return jsonify({"roles": mdb.get_roles()})


@fleet_bp.route("/api/fleet/nodes/<int:node_id>/role", methods=["POST"])
def api_fleet_node_role(node_id: int):
    """Pin a node's role by hand (sticky), or with {"auto": true} drop the pin
    and re-derive from rules/defaults."""
    node = mdb.get_fleet_node(node_id)
    if not node:
        return jsonify({"error": "Node not found"}), 404
    data = request.get_json(force=True, silent=True) or {}
    if data.get("auto"):
        role = mdb.clear_node_role_manual(node_id)
        action = "auto"
    else:
        role = data.get("role", "")
        if not mdb.set_node_role_manual(node_id, role):
            return jsonify({"ok": False, "error": f"Unknown role '{role}'"}), 400
        action = "manual"
    mdb.audit("node_reclassify", f"{node['hostname']} -> role '{role}' ({action})",
              username=session.get("username", "system"),
              ip=request.remote_addr or "")
    _broadcast_fleet()
    return jsonify({"ok": True, "role": role, "source": action})


@fleet_bp.route("/api/fleet/reclassify", methods=["POST"])
def api_fleet_reclassify():
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    n = mdb.reclassify_all()
    _broadcast_fleet()
    return jsonify({"ok": True, "reclassified": n})


# ---- Custom role management -------------------------------------------------

@fleet_bp.route("/api/roles", methods=["POST"])
def api_role_create():
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    d = request.get_json(force=True, silent=True) or {}
    name = (d.get("name") or "").strip().lower()
    label = (d.get("label") or "").strip() or name.title()
    if not name or not name.replace("_", "").replace("-", "").isalnum():
        return jsonify({"ok": False, "error": "Role name must be alphanumeric (/_/-)"}), 400
    if mdb.role_exists(name):
        return jsonify({"ok": False, "error": f"Role '{name}' already exists"}), 409
    rid = mdb.create_role(name, label, d.get("color", "#6b7280"),
                          bool(d.get("show_tab", True)), int(d.get("sort_order", 100)))
    _broadcast_fleet()
    return jsonify({"ok": True, "id": rid})


@fleet_bp.route("/api/roles/<name>", methods=["PUT"])
def api_role_update(name: str):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    d = request.get_json(force=True, silent=True) or {}
    mdb.update_role(name, **{k: d[k] for k in ("label", "color", "show_tab", "sort_order") if k in d})
    _broadcast_fleet()
    return jsonify({"ok": True})


@fleet_bp.route("/api/roles/<name>", methods=["DELETE"])
def api_role_delete(name: str):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    if not mdb.delete_role(name):
        return jsonify({"ok": False, "error": "Cannot delete a builtin or the default role"}), 400
    mdb.reclassify_all()
    _broadcast_fleet()
    return jsonify({"ok": True})


# ---- Classification rules ---------------------------------------------------

_RULE_TYPES = {"ip", "cidr", "hostname", "hostname_glob", "disc_hint"}


def _coerce_fabric_id(v):
    """Normalise a fabric id from JSON: '' / None / 0 → global (None); else int,
    so it compares against node fabric ids (which are integers)."""
    if v in (None, "", 0, "0"):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _rule_with_fabric_name(r: dict) -> dict:
    if r.get("fabric_id"):
        fab = mdb.get_fabric(r["fabric_id"])
        r["fabric_name"] = fab["name"] if fab else ("fabric " + str(r["fabric_id"]))
    else:
        r["fabric_name"] = ""   # global
    return r


@fleet_bp.route("/api/classification-rules")
def api_rules_list():
    rules = [_rule_with_fabric_name(r) for r in mdb.get_classification_rules()]
    return jsonify({"rules": rules})


@fleet_bp.route("/api/classification-rules", methods=["POST"])
def api_rule_create():
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    d = request.get_json(force=True, silent=True) or {}
    mt = (d.get("match_type") or "").strip()
    mv = (d.get("match_value") or "").strip()
    if mt not in _RULE_TYPES:
        return jsonify({"ok": False, "error": f"match_type must be one of {sorted(_RULE_TYPES)}"}), 400
    if not mv:
        return jsonify({"ok": False, "error": "match_value required"}), 400
    role = (d.get("role") or "").strip()
    do_import = bool(d.get("do_import", True))
    if role and not mdb.role_exists(role):
        return jsonify({"ok": False, "error": f"Unknown role '{role}'"}), 400
    if not role and do_import:
        return jsonify({"ok": False, "error": "A rule must set a role, or be an exclude (do_import off)"}), 400
    fabric_id = _coerce_fabric_id(d.get("fabric_id"))
    rid = mdb.create_classification_rule(mt, mv, role, fabric_id, do_import,
                                         bool(d.get("enabled", True)),
                                         int(d.get("sort_order", 100)))
    mdb.reclassify_all()
    _broadcast_fleet()
    return jsonify({"ok": True, "id": rid})


@fleet_bp.route("/api/classification-rules/<int:rule_id>", methods=["PUT"])
def api_rule_update(rule_id: int):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    d = request.get_json(force=True, silent=True) or {}
    allowed = {"fabric_id", "match_type", "match_value", "role",
               "do_import", "enabled", "sort_order"}
    updates = {k: d[k] for k in allowed if k in d}
    if "fabric_id" in updates:
        updates["fabric_id"] = _coerce_fabric_id(updates["fabric_id"])
    if "match_type" in updates and updates["match_type"] not in _RULE_TYPES:
        return jsonify({"ok": False, "error": "Bad match_type"}), 400
    if updates.get("role") and not mdb.role_exists(updates["role"]):
        return jsonify({"ok": False, "error": f"Unknown role '{updates['role']}'"}), 400
    mdb.update_classification_rule(rule_id, **updates)
    mdb.reclassify_all()
    _broadcast_fleet()
    return jsonify({"ok": True})


@fleet_bp.route("/api/classification-rules/<int:rule_id>", methods=["DELETE"])
def api_rule_delete(rule_id: int):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    mdb.delete_classification_rule(rule_id)
    mdb.reclassify_all()
    _broadcast_fleet()
    return jsonify({"ok": True})


@fleet_bp.route("/api/classification/export")
def api_classif_export():
    """Export the role scheme (roles + rules + host-role default) as a portable
    JSON profile, for reuse across environments."""
    roles = [{k: r[k] for k in ("name", "label", "color", "builtin", "is_default", "show_tab", "sort_order")}
             for r in mdb.get_roles()]
    rules = [{k: r[k] for k in ("fabric_id", "match_type", "match_value", "role", "do_import", "enabled", "sort_order")}
             for r in mdb.get_classification_rules()]
    return jsonify({"nexus_role_profile": 1, "roles": roles, "rules": rules,
                    "nexus_host_role": mdb.get_setting("nexus_host_role", "admin")})


@fleet_bp.route("/api/classification/import", methods=["POST"])
def api_classif_import():
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    d = request.get_json(force=True, silent=True) or {}
    prof = d.get("profile") or d
    # Custom roles (skip builtins and existing names).
    for r in prof.get("roles", []):
        if r.get("builtin") or mdb.role_exists(r.get("name", "")):
            continue
        if r.get("name"):
            mdb.create_role(r["name"], r.get("label", r["name"]), r.get("color", "#6b7280"),
                            bool(r.get("show_tab", 1)), int(r.get("sort_order", 100)))
    if d.get("replace_rules"):
        for ex in mdb.get_classification_rules():
            mdb.delete_classification_rule(ex["id"])
    imported = 0
    for r in prof.get("rules", []):
        if r.get("role") and not mdb.role_exists(r["role"]):
            continue
        # A fabric-scoped rule from another environment won't have a matching
        # fabric id here — drop the scope so it imports as a global rule.
        fid = r.get("fabric_id")
        if fid and not mdb.get_fabric(fid):
            fid = None
        mdb.create_classification_rule(
            r["match_type"], r["match_value"], r.get("role", ""), fid,
            bool(r.get("do_import", 1)), bool(r.get("enabled", 1)), int(r.get("sort_order", 100)))
        imported += 1
    if prof.get("nexus_host_role") and mdb.role_exists(prof["nexus_host_role"]):
        mdb.set_setting("nexus_host_role", prof["nexus_host_role"])
    mdb.reclassify_all()
    _broadcast_fleet()
    return jsonify({"ok": True, "rules_imported": imported})


@fleet_bp.route("/api/classification-rules/preview", methods=["POST"])
def api_rules_preview():
    """Dry-run the current rules (plus any posted candidate rules) against all
    nodes, returning the role each WOULD get — without persisting."""
    d = request.get_json(force=True, silent=True) or {}
    extra = d.get("extra_rules") or []
    # Give candidate rules synthetic ids so the matcher's tiebreak works, and
    # normalise their fabric id the same way a saved rule would be.
    for i, r in enumerate(extra):
        r["fabric_id"] = _coerce_fabric_id(r.get("fabric_id"))
        r.setdefault("id", 900000 + i)
        r.setdefault("enabled", 1)
        r.setdefault("sort_order", 50)
        r.setdefault("do_import", 1)
    preview = mdb.preview_classification(extra_rules=extra)
    return jsonify({"nodes": preview,
                    "changed": sum(1 for n in preview if n["changed"])})


@fleet_bp.route("/api/whoami")
def api_whoami():
    """Identify the system the caller is viewing from, by matching the client's
    source IP against known node addresses. Used to badge the 'You' card —
    computed per request because the SocketIO fleet broadcast is shared."""
    ip = request.remote_addr or ""
    node_id = mdb.get_node_id_by_address(ip)
    node = mdb.get_fleet_node(node_id) if node_id else None
    return jsonify({
        "client_ip": ip,
        "node_id": node_id,
        "hostname": node["hostname"] if node else None,
        "role": node["role"] if node else None,
    })


# ---------------------------------------------------------------------------
# Delete node
# ---------------------------------------------------------------------------

@fleet_bp.route("/api/fleet/nodes/<int:node_id>", methods=["DELETE"])
def api_fleet_node_delete(node_id: int):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Admin required"}), 403
    node = mdb.get_fleet_node(node_id)
    if not node:
        return jsonify({"error": "Node not found"}), 404
    mdb.delete_fleet_node(node_id)
    mdb.audit("node_delete", f"Deleted node {node['hostname']}",
              username=session.get("username", "system"),
              ip=request.remote_addr or "")
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Nexus status (self-report for fleet discovery)
# ---------------------------------------------------------------------------

@fleet_bp.route("/api/nexus-status")
def api_nexus_status():
    from pathlib import Path
    version = Path(__file__).resolve().parent.parent.joinpath("VERSION").read_text().strip()
    fd = current_app.config.get("fleet_discovery")
    scanning = fd.is_scanning if fd and hasattr(fd, "is_scanning") else False
    return jsonify({
        "tool": "nexus",
        "version": version,
        "scanning": scanning,
    })


# ---------------------------------------------------------------------------
# Tier 2: Agent / tool checkin
# ---------------------------------------------------------------------------

@fleet_bp.route("/api/fleet/checkin", methods=["POST"])
def api_fleet_checkin():
    api_key = mdb.get_setting("checkin_api_key", "")
    if api_key:
        provided = request.headers.get("X-Nexus-Key", "")
        if provided != api_key:
            return jsonify({"ok": False, "error": "Invalid or missing API key"}), 401

    data = request.get_json(force=True, silent=True) or {}
    hostname = str(data.get("hostname", "")).strip()
    ip = str(data.get("ip", "")).strip()
    if not hostname or not ip:
        return jsonify({"ok": False, "error": "hostname and ip required"}), 400

    node_kwargs = {"ip_primary": ip, "status": "online"}
    for field in ("os_family", "arch", "device_type", "agent_version"):
        val = data.get(field)
        if val:
            node_kwargs[field] = str(val).strip()

    node_id = mdb.upsert_fleet_node(hostname, **node_kwargs)

    _resolve_fabric_membership(node_id, ip)

    tools = data.get("tools") or []
    for t in tools:
        name = str(t.get("name", "")).strip()
        port = int(t.get("port", 0))
        if not name or not port:
            continue
        mdb.upsert_tool_instance(
            node_id, name, port,
            version=str(t.get("version", "")),
            status=str(t.get("status", "online")),
            proto="https",
        )

    fm = current_app.config.get("fabric_manager")
    if fm and hasattr(fm, "socketio") and fm.socketio:
        try:
            fm.socketio.emit("fleet_update", {"type": "checkin", "node_id": node_id})
        except Exception:
            pass

    interval = int(mdb.get_setting("discovery_interval_s", "300"))
    return jsonify({"ok": True, "node_id": node_id, "next_checkin": interval})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resolve_fabric_membership(node_id: int, ip_str: str) -> None:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return
    fabrics = mdb.get_fabrics(enabled_only=True)
    for fab in fabrics:
        try:
            subnets = json.loads(fab.get("subnets", "[]"))
        except (json.JSONDecodeError, TypeError):
            continue
        for subnet_str in subnets:
            try:
                net = ipaddress.ip_network(subnet_str, strict=False)
            except ValueError:
                continue
            if addr in net:
                mdb.upsert_node_address(node_id, fab["id"], ip_str, lane_status="up")
                break


def _last_scan_iso() -> str | None:
    fd = current_app.config.get("fleet_discovery")
    if fd and hasattr(fd, "last_scan") and fd.last_scan:
        return fd.last_scan.isoformat()
    return None
