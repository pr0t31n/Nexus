"""Nexus v2.6 — Database schema and connection management."""
from __future__ import annotations

import fnmatch
import ipaddress
import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path

log = logging.getLogger("nexus.db")

_DB_PATH: Path | None = None
_local = threading.local()

SCHEMA_VERSION = 8


def init_db(db_path: Path) -> None:
    global _DB_PATH
    _DB_PATH = db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = get_conn()
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    _create_tables(conn)
    _migrate(conn)
    _create_indexes(conn)
    _seed_defaults(conn)
    _seed_roles(conn)
    conn.commit()


def get_conn() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        if _DB_PATH is None:
            raise RuntimeError("Database not initialised — call init_db() first")
        conn = sqlite3.connect(str(_DB_PATH), check_same_thread=False)
        # Autocommit mode. Python's default (deferred) isolation level opens an
        # implicit transaction on the first write and holds it open until
        # commit(). With ~10 background writer threads and NO rollback anywhere
        # in the codebase, any exception between a write and its commit stranded
        # this thread-local connection mid-transaction — holding the single WAL
        # write lock *indefinitely* and blocking every other writer for the full
        # busy_timeout. That deadlock is what made every DB-touching page take
        # seconds (e.g. a ~10s logout). In autocommit each write statement
        # commits immediately, so no implicit transaction is ever held across
        # Python code and a later error cannot strand the lock. The explicit
        # conn.commit() calls elsewhere become harmless no-ops.
        conn.isolation_level = None
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        # Brief wait to ride out genuine write contention, which is now
        # sub-millisecond (no writer holds the lock beyond a single statement).
        # This was 30000ms, which — on top of the stranded-transaction bug above
        # — turned the deadlock into multi-second, site-wide page loads.
        conn.execute("PRAGMA busy_timeout=5000")
        _local.conn = conn
    return conn


def dict_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return dict(row)


def dict_rows(rows: list) -> list[dict]:
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_TABLE_DDL = """
-- Fleet nodes (physical or virtual machines)
CREATE TABLE IF NOT EXISTS fleet_nodes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    hostname        TEXT NOT NULL,
    display_name    TEXT,
    os_family       TEXT DEFAULT '',
    arch            TEXT DEFAULT '',
    device_type     TEXT DEFAULT 'unknown',
    role            TEXT DEFAULT '',
    vm_role         TEXT,
    ip_primary      TEXT,
    last_seen       TEXT,
    status          TEXT DEFAULT 'offline',
    enrolled        INTEGER DEFAULT 0,
    agent_version   TEXT,
    agent_dist      TEXT DEFAULT 'none',
    winrm_port      INTEGER,
    dispatch_methods TEXT DEFAULT '[]',
    notes           TEXT DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE(hostname)
);

-- Network fabrics (VPN tunnels, overlays, LANs, cloud VPCs)
CREATE TABLE IF NOT EXISTS network_fabrics (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    fabric_type     TEXT NOT NULL,
    subnets         TEXT DEFAULT '[]',
    config          TEXT DEFAULT '{}',
    config_enc      TEXT DEFAULT '',
    priority        INTEGER DEFAULT 100,
    enabled         INTEGER DEFAULT 1,
    status          TEXT DEFAULT 'unknown',
    health_detail   TEXT DEFAULT '',
    probe_interval  INTEGER DEFAULT 300,
    last_health     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE(name)
);

-- Node-to-fabric address mappings (a node can appear on multiple fabrics)
CREATE TABLE IF NOT EXISTS node_network_addresses (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         INTEGER NOT NULL REFERENCES fleet_nodes(id) ON DELETE CASCADE,
    fabric_id       INTEGER NOT NULL REFERENCES network_fabrics(id) ON DELETE CASCADE,
    address         TEXT NOT NULL,
    lane_status     TEXT DEFAULT 'unknown',
    last_seen       TEXT,
    UNIQUE(node_id, fabric_id, address)
);

-- Tool instances discovered on fleet nodes
CREATE TABLE IF NOT EXISTS tool_instances (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         INTEGER NOT NULL REFERENCES fleet_nodes(id) ON DELETE CASCADE,
    tool_name       TEXT NOT NULL,
    port            INTEGER NOT NULL,
    proto           TEXT DEFAULT 'https',
    version         TEXT DEFAULT '',
    status          TEXT DEFAULT 'online',
    scanning        INTEGER DEFAULT 0,
    last_seen       TEXT NOT NULL,
    UNIQUE(node_id, tool_name, port)
);

-- Encrypted credentials for SSH / WinRM / API keys
CREATE TABLE IF NOT EXISTS node_credentials (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         INTEGER REFERENCES fleet_nodes(id) ON DELETE CASCADE,
    label           TEXT NOT NULL,
    cred_type       TEXT NOT NULL DEFAULT 'password',
    username        TEXT DEFAULT '',
    encrypted_value TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- SSH/SOCKS tunnels
CREATE TABLE IF NOT EXISTS tunnels (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         INTEGER NOT NULL REFERENCES fleet_nodes(id) ON DELETE CASCADE,
    fabric_id       INTEGER REFERENCES network_fabrics(id) ON DELETE SET NULL,
    tunnel_type     TEXT NOT NULL DEFAULT 'local',
    local_port      INTEGER NOT NULL,
    remote_host     TEXT NOT NULL,
    remote_port     INTEGER NOT NULL,
    pid             INTEGER,
    status          TEXT DEFAULT 'stopped',
    created_at      TEXT NOT NULL
);

-- Arsenal remote operations log
CREATE TABLE IF NOT EXISTS arsenal_operations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         INTEGER NOT NULL REFERENCES fleet_nodes(id) ON DELETE CASCADE,
    operation       TEXT NOT NULL,
    tool_name       TEXT DEFAULT '',
    status          TEXT DEFAULT 'pending',
    output          TEXT DEFAULT '',
    started_at      TEXT,
    finished_at     TEXT,
    created_at      TEXT NOT NULL
);

-- Append-only audit log
CREATE TABLE IF NOT EXISTS audit_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              TEXT NOT NULL,
    username        TEXT NOT NULL DEFAULT 'system',
    action          TEXT NOT NULL,
    detail          TEXT DEFAULT '',
    ip              TEXT DEFAULT '',
    event_type      TEXT DEFAULT '',
    severity        TEXT DEFAULT 'info',
    resource_type   TEXT DEFAULT '',
    resource_id     TEXT DEFAULT '',
    actor_user_agent TEXT DEFAULT '',
    actor_hostname  TEXT DEFAULT '',
    details_json    TEXT DEFAULT ''
);

-- Users with RBAC roles
CREATE TABLE IF NOT EXISTS users (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    username        TEXT NOT NULL UNIQUE,
    role            TEXT NOT NULL DEFAULT 'viewer',
    created_at      TEXT NOT NULL,
    last_login      TEXT
);

-- Key-value settings (DB-backed config)
CREATE TABLE IF NOT EXISTS settings (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- Enrollment jobs (Phase 5)
CREATE TABLE IF NOT EXISTS enrollment_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         INTEGER NOT NULL REFERENCES fleet_nodes(id) ON DELETE CASCADE,
    fabric_ids      TEXT DEFAULT '[]',
    status          TEXT DEFAULT 'pending',
    result          TEXT DEFAULT '',
    requested_by    TEXT DEFAULT 'system',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- Fleet dispatch jobs (Phase 5)
CREATE TABLE IF NOT EXISTS dispatch_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         INTEGER NOT NULL REFERENCES fleet_nodes(id) ON DELETE CASCADE,
    tool            TEXT NOT NULL DEFAULT '',
    cmd             TEXT DEFAULT '',
    args            TEXT DEFAULT '{}',
    scope           TEXT DEFAULT '',
    dispatch_id     TEXT DEFAULT '',
    cmd_id          TEXT DEFAULT '',
    arsenal_op_id   INTEGER,
    status          TEXT DEFAULT 'pending',
    output          TEXT DEFAULT '',
    requested_by    TEXT DEFAULT 'system',
    started_at      TEXT,
    finished_at     TEXT,
    created_at      TEXT NOT NULL
);

-- Remote session tracking (1yr retention — Phase 6)
CREATE TABLE IF NOT EXISTS remote_sessions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_start TEXT NOT NULL,
    timestamp_end   TEXT,
    method          TEXT NOT NULL,
    interface       TEXT DEFAULT '',
    source_ip       TEXT NOT NULL,
    source_mac      TEXT DEFAULT '',
    source_hostname TEXT DEFAULT '',
    username        TEXT DEFAULT '',
    auth_method     TEXT DEFAULT '',
    auth_result     TEXT NOT NULL DEFAULT 'success',
    session_type    TEXT DEFAULT '',
    key_fingerprint TEXT DEFAULT '',
    geo_ip          TEXT DEFAULT '',
    asn             TEXT DEFAULT '',
    process_name    TEXT DEFAULT '',
    process_pid     INTEGER,
    created_at      TEXT NOT NULL
);

-- Port/service tracking (3yr retention — Phase 6)
CREATE TABLE IF NOT EXISTS service_ports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    port            INTEGER NOT NULL,
    protocol        TEXT NOT NULL DEFAULT 'tcp',
    bind_address    TEXT NOT NULL,
    service_name    TEXT DEFAULT '',
    process_name    TEXT DEFAULT '',
    process_user    TEXT DEFAULT '',
    process_binary  TEXT DEFAULT '',
    binary_hash     TEXT DEFAULT '',
    first_seen      TEXT NOT NULL,
    last_seen       TEXT,
    is_open         INTEGER NOT NULL DEFAULT 1,
    notes           TEXT DEFAULT '',
    whitelisted     INTEGER NOT NULL DEFAULT 0,
    whitelisted_by  TEXT DEFAULT '',
    whitelisted_at  TEXT DEFAULT '',
    whitelisted_reason TEXT DEFAULT '',
    arsenal_tool_match TEXT DEFAULT '',
    firewall_allowed INTEGER,
    created_at      TEXT NOT NULL
);

-- Node/appliance change history (3yr retention — Phase 6)
CREATE TABLE IF NOT EXISTS node_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         TEXT NOT NULL,
    timestamp       TEXT NOT NULL,
    event_type      TEXT NOT NULL,
    old_value       TEXT DEFAULT '',
    new_value       TEXT DEFAULT '',
    details         TEXT DEFAULT '',
    created_at      TEXT NOT NULL
);

-- Custom third-party services (user-defined, DB-backed)
CREATE TABLE IF NOT EXISTS custom_services (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id          TEXT NOT NULL UNIQUE,
    name                TEXT NOT NULL,
    port                INTEGER NOT NULL,
    proto               TEXT NOT NULL DEFAULT 'https',
    description         TEXT DEFAULT '',
    icon                TEXT DEFAULT 'tool',
    enabled             INTEGER DEFAULT 1,
    integration         TEXT NOT NULL DEFAULT 'tcp_only',
    api_endpoint        TEXT DEFAULT '',
    api_method          TEXT DEFAULT 'GET',
    api_auth_type       TEXT DEFAULT 'none',
    api_auth_header     TEXT DEFAULT '',
    api_auth_value_enc  TEXT DEFAULT '',
    api_response_type   TEXT DEFAULT 'json',
    api_status_path     TEXT DEFAULT '',
    api_status_ok_value TEXT DEFAULT '',
    api_verify_tls      INTEGER DEFAULT 0,
    poll_interval_s     INTEGER DEFAULT 0,
    webhook_secret_enc  TEXT DEFAULT '',
    webhook_sig_header  TEXT DEFAULT 'X-Hub-Signature-256',
    webhook_payload_path TEXT DEFAULT '',
    last_status         TEXT DEFAULT '',
    last_status_ts      TEXT DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

-- Node role definitions. User-extensible; fleet/c2/admin are seeded as builtin.
-- 'fleet' is the default role (is_default=1). Roles are generic — no
-- environment-specific meaning is baked into the code.
CREATE TABLE IF NOT EXISTS roles (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    label       TEXT NOT NULL,
    color       TEXT NOT NULL DEFAULT '#6b7280',
    builtin     INTEGER NOT NULL DEFAULT 0,
    is_default  INTEGER NOT NULL DEFAULT 0,
    show_tab    INTEGER NOT NULL DEFAULT 1,
    sort_order  INTEGER NOT NULL DEFAULT 100,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE(name)
);

-- Classification rules: assign a discovered node to a role by IP / CIDR /
-- hostname / hostname glob / discovery hint. fabric_id NULL = a global rule
-- (matches on any fabric); otherwise the rule only matches addresses on that
-- fabric. do_import=0 means "exclude" (do not import a node this rule matches).
CREATE TABLE IF NOT EXISTS classification_rules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    fabric_id   INTEGER REFERENCES network_fabrics(id) ON DELETE CASCADE,
    match_type  TEXT NOT NULL,
    match_value TEXT NOT NULL,
    role        TEXT DEFAULT '',
    do_import   INTEGER NOT NULL DEFAULT 1,
    enabled     INTEGER NOT NULL DEFAULT 1,
    sort_order  INTEGER NOT NULL DEFAULT 100,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""

_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_fleet_status      ON fleet_nodes(status);
CREATE INDEX IF NOT EXISTS idx_tool_node         ON tool_instances(node_id);
CREATE INDEX IF NOT EXISTS idx_addr_node         ON node_network_addresses(node_id);
CREATE INDEX IF NOT EXISTS idx_addr_fabric       ON node_network_addresses(fabric_id);
CREATE INDEX IF NOT EXISTS idx_audit_ts          ON audit_log(ts);
CREATE INDEX IF NOT EXISTS idx_audit_type        ON audit_log(event_type);
CREATE INDEX IF NOT EXISTS idx_arsenal_node      ON arsenal_operations(node_id);
CREATE INDEX IF NOT EXISTS idx_tunnel_node       ON tunnels(node_id);
CREATE INDEX IF NOT EXISTS idx_enroll_node       ON enrollment_jobs(node_id);
CREATE INDEX IF NOT EXISTS idx_dispatch_node     ON dispatch_jobs(node_id);
CREATE INDEX IF NOT EXISTS idx_dispatch_status   ON dispatch_jobs(status);
CREATE INDEX IF NOT EXISTS idx_sessions_start    ON remote_sessions(timestamp_start);
CREATE INDEX IF NOT EXISTS idx_sessions_ip       ON remote_sessions(source_ip);
CREATE INDEX IF NOT EXISTS idx_sessions_method   ON remote_sessions(method);
CREATE INDEX IF NOT EXISTS idx_sessions_result   ON remote_sessions(auth_result);
CREATE INDEX IF NOT EXISTS idx_ports_port        ON service_ports(port);
CREATE INDEX IF NOT EXISTS idx_ports_open        ON service_ports(is_open);
CREATE INDEX IF NOT EXISTS idx_ports_wl          ON service_ports(whitelisted);
CREATE INDEX IF NOT EXISTS idx_node_hist_node    ON node_history(node_id);
CREATE INDEX IF NOT EXISTS idx_node_hist_type    ON node_history(event_type);
CREATE INDEX IF NOT EXISTS idx_node_hist_ts      ON node_history(timestamp);
CREATE INDEX IF NOT EXISTS idx_custom_svc_sid    ON custom_services(service_id);
CREATE INDEX IF NOT EXISTS idx_custom_svc_enabled ON custom_services(enabled);
CREATE INDEX IF NOT EXISTS idx_nodes_role        ON fleet_nodes(role);
CREATE INDEX IF NOT EXISTS idx_rules_fabric      ON classification_rules(fabric_id);
"""


def _create_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(_TABLE_DDL)


def _create_indexes(conn: sqlite3.Connection) -> None:
    conn.executescript(_INDEX_DDL)


def _migrate(conn: sqlite3.Connection) -> None:
    # (column, table, default, type). type defaults to TEXT.
    for row in [
        ("vm_role", "fleet_nodes", None, "TEXT"),
        ("config_enc", "network_fabrics", "''", "TEXT"),
        ("event_type", "audit_log", "''", "TEXT"),
        ("severity", "audit_log", "'info'", "TEXT"),
        ("resource_type", "audit_log", "''", "TEXT"),
        ("resource_id", "audit_log", "''", "TEXT"),
        ("actor_user_agent", "audit_log", "''", "TEXT"),
        ("actor_hostname", "audit_log", "''", "TEXT"),
        ("details_json", "audit_log", "''", "TEXT"),
        # Role-awareness (v2.6.29+)
        ("role_source", "fleet_nodes", "'default'", "TEXT"),
        ("role_rule_id", "fleet_nodes", None, "INTEGER"),
        ("is_nexus_host", "fleet_nodes", "0", "INTEGER"),
        ("disc_role_hint", "fleet_nodes", "''", "TEXT"),
        ("default_role", "network_fabrics", "''", "TEXT"),
    ]:
        col, tbl, default, coltype = (row + ("TEXT",))[:4]
        try:
            defstr = f" DEFAULT {default}" if default is not None else ""
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {coltype}{defstr}")
        except sqlite3.OperationalError:
            pass


# ---------------------------------------------------------------------------
# Role seed (generic defaults; fully editable at runtime)
# ---------------------------------------------------------------------------

_ROLE_SEED = [
    # name,   label,   color,     is_default, sort_order
    ("fleet", "Fleet", "#22c55e", 1, 0),
    ("c2",    "C2",    "#ef4444", 0, 10),
    ("admin", "Admin", "#3b82f6", 0, 20),
]


def _seed_roles(conn: sqlite3.Connection) -> None:
    now = _now()
    for name, label, color, is_default, order in _ROLE_SEED:
        conn.execute(
            "INSERT OR IGNORE INTO roles "
            "(name, label, color, builtin, is_default, show_tab, sort_order, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, ?, 1, ?, ?, ?)",
            (name, label, color, is_default, order, now, now),
        )


# ---------------------------------------------------------------------------
# Default settings seed
# ---------------------------------------------------------------------------

_DEFAULTS = {
    "discovery_interval_s":     "300",
    "offline_threshold_cycles": "3",
    "ssh_discovery_interval_s": "7200",
    "ssh_discovery_enabled":    "1",
    "ssh_discovery_user":       "root",
    "ssh_discovery_key_path":   "",
    "scan_workers":             "32",
    "scan_timeout_s":           "0.4",
    "max_ssh_sessions":         "10",
    "ssh_idle_timeout_s":       "1800",
    "max_terminal_tabs":        "4",
    "tunnel_reaper_interval_s": "60",
    "github_version_interval_s":"1800",
    "checkin_api_key":          "",
    "broker_port":              "5401",
    "default_palette":          "resume",
    "default_mode":             "light",
    "retention_sessions_days":  "365",
    "retention_ports_days":     "1095",
    "retention_audit_days":     "90",
    "retention_node_history_days": "1095",
    "retention_reaper_interval_s": "86400",
    "session_monitor_interval_s":  "30",
    "port_monitor_interval_s":     "60",
    "nexus_host_role":             "admin",
}


def _seed_defaults(conn: sqlite3.Connection) -> None:
    now = _now()
    for key, val in _DEFAULTS.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
            (key, val, now),
        )


# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------

def get_setting(key: str, default: str = "") -> str:
    row = get_conn().execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, _now()),
    )
    conn.commit()


def get_all_settings() -> dict:
    rows = get_conn().execute("SELECT key, value FROM settings ORDER BY key").fetchall()
    return {r["key"]: r["value"] for r in rows}


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

def audit(action: str, detail: str = "", username: str = "system", ip: str = "",
          *, event_type: str = "", severity: str = "info",
          resource_type: str = "", resource_id: str = "",
          user_agent: str = "", hostname: str = "", details_json: str = "") -> None:
    # Audit logging is best-effort observability — it must NEVER raise into the
    # caller's request. A failed audit write (e.g. a transient "database is
    # locked") previously 500'd login/logout/password-change *after* or *before*
    # the real action, leaving the user half-logged-in. Swallow + log instead.
    try:
        conn = get_conn()
        conn.execute(
            "INSERT INTO audit_log "
            "(ts, username, action, detail, ip, event_type, severity, "
            " resource_type, resource_id, actor_user_agent, actor_hostname, details_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (_now(), username, action, detail, ip,
             event_type, severity, resource_type, resource_id,
             user_agent, hostname, details_json),
        )
        conn.commit()
    except Exception:
        log.warning("audit write failed (action=%s) — continuing", action, exc_info=True)


def get_audit_log(limit: int = 200, offset: int = 0) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    return dict_rows(rows)


def get_audit_log_v2(limit: int = 200, offset: int = 0,
                     filters: dict | None = None) -> list[dict]:
    sql = "SELECT * FROM audit_log"
    where, params = _build_where(filters, {
        "event_type": "event_type = ?",
        "severity": "severity = ?",
        "username": "username = ?",
        "from_ts": "ts >= ?",
        "to_ts": "ts <= ?",
        "action": "action = ?",
        "search": "(detail LIKE ? OR details_json LIKE ?)",
    })
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    rows = get_conn().execute(sql, params).fetchall()
    return dict_rows(rows)


def count_audit_log(filters: dict | None = None) -> int:
    sql = "SELECT COUNT(*) AS c FROM audit_log"
    where, params = _build_where(filters, {
        "event_type": "event_type = ?",
        "severity": "severity = ?",
        "username": "username = ?",
        "from_ts": "ts >= ?",
        "to_ts": "ts <= ?",
        "action": "action = ?",
        "search": "(detail LIKE ? OR details_json LIKE ?)",
    })
    if where:
        sql += " WHERE " + " AND ".join(where)
    return get_conn().execute(sql, params).fetchone()["c"]


# ---------------------------------------------------------------------------
# Remote session helpers (Phase 6)
# ---------------------------------------------------------------------------

def insert_session(*, method: str, source_ip: str, auth_result: str = "success",
                   timestamp_start: str = "", timestamp_end: str = "",
                   interface: str = "", source_mac: str = "", source_hostname: str = "",
                   username: str = "", auth_method: str = "", session_type: str = "",
                   key_fingerprint: str = "", geo_ip: str = "", asn: str = "",
                   process_name: str = "", process_pid: int | None = None) -> int:
    conn = get_conn()
    now = _now()
    ts = timestamp_start or now
    cur = conn.execute(
        "INSERT INTO remote_sessions "
        "(timestamp_start, timestamp_end, method, interface, source_ip, source_mac, "
        " source_hostname, username, auth_method, auth_result, session_type, "
        " key_fingerprint, geo_ip, asn, process_name, process_pid, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ts, timestamp_end or None, method, interface, source_ip, source_mac,
         source_hostname, username, auth_method, auth_result, session_type,
         key_fingerprint, geo_ip, asn, process_name, process_pid, now),
    )
    conn.commit()
    return cur.lastrowid


def update_session_end(session_id: int, timestamp_end: str = "") -> bool:
    conn = get_conn()
    conn.execute(
        "UPDATE remote_sessions SET timestamp_end = ? WHERE id = ?",
        (timestamp_end or _now(), session_id),
    )
    conn.commit()
    return True


def get_session(session_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM remote_sessions WHERE id = ?", (session_id,)
    ).fetchone()
    return dict_row(row)


def get_sessions(limit: int = 200, offset: int = 0,
                 filters: dict | None = None) -> list[dict]:
    sql = "SELECT * FROM remote_sessions"
    where, params = _build_where(filters, {
        "method": "method = ?",
        "source_ip": "source_ip = ?",
        "auth_result": "auth_result = ?",
        "username": "username = ?",
        "from_ts": "timestamp_start >= ?",
        "to_ts": "timestamp_start <= ?",
        "interface": "interface = ?",
        "search": "(source_ip LIKE ? OR source_hostname LIKE ? OR username LIKE ?)",
    })
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    rows = get_conn().execute(sql, params).fetchall()
    return dict_rows(rows)


def count_sessions(filters: dict | None = None) -> int:
    sql = "SELECT COUNT(*) AS c FROM remote_sessions"
    where, params = _build_where(filters, {
        "method": "method = ?",
        "source_ip": "source_ip = ?",
        "auth_result": "auth_result = ?",
        "username": "username = ?",
        "from_ts": "timestamp_start >= ?",
        "to_ts": "timestamp_start <= ?",
        "interface": "interface = ?",
        "search": "(source_ip LIKE ? OR source_hostname LIKE ? OR username LIKE ?)",
    })
    if where:
        sql += " WHERE " + " AND ".join(where)
    return get_conn().execute(sql, params).fetchone()["c"]


# ---------------------------------------------------------------------------
# Service port helpers (Phase 6)
# ---------------------------------------------------------------------------

def upsert_service_port(port: int, protocol: str, bind_address: str, *,
                        service_name: str = "", process_name: str = "",
                        process_user: str = "", process_binary: str = "",
                        binary_hash: str = "", arsenal_tool_match: str = "",
                        firewall_allowed: int | None = None) -> int:
    conn = get_conn()
    now = _now()
    existing = conn.execute(
        "SELECT id, is_open FROM service_ports "
        "WHERE port = ? AND protocol = ? AND bind_address = ? AND is_open = 1",
        (port, protocol, bind_address),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE service_ports SET last_seen = ?, service_name = ?, "
            "process_name = ?, process_user = ?, process_binary = ?, "
            "binary_hash = ?, arsenal_tool_match = ?, firewall_allowed = ? "
            "WHERE id = ?",
            (now, service_name, process_name, process_user, process_binary,
             binary_hash, arsenal_tool_match, firewall_allowed, existing["id"]),
        )
        conn.commit()
        return existing["id"]
    cur = conn.execute(
        "INSERT INTO service_ports "
        "(port, protocol, bind_address, service_name, process_name, process_user, "
        " process_binary, binary_hash, first_seen, last_seen, is_open, "
        " arsenal_tool_match, firewall_allowed, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
        (port, protocol, bind_address, service_name, process_name, process_user,
         process_binary, binary_hash, now, now, arsenal_tool_match,
         firewall_allowed, now),
    )
    conn.commit()
    return cur.lastrowid


def close_service_port(port_id: int) -> bool:
    conn = get_conn()
    conn.execute(
        "UPDATE service_ports SET is_open = 0, last_seen = ? WHERE id = ?",
        (_now(), port_id),
    )
    conn.commit()
    return True


def get_service_port(port_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM service_ports WHERE id = ?", (port_id,)
    ).fetchone()
    return dict_row(row)


def get_service_ports(limit: int = 500, offset: int = 0,
                      filters: dict | None = None) -> list[dict]:
    sql = "SELECT * FROM service_ports"
    where, params = _build_where(filters, {
        "port": "port = ?",
        "protocol": "protocol = ?",
        "is_open": "is_open = ?",
        "whitelisted": "whitelisted = ?",
        "from_ts": "first_seen >= ?",
        "to_ts": "first_seen <= ?",
        "search": "(service_name LIKE ? OR process_name LIKE ? OR bind_address LIKE ?)",
    })
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY is_open DESC, last_seen DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    rows = get_conn().execute(sql, params).fetchall()
    return dict_rows(rows)


def count_service_ports(filters: dict | None = None) -> int:
    sql = "SELECT COUNT(*) AS c FROM service_ports"
    where, params = _build_where(filters, {
        "port": "port = ?",
        "protocol": "protocol = ?",
        "is_open": "is_open = ?",
        "whitelisted": "whitelisted = ?",
        "from_ts": "first_seen >= ?",
        "to_ts": "first_seen <= ?",
        "search": "(service_name LIKE ? OR process_name LIKE ? OR bind_address LIKE ?)",
    })
    if where:
        sql += " WHERE " + " AND ".join(where)
    return get_conn().execute(sql, params).fetchone()["c"]


def get_open_service_ports() -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM service_ports WHERE is_open = 1 ORDER BY port"
    ).fetchall()
    return dict_rows(rows)


def whitelist_port(port_id: int, by: str, reason: str) -> bool:
    conn = get_conn()
    conn.execute(
        "UPDATE service_ports SET whitelisted = 1, whitelisted_by = ?, "
        "whitelisted_at = ?, whitelisted_reason = ? WHERE id = ?",
        (by, _now(), reason, port_id),
    )
    conn.commit()
    return True


def unwhitelist_port(port_id: int) -> bool:
    conn = get_conn()
    conn.execute(
        "UPDATE service_ports SET whitelisted = 0, whitelisted_by = '', "
        "whitelisted_at = '', whitelisted_reason = '' WHERE id = ?",
        (port_id,),
    )
    conn.commit()
    return True


def update_service_port_seen(port_id: int, ts: str = "") -> bool:
    conn = get_conn()
    conn.execute(
        "UPDATE service_ports SET last_seen = ? WHERE id = ?",
        (ts or _now(), port_id),
    )
    conn.commit()
    return True


def get_service_port_hash(port_id: int) -> str:
    row = get_conn().execute(
        "SELECT binary_hash FROM service_ports WHERE id = ?", (port_id,)
    ).fetchone()
    return row["binary_hash"] if row else ""


def update_service_port_hash(port_id: int, binary_hash: str) -> bool:
    conn = get_conn()
    conn.execute(
        "UPDATE service_ports SET binary_hash = ? WHERE id = ?",
        (binary_hash, port_id),
    )
    conn.commit()
    return True


def is_service_port_whitelisted(port_id: int) -> bool:
    row = get_conn().execute(
        "SELECT whitelisted FROM service_ports WHERE id = ?", (port_id,)
    ).fetchone()
    return bool(row and row["whitelisted"])


def update_port_notes(port_id: int, notes: str) -> bool:
    conn = get_conn()
    conn.execute(
        "UPDATE service_ports SET notes = ? WHERE id = ?",
        (notes, port_id),
    )
    conn.commit()
    return True


# ---------------------------------------------------------------------------
# Node history helpers (Phase 6)
# ---------------------------------------------------------------------------

def insert_node_event(node_id: str, event_type: str,
                      old_value: str = "", new_value: str = "",
                      details: str = "") -> int:
    conn = get_conn()
    now = _now()
    cur = conn.execute(
        "INSERT INTO node_history "
        "(node_id, timestamp, event_type, old_value, new_value, details, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (str(node_id), now, event_type, old_value, new_value, details, now),
    )
    conn.commit()
    return cur.lastrowid


def get_node_history(node_id: str, limit: int = 200, offset: int = 0,
                     filters: dict | None = None) -> list[dict]:
    base_filters = dict(filters) if filters else {}
    base_filters["node_id"] = str(node_id)
    return get_all_node_history(limit, offset, base_filters)


def get_all_node_history(limit: int = 200, offset: int = 0,
                         filters: dict | None = None) -> list[dict]:
    sql = "SELECT * FROM node_history"
    where, params = _build_where(filters, {
        "node_id": "node_id = ?",
        "event_type": "event_type = ?",
        "from_ts": "timestamp >= ?",
        "to_ts": "timestamp <= ?",
        "search": "(old_value LIKE ? OR new_value LIKE ? OR details LIKE ?)",
    })
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    rows = get_conn().execute(sql, params).fetchall()
    return dict_rows(rows)


def count_node_history(filters: dict | None = None) -> int:
    sql = "SELECT COUNT(*) AS c FROM node_history"
    where, params = _build_where(filters, {
        "node_id": "node_id = ?",
        "event_type": "event_type = ?",
        "from_ts": "timestamp >= ?",
        "to_ts": "timestamp <= ?",
        "search": "(old_value LIKE ? OR new_value LIKE ? OR details LIKE ?)",
    })
    if where:
        sql += " WHERE " + " AND ".join(where)
    return get_conn().execute(sql, params).fetchone()["c"]


# ---------------------------------------------------------------------------
# Fleet node helpers
# ---------------------------------------------------------------------------

def upsert_fleet_node(hostname: str, **kwargs) -> int:
    conn = get_conn()
    now = _now()
    existing = conn.execute(
        "SELECT id FROM fleet_nodes WHERE hostname = ?", (hostname,)
    ).fetchone()
    if existing:
        sets = ", ".join(f"{k} = ?" for k in kwargs)
        if sets:
            vals = list(kwargs.values()) + [now, existing["id"]]
            conn.execute(
                f"UPDATE fleet_nodes SET {sets}, updated_at = ? WHERE id = ?", vals
            )
        conn.commit()
        return existing["id"]
    cols = ["hostname", "created_at", "updated_at"] + list(kwargs.keys())
    vals = [hostname, now, now] + list(kwargs.values())
    placeholders = ", ".join("?" for _ in cols)
    col_names = ", ".join(cols)
    cur = conn.execute(
        f"INSERT INTO fleet_nodes ({col_names}) VALUES ({placeholders})", vals
    )
    conn.commit()
    return cur.lastrowid


def get_fleet_nodes(status: str | None = None) -> list[dict]:
    conn = get_conn()
    if status:
        rows = conn.execute(
            "SELECT * FROM fleet_nodes WHERE status = ? ORDER BY hostname", (status,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM fleet_nodes ORDER BY hostname"
        ).fetchall()
    return dict_rows(rows)


def get_fleet_node(node_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM fleet_nodes WHERE id = ?", (node_id,)
    ).fetchone()
    return dict_row(row)


def update_fleet_node(node_id: int, **kwargs) -> bool:
    conn = get_conn()
    if not kwargs:
        return False
    existing = conn.execute(
        "SELECT id FROM fleet_nodes WHERE id = ?", (node_id,)
    ).fetchone()
    if not existing:
        return False
    sets = ", ".join(f"{k} = ?" for k in kwargs)
    vals = list(kwargs.values()) + [_now(), node_id]
    conn.execute(
        f"UPDATE fleet_nodes SET {sets}, updated_at = ? WHERE id = ?", vals
    )
    conn.commit()
    return True


def delete_fleet_node(node_id: int) -> bool:
    conn = get_conn()
    conn.execute("DELETE FROM fleet_nodes WHERE id = ?", (node_id,))
    conn.commit()
    return True


def get_node_id_by_address(address: str) -> int | None:
    """Return the id of the fleet node that already owns this address on any
    fabric, or None. Lets discovery attach to the existing node instead of
    minting a duplicate keyed by a bare IP or a provider-supplied member name."""
    row = get_conn().execute(
        "SELECT node_id FROM node_network_addresses WHERE address = ? LIMIT 1",
        (address,),
    ).fetchone()
    return row["node_id"] if row else None


def get_fleet_node_by_hostname(hostname: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM fleet_nodes WHERE hostname = ?", (hostname,)
    ).fetchone()
    return dict_row(row)


def merge_fleet_nodes(src_id: int, dst_id: int) -> bool:
    """Fold node src into dst, then delete src. Used when SSH discovery finds
    that two nodes are really the same physical host (e.g. the same box reached
    on two fabrics, so it was scanned once per fabric under different IPs). dst
    is the survivor. UPDATE OR IGNORE moves src's addresses + tool instances
    onto dst and drops any that would duplicate dst's existing rows under the
    UNIQUE(node_id,fabric_id,address) / UNIQUE(node_id,tool_name,port)
    constraints; deleting src then cascades away whatever collided plus its
    history."""
    if src_id == dst_id:
        return False
    conn = get_conn()
    conn.execute("UPDATE OR IGNORE node_network_addresses SET node_id = ? WHERE node_id = ?",
                 (dst_id, src_id))
    conn.execute("UPDATE OR IGNORE tool_instances SET node_id = ? WHERE node_id = ?",
                 (dst_id, src_id))
    conn.execute("DELETE FROM fleet_nodes WHERE id = ?", (src_id,))
    conn.commit()
    return True


def search_fleet_nodes(search: str = "", status: str = "",
                       fabric_id: int = 0, role: str = "") -> list[dict]:
    conn = get_conn()
    sql = "SELECT DISTINCT fn.* FROM fleet_nodes fn"
    joins = []
    where = []
    params: list = []

    if fabric_id:
        joins.append(
            "JOIN node_network_addresses na ON na.node_id = fn.id"
        )
        where.append("na.fabric_id = ?")
        params.append(fabric_id)

    if search:
        where.append("(fn.hostname LIKE ? OR fn.display_name LIKE ? OR fn.ip_primary LIKE ?)")
        pat = f"%{search}%"
        params.extend([pat, pat, pat])

    if status:
        where.append("fn.status = ?")
        params.append(status)

    if role:
        where.append("fn.role = ?")
        params.append(role)

    if joins:
        sql += " " + " ".join(joins)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY fn.hostname"

    rows = conn.execute(sql, params).fetchall()
    return dict_rows(rows)


# ---------------------------------------------------------------------------
# Tool instance helpers
# ---------------------------------------------------------------------------

def upsert_tool_instance(node_id: int, tool_name: str, port: int, **kwargs) -> int:
    conn = get_conn()
    now = _now()
    existing = conn.execute(
        "SELECT id FROM tool_instances WHERE node_id = ? AND tool_name = ? AND port = ?",
        (node_id, tool_name, port),
    ).fetchone()
    if existing:
        sets = ", ".join(f"{k} = ?" for k in kwargs)
        if sets:
            vals = list(kwargs.values()) + [now, existing["id"]]
            conn.execute(
                f"UPDATE tool_instances SET {sets}, last_seen = ? WHERE id = ?", vals
            )
        else:
            conn.execute(
                "UPDATE tool_instances SET last_seen = ? WHERE id = ?",
                (now, existing["id"]),
            )
        conn.commit()
        return existing["id"]
    cols = ["node_id", "tool_name", "port", "last_seen"] + list(kwargs.keys())
    vals = [node_id, tool_name, port, now] + list(kwargs.values())
    placeholders = ", ".join("?" for _ in cols)
    col_names = ", ".join(cols)
    cur = conn.execute(
        f"INSERT INTO tool_instances ({col_names}) VALUES ({placeholders})", vals
    )
    conn.commit()
    return cur.lastrowid


def get_tool_instances(node_id: int | None = None) -> list[dict]:
    conn = get_conn()
    if node_id is not None:
        rows = conn.execute(
            "SELECT * FROM tool_instances WHERE node_id = ? ORDER BY tool_name",
            (node_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM tool_instances ORDER BY tool_name"
        ).fetchall()
    return dict_rows(rows)


def mark_stale_tools_offline(threshold_cycles: int, scan_interval_s: int) -> int:
    conn = get_conn()
    cutoff_seconds = threshold_cycles * scan_interval_s
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=cutoff_seconds)).isoformat()
    cur = conn.execute(
        "UPDATE tool_instances SET status = 'offline' "
        "WHERE status = 'online' AND last_seen < ?",
        (cutoff,),
    )
    conn.commit()
    return cur.rowcount


def mark_stale_nodes_offline() -> int:
    conn = get_conn()
    cur = conn.execute(
        "UPDATE fleet_nodes SET status = 'offline', updated_at = ? "
        "WHERE status = 'online' AND id NOT IN ("
        "  SELECT DISTINCT node_id FROM tool_instances WHERE status = 'online'"
        ")",
        (_now(),),
    )
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------------------
# Network fabric helpers
# ---------------------------------------------------------------------------

def create_fabric(name: str, fabric_type: str, **kwargs) -> int:
    conn = get_conn()
    now = _now()
    cols = ["name", "fabric_type", "created_at", "updated_at"] + list(kwargs.keys())
    vals = [name, fabric_type, now, now] + list(kwargs.values())
    placeholders = ", ".join("?" for _ in cols)
    col_names = ", ".join(cols)
    cur = conn.execute(
        f"INSERT INTO network_fabrics ({col_names}) VALUES ({placeholders})", vals
    )
    conn.commit()
    return cur.lastrowid


def get_fabrics(enabled_only: bool = False) -> list[dict]:
    conn = get_conn()
    if enabled_only:
        rows = conn.execute(
            "SELECT * FROM network_fabrics WHERE enabled = 1 ORDER BY priority, name"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM network_fabrics ORDER BY priority, name"
        ).fetchall()
    return dict_rows(rows)


def get_fabric(fabric_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM network_fabrics WHERE id = ?", (fabric_id,)
    ).fetchone()
    return dict_row(row)


def update_fabric(fabric_id: int, **kwargs) -> bool:
    conn = get_conn()
    if not kwargs:
        return False
    existing = conn.execute(
        "SELECT id FROM network_fabrics WHERE id = ?", (fabric_id,)
    ).fetchone()
    if not existing:
        return False
    sets = ", ".join(f"{k} = ?" for k in kwargs)
    vals = list(kwargs.values()) + [_now(), fabric_id]
    conn.execute(
        f"UPDATE network_fabrics SET {sets}, updated_at = ? WHERE id = ?", vals
    )
    conn.commit()
    return True


def delete_fabric(fabric_id: int) -> bool:
    conn = get_conn()
    conn.execute("DELETE FROM node_network_addresses WHERE fabric_id = ?", (fabric_id,))
    conn.execute("DELETE FROM network_fabrics WHERE id = ?", (fabric_id,))
    conn.commit()
    # Deleting a fabric removes its address rows but leaves the nodes behind.
    # A node that discovery only ever reached through that fabric (e.g. a
    # subnet/ping-sweep hit) is now unreachable and empty — prune it so the
    # fleet view isn't flooded with orphans after a network is removed.
    prune_orphan_nodes()
    return True


def prune_orphan_nodes() -> int:
    """Delete fleet nodes that have no network address on ANY fabric — they have
    no lane to reach them, so they're gone once the fabric that discovered them
    is removed. Tool instances are node-scoped (not fabric-scoped) and do NOT
    keep such a node alive; they are stale and cascade-delete with the node.
    The local Nexus host is the one legitimate address-less node (it is
    self-registered by the local scan), so it is explicitly spared via
    is_nexus_host."""
    conn = get_conn()
    cur = conn.execute(
        "DELETE FROM fleet_nodes "
        "WHERE id NOT IN (SELECT node_id FROM node_network_addresses) "
        "AND COALESCE(is_nexus_host, 0) = 0"
    )
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------

def get_roles() -> list[dict]:
    return dict_rows(get_conn().execute(
        "SELECT * FROM roles ORDER BY sort_order, label").fetchall())


def get_role(name: str) -> dict | None:
    return dict_row(get_conn().execute(
        "SELECT * FROM roles WHERE name = ?", (name,)).fetchone())


def role_exists(name: str) -> bool:
    if not name:
        return False
    return get_conn().execute(
        "SELECT 1 FROM roles WHERE name = ?", (name,)).fetchone() is not None


def get_default_role_name() -> str:
    row = get_conn().execute(
        "SELECT name FROM roles WHERE is_default = 1 ORDER BY sort_order LIMIT 1").fetchone()
    return row["name"] if row else "fleet"


def create_role(name: str, label: str, color: str = "#6b7280",
                show_tab: bool = True, sort_order: int = 100) -> int:
    conn = get_conn()
    now = _now()
    cur = conn.execute(
        "INSERT INTO roles (name, label, color, builtin, is_default, show_tab, sort_order, created_at, updated_at) "
        "VALUES (?, ?, ?, 0, 0, ?, ?, ?, ?)",
        (name, label, color, 1 if show_tab else 0, sort_order, now, now),
    )
    conn.commit()
    return cur.lastrowid


def update_role(name: str, **kwargs) -> bool:
    allowed = {"label", "color", "show_tab", "sort_order"}
    sets = {k: v for k, v in kwargs.items() if k in allowed}
    if not sets:
        return False
    conn = get_conn()
    cols = ", ".join(f"{k} = ?" for k in sets)
    conn.execute(f"UPDATE roles SET {cols}, updated_at = ? WHERE name = ?",
                 list(sets.values()) + [_now(), name])
    conn.commit()
    return True


def delete_role(name: str) -> bool:
    """Delete a non-builtin, non-default role. Nodes and rules referencing it
    are moved to the default role so nothing is orphaned."""
    role = get_role(name)
    if not role or role["builtin"] or role["is_default"]:
        return False
    conn = get_conn()
    default = get_default_role_name()
    conn.execute("UPDATE fleet_nodes SET role = ? WHERE role = ?", (default, name))
    conn.execute("UPDATE classification_rules SET role = ? WHERE role = ?", (default, name))
    conn.execute("DELETE FROM roles WHERE name = ?", (name,))
    conn.commit()
    return True


# ---------------------------------------------------------------------------
# Classification rules
# ---------------------------------------------------------------------------

def get_classification_rules(fabric_id: int | None = "__all__") -> list[dict]:
    """fabric_id='__all__' (default) returns every rule; None returns only
    global rules; an int returns that fabric's rules."""
    conn = get_conn()
    if fabric_id == "__all__":
        rows = conn.execute(
            "SELECT * FROM classification_rules ORDER BY sort_order, id").fetchall()
    elif fabric_id is None:
        rows = conn.execute(
            "SELECT * FROM classification_rules WHERE fabric_id IS NULL ORDER BY sort_order, id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM classification_rules WHERE fabric_id = ? ORDER BY sort_order, id",
            (fabric_id,)).fetchall()
    return dict_rows(rows)


def create_classification_rule(match_type: str, match_value: str, role: str = "",
                               fabric_id: int | None = None, do_import: bool = True,
                               enabled: bool = True, sort_order: int = 100) -> int:
    conn = get_conn()
    now = _now()
    cur = conn.execute(
        "INSERT INTO classification_rules "
        "(fabric_id, match_type, match_value, role, do_import, enabled, sort_order, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (fabric_id, match_type, match_value, role,
         1 if do_import else 0, 1 if enabled else 0, sort_order, now, now),
    )
    conn.commit()
    return cur.lastrowid


def update_classification_rule(rule_id: int, **kwargs) -> bool:
    allowed = {"fabric_id", "match_type", "match_value", "role",
               "do_import", "enabled", "sort_order"}
    sets = {k: v for k, v in kwargs.items() if k in allowed}
    if not sets:
        return False
    conn = get_conn()
    cols = ", ".join(f"{k} = ?" for k in sets)
    conn.execute(f"UPDATE classification_rules SET {cols}, updated_at = ? WHERE id = ?",
                 list(sets.values()) + [_now(), rule_id])
    conn.commit()
    return True


def delete_classification_rule(rule_id: int) -> bool:
    conn = get_conn()
    conn.execute("DELETE FROM classification_rules WHERE id = ?", (rule_id,))
    conn.commit()
    return True


# ---------------------------------------------------------------------------
# Classification engine
# ---------------------------------------------------------------------------

# Specificity scores — exact IP beats exact hostname beats longest-prefix CIDR
# beats hostname glob beats discovery hint. CIDR adds its prefix length so a
# tighter subnet wins, while still ranking below an exact hostname.
_SPEC_IP = 10000
_SPEC_HOSTNAME = 9000
_SPEC_CIDR_BASE = 1000
_SPEC_GLOB = 500
_SPEC_HINT = 100


def _rule_specificity(rule: dict, hostname: str, addr_pairs: list[tuple],
                      disc_hint: str) -> int | None:
    """Return a match-specificity score for a rule against a node, or None if
    it doesn't match. addr_pairs is [(fabric_id, address), ...]. A fabric-scoped
    rule only considers addresses on its own fabric."""
    mt = rule["match_type"]
    mv = (rule["match_value"] or "").strip()
    if not mv:
        return None
    fid = rule["fabric_id"]
    if fid is None:
        addrs = [a for _, a in addr_pairs]
    else:
        addrs = [a for f, a in addr_pairs if f == fid]

    if mt == "ip":
        return _SPEC_IP if mv in addrs else None
    if mt == "hostname":
        return _SPEC_HOSTNAME if hostname and hostname.lower() == mv.lower() else None
    if mt == "cidr":
        try:
            net = ipaddress.ip_network(mv, strict=False)
        except ValueError:
            return None
        for a in addrs:
            try:
                if ipaddress.ip_address(a) in net:
                    return _SPEC_CIDR_BASE + net.prefixlen
            except ValueError:
                continue
        return None
    if mt == "hostname_glob":
        return _SPEC_GLOB if hostname and fnmatch.fnmatch(hostname.lower(), mv.lower()) else None
    if mt == "disc_hint":
        return _SPEC_HINT if disc_hint and disc_hint.lower() == mv.lower() else None
    return None


def _best_rule_from(rules: list[dict], hostname: str, addr_pairs: list[tuple],
                    disc_hint: str, fabric_ids: set) -> dict | None:
    """Most-specific matching rule from a supplied list (global + the node's
    fabrics; disabled rules ignored). Ties break on lower sort_order then id.
    Taking the rule list as an argument lets both the live engine and the
    dry-run preview share one matcher."""
    best = None  # (key, rule)
    for r in rules:
        if not r.get("enabled", 1):
            continue
        fid = r.get("fabric_id")
        if fid is not None and fid not in fabric_ids:
            continue
        spec = _rule_specificity(r, hostname, addr_pairs, disc_hint)
        if spec is None:
            continue
        key = (spec, -r.get("sort_order", 100), -r["id"])
        if best is None or key > best[0]:
            best = (key, r)
    return best[1] if best else None


def _best_rule(hostname: str, addr_pairs: list[tuple], disc_hint: str,
               fabric_ids: set) -> dict | None:
    return _best_rule_from(get_classification_rules(), hostname, addr_pairs, disc_hint, fabric_ids)


def _resolve_role(hostname: str, addr_pairs: list[tuple], disc_hint: str,
                  is_nexus_host: bool, rules: list[dict],
                  cur_source: str | None = None, cur_role: str | None = None) -> tuple:
    """Pure precedence resolver -> (role, source, rule_id). Reads roles/fabrics/
    settings but not nodes, so it works for both live classification and a
    hypothetical preview (just vary `rules`)."""
    if cur_source == "manual" and cur_role:
        return (cur_role, "manual", None)
    fabric_ids = {f for f, _ in addr_pairs}
    rule = _best_rule_from(rules, hostname, addr_pairs, disc_hint, fabric_ids)
    if rule is not None and rule.get("role") and role_exists(rule["role"]):
        return (rule["role"], "rule", rule["id"])
    if is_nexus_host:
        host_role = get_setting("nexus_host_role", "admin")
        if role_exists(host_role):
            return (host_role, "nexus_host", None)
    for fid in fabric_ids:
        fab = get_fabric(fid)
        if fab and (fab.get("default_role") or "").strip() and role_exists(fab["default_role"].strip()):
            return (fab["default_role"].strip(), "fabric", None)
    return (get_default_role_name(), "default", None)


def _apply_role(node_id: int, role: str, source: str, rule_id: int | None) -> None:
    conn = get_conn()
    conn.execute(
        "UPDATE fleet_nodes SET role = ?, role_source = ?, role_rule_id = ?, updated_at = ? WHERE id = ?",
        (role, source, rule_id, _now(), node_id))
    conn.commit()


def _node_addr_pairs(node_id: int) -> list[tuple]:
    return [(r["fabric_id"], r["address"]) for r in get_conn().execute(
        "SELECT fabric_id, address FROM node_network_addresses WHERE node_id = ?",
        (node_id,)).fetchall()]


def classify_node(node_id: int, rules: list[dict] | None = None) -> str | None:
    """Compute and persist a node's role by precedence:
    manual (sticky) > rule > nexus-host default > fabric default > global default."""
    node = get_fleet_node(node_id)
    if not node:
        return None
    if rules is None:
        rules = get_classification_rules()
    role, source, rule_id = _resolve_role(
        node.get("hostname") or "", _node_addr_pairs(node_id),
        node.get("disc_role_hint") or "", bool(node.get("is_nexus_host")),
        rules, node.get("role_source"), node.get("role"))
    _apply_role(node_id, role, source, rule_id)
    return role


def preview_classification(extra_rules: list[dict] | None = None) -> list[dict]:
    """Dry-run: what role every node WOULD get under the current rules plus any
    hypothetical `extra_rules`, without persisting anything. Powers the settings
    'test rules' preview."""
    rules = get_classification_rules()
    if extra_rules:
        rules = rules + extra_rules
    out = []
    for node in get_fleet_nodes():
        role, source, _ = _resolve_role(
            node.get("hostname") or "", _node_addr_pairs(node["id"]),
            node.get("disc_role_hint") or "", bool(node.get("is_nexus_host")),
            rules, node.get("role_source"), node.get("role"))
        out.append({
            "id": node["id"], "hostname": node["hostname"],
            "current": node.get("role") or "", "predicted": role,
            "source": source, "changed": (node.get("role") or "") != role,
        })
    return out


def set_node_role_manual(node_id: int, role: str) -> bool:
    """Pin a node's role by hand. Sticks across re-discovery."""
    if not role_exists(role):
        return False
    _apply_role(node_id, role, "manual", None)
    return True


def clear_node_role_manual(node_id: int) -> str | None:
    """Drop a manual pin and re-derive the role from rules/defaults."""
    conn = get_conn()
    conn.execute("UPDATE fleet_nodes SET role_source = 'default' WHERE id = ?", (node_id,))
    conn.commit()
    return classify_node(node_id)


def reclassify_all() -> int:
    """Re-run classification for every node. Manual pins are preserved."""
    rules = get_classification_rules()  # fetch once, reuse for every node
    n = 0
    for node in get_fleet_nodes():
        try:
            classify_node(node["id"], rules=rules)
            n += 1
        except Exception:
            log.exception("classify_node failed for %s", node.get("id"))
    return n


def node_import_allowed(address: str, hostname: str, fabric_id: int | None,
                        disc_hint: str = "") -> bool:
    """False when the most-specific matching rule for this (address, hostname)
    says do_import=0 — i.e. an explicit exclude. Used at discovery time."""
    fabric_ids = {fabric_id} if fabric_id else set()
    rule = _best_rule(hostname or "", [(fabric_id, address)], disc_hint, fabric_ids)
    return not (rule is not None and not rule["do_import"])


def toggle_fabric(fabric_id: int, enabled: bool) -> bool:
    conn = get_conn()
    conn.execute(
        "UPDATE network_fabrics SET enabled = ?, updated_at = ? WHERE id = ?",
        (1 if enabled else 0, _now(), fabric_id),
    )
    conn.commit()
    return True


def get_fabric_node_count(fabric_id: int) -> int:
    row = get_conn().execute(
        "SELECT COUNT(DISTINCT node_id) AS c FROM node_network_addresses WHERE fabric_id = ?",
        (fabric_id,),
    ).fetchone()
    return row["c"] if row else 0


def delete_node_addresses_for_fabric(fabric_id: int) -> int:
    conn = get_conn()
    cur = conn.execute(
        "DELETE FROM node_network_addresses WHERE fabric_id = ?", (fabric_id,)
    )
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------------------
# Node network address helpers
# ---------------------------------------------------------------------------

def upsert_node_address(node_id: int, fabric_id: int, address: str,
                        lane_status: str = "up") -> int:
    conn = get_conn()
    now = _now()
    existing = conn.execute(
        "SELECT id FROM node_network_addresses "
        "WHERE node_id = ? AND fabric_id = ? AND address = ?",
        (node_id, fabric_id, address),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE node_network_addresses SET lane_status = ?, last_seen = ? WHERE id = ?",
            (lane_status, now, existing["id"]),
        )
        conn.commit()
        return existing["id"]
    cur = conn.execute(
        "INSERT INTO node_network_addresses (node_id, fabric_id, address, lane_status, last_seen) "
        "VALUES (?, ?, ?, ?, ?)",
        (node_id, fabric_id, address, lane_status, now),
    )
    conn.commit()
    return cur.lastrowid


def get_node_addresses(node_id: int) -> list[dict]:
    rows = get_conn().execute(
        "SELECT na.*, nf.name AS fabric_name, nf.fabric_type "
        "FROM node_network_addresses na "
        "JOIN network_fabrics nf ON na.fabric_id = nf.id "
        "WHERE na.node_id = ? ORDER BY nf.priority",
        (node_id,),
    ).fetchall()
    return dict_rows(rows)


def update_node_address_lane(node_id: int, fabric_id: int, lane_status: str) -> None:
    conn = get_conn()
    conn.execute(
        "UPDATE node_network_addresses SET lane_status = ?, last_seen = ? "
        "WHERE node_id = ? AND fabric_id = ?",
        (lane_status, _now(), node_id, fabric_id),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Credential helpers (encrypted values handled by credential_store)
# ---------------------------------------------------------------------------

def store_credential(node_id: int | None, label: str, cred_type: str,
                     username: str, encrypted_value: str) -> int:
    conn = get_conn()
    now = _now()
    cur = conn.execute(
        "INSERT INTO node_credentials "
        "(node_id, label, cred_type, username, encrypted_value, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (node_id, label, cred_type, username, encrypted_value, now, now),
    )
    conn.commit()
    return cur.lastrowid


def get_credentials(node_id: int | None = None) -> list[dict]:
    conn = get_conn()
    if node_id is not None:
        rows = conn.execute(
            "SELECT id, node_id, label, cred_type, username, created_at, updated_at "
            "FROM node_credentials WHERE node_id = ? ORDER BY label",
            (node_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, node_id, label, cred_type, username, created_at, updated_at "
            "FROM node_credentials ORDER BY label"
        ).fetchall()
    return dict_rows(rows)


def get_credential_raw(cred_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM node_credentials WHERE id = ?", (cred_id,)
    ).fetchone()
    return dict_row(row)


def delete_credential(cred_id: int) -> bool:
    conn = get_conn()
    conn.execute("DELETE FROM node_credentials WHERE id = ?", (cred_id,))
    conn.commit()
    return True


# ---------------------------------------------------------------------------
# Tunnel helpers
# ---------------------------------------------------------------------------

def create_tunnel(node_id: int, fabric_id: int | None, tunnel_type: str,
                  local_port: int, remote_host: str, remote_port: int,
                  pid: int | None = None) -> int:
    conn = get_conn()
    now = _now()
    cur = conn.execute(
        "INSERT INTO tunnels "
        "(node_id, fabric_id, tunnel_type, local_port, remote_host, remote_port, pid, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
        (node_id, fabric_id, tunnel_type, local_port, remote_host, remote_port, pid, now),
    )
    conn.commit()
    return cur.lastrowid


def get_tunnels(node_id: int | None = None) -> list[dict]:
    conn = get_conn()
    if node_id is not None:
        rows = conn.execute(
            "SELECT t.*, fn.hostname AS node_hostname, nf.name AS fabric_name "
            "FROM tunnels t "
            "LEFT JOIN fleet_nodes fn ON t.node_id = fn.id "
            "LEFT JOIN network_fabrics nf ON t.fabric_id = nf.id "
            "WHERE t.node_id = ? ORDER BY t.created_at DESC",
            (node_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT t.*, fn.hostname AS node_hostname, nf.name AS fabric_name "
            "FROM tunnels t "
            "LEFT JOIN fleet_nodes fn ON t.node_id = fn.id "
            "LEFT JOIN network_fabrics nf ON t.fabric_id = nf.id "
            "ORDER BY t.created_at DESC"
        ).fetchall()
    return dict_rows(rows)


def get_tunnel(tunnel_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT t.*, fn.hostname AS node_hostname, nf.name AS fabric_name "
        "FROM tunnels t "
        "LEFT JOIN fleet_nodes fn ON t.node_id = fn.id "
        "LEFT JOIN network_fabrics nf ON t.fabric_id = nf.id "
        "WHERE t.id = ?",
        (tunnel_id,),
    ).fetchone()
    return dict_row(row)


def update_tunnel_status(tunnel_id: int, status: str, pid: int | None = None) -> bool:
    conn = get_conn()
    if pid is not None:
        conn.execute(
            "UPDATE tunnels SET status = ?, pid = ? WHERE id = ?",
            (status, pid, tunnel_id),
        )
    else:
        conn.execute(
            "UPDATE tunnels SET status = ? WHERE id = ?",
            (status, tunnel_id),
        )
    conn.commit()
    return True


def delete_tunnel(tunnel_id: int) -> bool:
    conn = get_conn()
    conn.execute("DELETE FROM tunnels WHERE id = ?", (tunnel_id,))
    conn.commit()
    return True


def delete_stale_tunnels() -> int:
    conn = get_conn()
    cur = conn.execute(
        "DELETE FROM tunnels WHERE status = 'stopped'"
    )
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------------------
# Arsenal operation helpers
# ---------------------------------------------------------------------------

def create_arsenal_op(node_id: int, operation: str, tool_name: str = "") -> int:
    conn = get_conn()
    now = _now()
    cur = conn.execute(
        "INSERT INTO arsenal_operations (node_id, operation, tool_name, status, created_at) "
        "VALUES (?, ?, ?, 'pending', ?)",
        (node_id, operation, tool_name, now),
    )
    conn.commit()
    return cur.lastrowid


def get_arsenal_ops(node_id: int | None = None, limit: int = 50) -> list[dict]:
    conn = get_conn()
    if node_id is not None:
        rows = conn.execute(
            "SELECT ao.*, fn.hostname AS node_hostname "
            "FROM arsenal_operations ao "
            "LEFT JOIN fleet_nodes fn ON ao.node_id = fn.id "
            "WHERE ao.node_id = ? ORDER BY ao.id DESC LIMIT ?",
            (node_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT ao.*, fn.hostname AS node_hostname "
            "FROM arsenal_operations ao "
            "LEFT JOIN fleet_nodes fn ON ao.node_id = fn.id "
            "ORDER BY ao.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return dict_rows(rows)


def get_arsenal_op(op_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT ao.*, fn.hostname AS node_hostname "
        "FROM arsenal_operations ao "
        "LEFT JOIN fleet_nodes fn ON ao.node_id = fn.id "
        "WHERE ao.id = ?",
        (op_id,),
    ).fetchone()
    return dict_row(row)


def update_arsenal_op(op_id: int, **kwargs) -> bool:
    conn = get_conn()
    if not kwargs:
        return False
    sets = ", ".join(f"{k} = ?" for k in kwargs)
    vals = list(kwargs.values()) + [op_id]
    conn.execute(f"UPDATE arsenal_operations SET {sets} WHERE id = ?", vals)
    conn.commit()
    return True


# ---------------------------------------------------------------------------
# Enrollment job helpers (Phase 5)
# ---------------------------------------------------------------------------

def create_enrollment_job(node_id: int, fabric_ids: str = "[]",
                          requested_by: str = "system") -> int:
    conn = get_conn()
    now = _now()
    cur = conn.execute(
        "INSERT INTO enrollment_jobs "
        "(node_id, fabric_ids, status, requested_by, created_at, updated_at) "
        "VALUES (?, ?, 'pending', ?, ?, ?)",
        (node_id, fabric_ids, requested_by, now, now),
    )
    conn.commit()
    return cur.lastrowid


def update_enrollment_job(job_id: int, **kwargs) -> bool:
    conn = get_conn()
    if not kwargs:
        return False
    kwargs["updated_at"] = _now()
    sets = ", ".join(f"{k} = ?" for k in kwargs)
    vals = list(kwargs.values()) + [job_id]
    conn.execute(f"UPDATE enrollment_jobs SET {sets} WHERE id = ?", vals)
    conn.commit()
    return True


def get_enrollment_job(job_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT ej.*, fn.hostname AS node_hostname "
        "FROM enrollment_jobs ej "
        "LEFT JOIN fleet_nodes fn ON ej.node_id = fn.id "
        "WHERE ej.id = ?",
        (job_id,),
    ).fetchone()
    return dict_row(row)


def get_enrollment_jobs(limit: int = 50) -> list[dict]:
    rows = get_conn().execute(
        "SELECT ej.*, fn.hostname AS node_hostname "
        "FROM enrollment_jobs ej "
        "LEFT JOIN fleet_nodes fn ON ej.node_id = fn.id "
        "ORDER BY ej.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return dict_rows(rows)


# ---------------------------------------------------------------------------
# Dispatch job helpers (Phase 5)
# ---------------------------------------------------------------------------

def create_dispatch_job(node_id: int, tool: str = "", args: str = "{}",
                        scope: str = "", requested_by: str = "system",
                        cmd: str = "", dispatch_id: str = "") -> int:
    conn = get_conn()
    now = _now()
    cur = conn.execute(
        "INSERT INTO dispatch_jobs "
        "(node_id, tool, cmd, args, scope, dispatch_id, status, requested_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (node_id, tool, cmd, args, scope, dispatch_id, requested_by, now),
    )
    conn.commit()
    return cur.lastrowid


def update_dispatch_job(job_id: int, **kwargs) -> bool:
    conn = get_conn()
    if not kwargs:
        return False
    sets = ", ".join(f"{k} = ?" for k in kwargs)
    vals = list(kwargs.values()) + [job_id]
    conn.execute(f"UPDATE dispatch_jobs SET {sets} WHERE id = ?", vals)
    conn.commit()
    return True


def get_dispatch_job(job_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT dj.*, fn.hostname AS node_hostname "
        "FROM dispatch_jobs dj "
        "LEFT JOIN fleet_nodes fn ON dj.node_id = fn.id "
        "WHERE dj.id = ?",
        (job_id,),
    ).fetchone()
    return dict_row(row)


def get_dispatch_jobs(limit: int = 50) -> list[dict]:
    rows = get_conn().execute(
        "SELECT dj.*, fn.hostname AS node_hostname "
        "FROM dispatch_jobs dj "
        "LEFT JOIN fleet_nodes fn ON dj.node_id = fn.id "
        "ORDER BY dj.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return dict_rows(rows)


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

def fleet_stats() -> dict:
    conn = get_conn()
    total = conn.execute("SELECT COUNT(*) AS c FROM fleet_nodes").fetchone()["c"]
    online = conn.execute(
        "SELECT COUNT(*) AS c FROM fleet_nodes WHERE status = 'online'"
    ).fetchone()["c"]
    scanning = conn.execute(
        "SELECT COUNT(*) AS c FROM tool_instances WHERE scanning = 1"
    ).fetchone()["c"]
    enrolled = conn.execute(
        "SELECT COUNT(*) AS c FROM fleet_nodes WHERE enrolled = 1"
    ).fetchone()["c"]
    fabrics = conn.execute(
        "SELECT COUNT(*) AS c FROM network_fabrics WHERE enabled = 1"
    ).fetchone()["c"]
    tools = conn.execute("SELECT COUNT(*) AS c FROM tool_instances").fetchone()["c"]
    tunnels = conn.execute(
        "SELECT COUNT(*) AS c FROM tunnels WHERE status = 'active'"
    ).fetchone()["c"]
    return {
        "total": total,
        "online": online,
        "offline": total - online,
        "scanning": scanning,
        "enrolled": enrolled,
        "fabrics": fabrics,
        "tools": tools,
        "tunnels": tunnels,
    }


def audit_stats() -> dict:
    conn = get_conn()
    sessions_total = conn.execute("SELECT COUNT(*) AS c FROM remote_sessions").fetchone()["c"]
    sessions_active = conn.execute(
        "SELECT COUNT(*) AS c FROM remote_sessions WHERE timestamp_end IS NULL OR timestamp_end = ''"
    ).fetchone()["c"]
    sessions_failed = conn.execute(
        "SELECT COUNT(*) AS c FROM remote_sessions WHERE auth_result != 'success'"
    ).fetchone()["c"]
    ports_open = conn.execute(
        "SELECT COUNT(*) AS c FROM service_ports WHERE is_open = 1"
    ).fetchone()["c"]
    ports_whitelisted = conn.execute(
        "SELECT COUNT(*) AS c FROM service_ports WHERE whitelisted = 1"
    ).fetchone()["c"]
    ports_unexpected = conn.execute(
        "SELECT COUNT(*) AS c FROM service_ports WHERE is_open = 1 AND whitelisted = 0 "
        "AND arsenal_tool_match = ''"
    ).fetchone()["c"]
    audit_entries = conn.execute("SELECT COUNT(*) AS c FROM audit_log").fetchone()["c"]
    node_events = conn.execute("SELECT COUNT(*) AS c FROM node_history").fetchone()["c"]
    return {
        "sessions_total": sessions_total,
        "sessions_active": sessions_active,
        "sessions_failed": sessions_failed,
        "ports_open": ports_open,
        "ports_whitelisted": ports_whitelisted,
        "ports_unexpected": ports_unexpected,
        "audit_entries": audit_entries,
        "node_events": node_events,
    }


# ---------------------------------------------------------------------------
# Custom service helpers (Phase 7 — third-party service monitoring)
# ---------------------------------------------------------------------------

def create_custom_service(service_id: str, name: str, port: int, **kwargs) -> int:
    conn = get_conn()
    now = _now()
    cols = ["service_id", "name", "port", "created_at", "updated_at"] + list(kwargs.keys())
    vals = [service_id, name, port, now, now] + list(kwargs.values())
    placeholders = ", ".join("?" for _ in cols)
    col_names = ", ".join(cols)
    cur = conn.execute(
        f"INSERT INTO custom_services ({col_names}) VALUES ({placeholders})", vals
    )
    conn.commit()
    return cur.lastrowid


def update_custom_service(svc_id: int, **kwargs) -> bool:
    conn = get_conn()
    if not kwargs:
        return False
    kwargs["updated_at"] = _now()
    sets = ", ".join(f"{k} = ?" for k in kwargs)
    vals = list(kwargs.values()) + [svc_id]
    conn.execute(f"UPDATE custom_services SET {sets} WHERE id = ?", vals)
    conn.commit()
    return True


def delete_custom_service(svc_id: int) -> bool:
    conn = get_conn()
    conn.execute("DELETE FROM custom_services WHERE id = ?", (svc_id,))
    conn.commit()
    return True


def get_custom_service(svc_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM custom_services WHERE id = ?", (svc_id,)
    ).fetchone()
    return dict_row(row)


def get_custom_service_by_sid(service_id: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM custom_services WHERE service_id = ?", (service_id,)
    ).fetchone()
    return dict_row(row)


def get_custom_services(enabled_only: bool = False) -> list[dict]:
    conn = get_conn()
    if enabled_only:
        rows = conn.execute(
            "SELECT * FROM custom_services WHERE enabled = 1 ORDER BY name"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM custom_services ORDER BY name"
        ).fetchall()
    return dict_rows(rows)


def update_custom_service_status(service_id: str, status: str) -> bool:
    conn = get_conn()
    conn.execute(
        "UPDATE custom_services SET last_status = ?, last_status_ts = ?, updated_at = ? "
        "WHERE service_id = ?",
        (status, _now(), _now(), service_id),
    )
    conn.commit()
    return True


def get_custom_services_as_registry() -> list[dict]:
    svcs = get_custom_services(enabled_only=True)
    result = []
    for s in svcs:
        result.append({
            "id": s["service_id"],
            "name": s["name"],
            "port": s["port"],
            "proto": s.get("proto", "https"),
            "desc": s.get("description", ""),
            "status_api": s["integration"] in ("api_poll", "webhook"),
            "icon": s.get("icon", "tool"),
            "_custom": True,
            "_integration": s["integration"],
            "_api_endpoint": s.get("api_endpoint", ""),
            "_api_method": s.get("api_method", "GET"),
            "_api_auth_type": s.get("api_auth_type", "none"),
            "_api_auth_header": s.get("api_auth_header", ""),
            "_api_auth_value_enc": s.get("api_auth_value_enc", ""),
            "_api_response_type": s.get("api_response_type", "json"),
            "_api_status_path": s.get("api_status_path", ""),
            "_api_status_ok_value": s.get("api_status_ok_value", ""),
            "_api_verify_tls": bool(s.get("api_verify_tls", 0)),
        })
    return result


# ---------------------------------------------------------------------------
# Internal filter builder
# ---------------------------------------------------------------------------

def _build_where(filters: dict | None,
                 field_map: dict[str, str]) -> tuple[list[str], list]:
    where: list[str] = []
    params: list = []
    if not filters:
        return where, params
    for key, clause in field_map.items():
        val = filters.get(key)
        if val is None or val == "":
            continue
        if key == "search":
            pat = f"%{val}%"
            n_placeholders = clause.count("?")
            where.append(clause)
            params.extend([pat] * n_placeholders)
        elif key in ("is_open", "whitelisted", "firewall_allowed"):
            where.append(clause)
            params.append(int(val))
        else:
            where.append(clause)
            params.append(val)
    return where, params


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
