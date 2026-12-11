#!/usr/bin/env python3
"""
Nexus v2.6.0 — Network Fabric System
Fleet management hub for the pr0t31n toolkit. Discovers and manages
tool instances across any network topology — VPN, overlay, cloud, or LAN.
Custom services support for third-party tool monitoring.
Runs on port 6060.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from datetime import timedelta
from pathlib import Path

VERSION = Path(__file__).resolve().parent.joinpath("VERSION").read_text().strip()

from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from flask_socketio import SocketIO, emit

import _auth
from config import NEXUS_DIR, NEXUS_PORT, TOOL_REGISTRY, TOOL_INSTALL_MAP
from models import db as mdb
from services import credential_store

# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

app = Flask(__name__)
app.config["SECRET_KEY"]               = _auth.load_secret_key()
app.config["SESSION_COOKIE_NAME"]      = "nexus_session"
app.config["SESSION_COOKIE_SECURE"]    = False
app.config["SESSION_COOKIE_HTTPONLY"]   = True
app.config["SESSION_COOKIE_SAMESITE"]  = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=30)
_auth.init_auth()
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# Database + credential store
_DB_PATH = NEXUS_DIR / "nexus.db"


def _bootstrap():
    """Initialise the database + credential store.

    Kept out of module scope so that merely importing app.py has no side
    effects — no DB files created, no WAL write-lock taken. Importing for
    tests, tooling or introspection is now safe, and a second process can no
    longer contend with the live daemon's database just by importing. Nexus
    launches via `python3 app.py` (systemd/launchd), so this runs from
    __main__ before any service thread starts; init_db() is idempotent, and no
    module-scope code (blueprints, service singletons) touches the DB until a
    request or a service .start(), both of which happen after this call.
    """
    mdb.init_db(_DB_PATH)
    credential_store.init_credential_store(NEXUS_DIR)

# Register blueprints
from routes.admin import admin_bp
from routes.fleet import fleet_bp
from routes.fabrics import fabrics_bp
from routes.terminal import terminal_bp
from routes.arsenal import arsenal_bp
from routes.enrollment import enrollment_bp
from routes.dispatch import dispatch_bp
from routes.audit import audit_bp
from routes.custom_services import custom_services_bp

for bp in (admin_bp, fleet_bp, fabrics_bp, terminal_bp, arsenal_bp,
           enrollment_bp, dispatch_bp, audit_bp, custom_services_bp):
    app.register_blueprint(bp)


@app.after_request
def _security_headers(response):
    return _auth.apply_security_headers(response)


@app.before_request
def _auth_gate():
    return _auth.auth_gate()


# ---------------------------------------------------------------------------
# Audit middleware (Phase 6)
# ---------------------------------------------------------------------------

from services.audit_middleware import init_audit_middleware
init_audit_middleware(app)


# ---------------------------------------------------------------------------
# Template globals
# ---------------------------------------------------------------------------

@app.context_processor
def _inject_globals():
    return {
        "version": VERSION,
        "app_version": VERSION,
        "services": TOOL_REGISTRY,
    }


# ---------------------------------------------------------------------------
# Fabric Manager + Fleet Discovery (Phase 2)
# ---------------------------------------------------------------------------

from services.fabric_manager import FabricManager
from services.fleet_discovery import FleetDiscovery
from services.ssh_discovery import SSHDiscovery

_fabric_manager = FabricManager(socketio=socketio)
_fleet_discovery = FleetDiscovery(_fabric_manager, socketio=socketio)
# Resolve real hostnames/OS for IP-named scanned nodes over the fleet SSH
# channel, and run a pass right after each scan completes.
_ssh_discovery = SSHDiscovery(socketio=socketio, fleet_discovery=_fleet_discovery)
_fleet_discovery.on_scan_complete = _ssh_discovery.trigger

app.config["fabric_manager"] = _fabric_manager
app.config["fleet_discovery"] = _fleet_discovery
app.config["ssh_discovery"] = _ssh_discovery

# ---------------------------------------------------------------------------
# SSH Terminal + Tunnel Manager (Phase 3)
# ---------------------------------------------------------------------------

from services.ssh_terminal import SSHTerminalManager
from services.ssh_tunnel import SSHTunnelManager

_ssh_terminal = SSHTerminalManager(socketio=socketio, fabric_manager=_fabric_manager)
_ssh_tunnel = SSHTunnelManager(fabric_manager=_fabric_manager)

app.config["ssh_terminal"] = _ssh_terminal
app.config["ssh_tunnel"] = _ssh_tunnel

# ---------------------------------------------------------------------------
# Arsenal Bridge + Version Tracker (Phase 4)
# ---------------------------------------------------------------------------

from services.arsenal_bridge import ArsenalBridge
from services.version_tracker import VersionTracker

_arsenal_bridge = ArsenalBridge(socketio=socketio, fabric_manager=_fabric_manager)
_version_tracker = VersionTracker(socketio=socketio)

app.config["arsenal_bridge"] = _arsenal_bridge
app.config["version_tracker"] = _version_tracker

# ---------------------------------------------------------------------------
# Broker Server + Broker CA (Phase 5)
# ---------------------------------------------------------------------------

_broker = None
try:
    from services.broker_ca import init_broker_ca
    from services.broker import BrokerServer

    _cert_dir = NEXUS_DIR / "certs"
    init_broker_ca(_cert_dir)
    _broker = BrokerServer(socketio=socketio, fabric_manager=_fabric_manager)
    app.config["broker"] = _broker
    app.config["dispatch_broker"] = _broker
except ImportError:
    pass
except Exception as exc:
    import logging
    logging.getLogger("nexus").warning("Broker init failed: %s", exc)

# ---------------------------------------------------------------------------
# Session Monitor + Port Monitor + Retention Reaper + Node Historian (Phase 6)
# ---------------------------------------------------------------------------

from services.session_monitor import SessionMonitor
from services.port_monitor import PortMonitor
from services.retention_reaper import RetentionReaper
from services.node_historian import NodeHistorian

_session_monitor = SessionMonitor(socketio=socketio)
_port_monitor = PortMonitor(socketio=socketio)
_retention_reaper = RetentionReaper(socketio=socketio)
_node_historian = NodeHistorian(socketio=socketio)

app.config["session_monitor"] = _session_monitor
app.config["port_monitor"] = _port_monitor
app.config["retention_reaper"] = _retention_reaper
app.config["node_historian"] = _node_historian


# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("fleet.html")


@app.route("/fleet")
def fleet_page():
    return render_template("fleet.html")


@app.route("/terminal")
def terminal_page():
    return render_template("terminal.html")


@app.route("/arsenal")
def arsenal_page():
    return render_template("arsenal.html")


@app.route("/enrollment")
def enrollment_page():
    return render_template("enrollment.html")


@app.route("/dispatch")
def dispatch_page():
    return render_template("dispatch.html")


@app.route("/audit")
def audit_page():
    return render_template("audit.html")


@app.route("/custom-services")
def services_page():
    return render_template("custom_services.html")


@app.route("/api/install-tool", methods=["POST"])
def api_install_tool():
    import subprocess
    data = request.get_json(force=True, silent=True) or {}
    tool = str(data.get("tool", "")).strip().lower()
    if not tool or tool not in TOOL_INSTALL_MAP:
        valid = sorted(TOOL_INSTALL_MAP.keys())
        return jsonify({"ok": False, "error": f"Unknown tool '{tool}'. Valid: {valid}"}), 400
    script = TOOL_INSTALL_MAP[tool]
    if not Path(script).exists():
        return jsonify({"ok": False, "error": f"Install script not found: {script}"}), 404

    def _run():
        try:
            subprocess.run(
                [sys.executable, script],
                timeout=300, check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name=f"nexus-install-{tool}").start()
    mdb.audit("install_tool", f"Started install: {tool}",
              username=session.get("username", "system"),
              ip=request.remote_addr or "")
    return jsonify({"ok": True, "status": "install_started", "tool": tool})


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if not _auth.validate_csrf(request.form.get("csrf_token")):
            return render_template("login.html", error="Invalid request token.",
                                   csrf_token=_auth.generate_csrf())
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if _auth.verify_credentials(username, password):
            session.permanent = True
            session["authenticated"] = True
            session["username"] = username
            session["role"] = "admin"
            if _auth.must_change_password():
                return redirect(url_for("change_password"))
            mdb.audit("login", "User logged in", username=username,
                      ip=request.remote_addr or "")
            return redirect(url_for("index"))
        return render_template("login.html", error="Invalid credentials.",
                               username=username, csrf_token=_auth.generate_csrf())
    return render_template("login.html", csrf_token=_auth.generate_csrf())


@app.route("/logout")
def logout():
    user = session.get("username", "unknown")
    # Invalidate the session FIRST — logout must always succeed even if the
    # (now best-effort) audit write fails. Previously audit ran first, so a
    # locked-DB 500 aborted before session.clear() and left the user logged in.
    session.clear()
    mdb.audit("logout", "User logged out", username=user,
              ip=request.remote_addr or "")
    return redirect(url_for("login"))


@app.route("/api/session_ping", methods=["POST"])
def session_ping():
    if not session.get("authenticated"):
        return jsonify({"ok": False}), 401
    session.modified = True
    return jsonify({"ok": True})


@app.route("/auth/change-password", methods=["GET", "POST"])
def change_password():
    force = _auth.must_change_password()
    if request.method == "POST":
        if not _auth.validate_csrf(request.form.get("csrf_token")):
            return render_template("change_password.html", error="Invalid request token.",
                                   force=force, csrf_token=_auth.generate_csrf())
        new_pw  = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        if force:
            new_user = request.form.get("new_username", "").strip()
            err = _auth.is_weak_username(new_user)
            if err:
                return render_template("change_password.html", error=err,
                                       force=force, csrf_token=_auth.generate_csrf())
            if len(new_pw) < 8:
                return render_template("change_password.html",
                                       error="Password must be at least 8 characters.",
                                       force=force, csrf_token=_auth.generate_csrf())
            if new_pw != confirm:
                return render_template("change_password.html",
                                       error="Passwords do not match.",
                                       force=force, csrf_token=_auth.generate_csrf())
            err = _auth.is_weak_password(new_pw, new_user)
            if err:
                return render_template("change_password.html", error=err,
                                       force=force, csrf_token=_auth.generate_csrf())
            _auth.update_credentials(new_user, new_pw)
            session["username"] = new_user
            mdb.audit("password_change", "Initial credentials set", username=new_user,
                      ip=request.remote_addr or "")
            return redirect(url_for("index"))
        else:
            current = request.form.get("current_password", "")
            if not _auth.check_current_password(current):
                return render_template("change_password.html",
                                       error="Current password is incorrect.",
                                       force=force, csrf_token=_auth.generate_csrf())
            if len(new_pw) < 8:
                return render_template("change_password.html",
                                       error="Password must be at least 8 characters.",
                                       force=force, csrf_token=_auth.generate_csrf())
            if new_pw != confirm:
                return render_template("change_password.html",
                                       error="Passwords do not match.",
                                       force=force, csrf_token=_auth.generate_csrf())
            err = _auth.is_weak_password(new_pw, _auth.get_username())
            if err:
                return render_template("change_password.html", error=err,
                                       force=force, csrf_token=_auth.generate_csrf())
            _auth.update_password(new_pw)
            mdb.audit("password_change", "Password changed",
                      username=session.get("username", "unknown"),
                      ip=request.remote_addr or "")
            return redirect(url_for("index"))
    return render_template("change_password.html", force=force,
                           csrf_token=_auth.generate_csrf())


# ---------------------------------------------------------------------------
# SocketIO — fleet + terminal + arsenal + broker
# ---------------------------------------------------------------------------

@socketio.on("connect")
def on_connect():
    if not session.get("authenticated"):
        return False
    emit("fleet_update", _fleet_discovery.fleet_payload())


@socketio.on("request_scan")
def on_request_scan():
    if not session.get("authenticated"):
        return
    _fleet_discovery.trigger_scan()


@socketio.on("term_input")
def on_term_input(data):
    if not session.get("authenticated"):
        return
    sid = data.get("session_id", "")
    payload = data.get("data", "")
    if sid and payload:
        _ssh_terminal.send_input(sid, payload)


@socketio.on("term_resize")
def on_term_resize(data):
    if not session.get("authenticated"):
        return
    sid = data.get("session_id", "")
    cols = data.get("cols", 120)
    rows = data.get("rows", 40)
    if sid:
        _ssh_terminal.resize(sid, int(cols), int(rows))


@socketio.on("disconnect")
def on_disconnect():
    _ssh_terminal.disconnect_all(request.sid)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("=" * 56)
    print(f"  Nexus — Network Fabric System  v{VERSION}")
    print(f"  https://0.0.0.0:{NEXUS_PORT}")
    print("=" * 56)
    _bootstrap()
    _fabric_manager.start()
    _fleet_discovery.start()
    _ssh_discovery.start()
    _ssh_terminal.start()
    _ssh_tunnel.start()
    _arsenal_bridge.start()
    _version_tracker.start()
    if _broker:
        _broker.start()
    _session_monitor.start()
    _port_monitor.start()
    _retention_reaper.start()
    _node_historian.start()
    socketio.run(app, debug=False, host="0.0.0.0", port=NEXUS_PORT,
                 allow_unsafe_werkzeug=True, ssl_context=_auth.make_ssl_context())
