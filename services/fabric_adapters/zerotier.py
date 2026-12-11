"""Nexus fabric adapter — ZeroTier."""
from __future__ import annotations

from .base import FabricAdapter, register_adapter

try:
    import requests as _req
except ImportError:
    _req = None

_LOCAL_API = "http://localhost:9993"
_CENTRAL_API = "https://api.zerotier.com/api/v1"
_TIMEOUT = 10


@register_adapter
class ZeroTierAdapter(FabricAdapter):
    TYPE_ID = "zerotier"
    DISPLAY_NAME = "ZeroTier"
    CATEGORY = "overlay"
    FIELDS = [
        {"name": "network_id",    "type": "text",     "label": "Network ID",
         "required": True,  "hint": "16-char ZeroTier network ID"},
        {"name": "api_token",     "type": "password", "label": "API Token",
         "required": False, "hint": "ZeroTier Central API token (optional)", "secret": True},
        {"name": "local_token",   "type": "password", "label": "Local Auth Token",
         "required": False, "hint": "From /var/lib/zerotier-one/authtoken.secret", "secret": True},
        {"name": "role_filter",   "type": "text",     "label": "Limit to role(s)",
         "required": False, "hint": "Only include members with these 'role' tag values, e.g. "
         "fleet or fleet,c2 (names or numbers). Blank = every member.",
         "default": "", "secret": False},
    ]

    def get_dispatch_modes(self) -> list[str]:
        return ["ssh"]

    def get_probe_interval(self) -> int:
        return 180

    def test_connection(self, config: dict) -> dict:
        checks = []
        if _req is None:
            checks.append({"label": "requests library", "passed": False,
                            "detail": "Python requests not installed"})
            return {"ok": False, "checks": checks}

        local_token = config.get("local_token", "").strip()
        if local_token:
            ok, detail = self._local_status(local_token)
            checks.append({"label": "Local ZeroTier service", "passed": ok, "detail": detail})

        api_token = config.get("api_token", "").strip()
        nid = config.get("network_id", "")
        if api_token and nid:
            ok, detail = self._central_network(api_token, nid)
            checks.append({"label": "Central API", "passed": ok, "detail": detail})

        if not checks:
            checks.append({"label": "Configuration", "passed": True,
                            "detail": "No tokens provided; passive mode"})
        return {"ok": all(c["passed"] for c in checks), "checks": checks}

    def discover_nodes(self, config: dict) -> list[dict]:
        api_token = config.get("api_token", "").strip()
        nid = config.get("network_id", "")
        if not api_token or not nid:
            return self._discover_local(config)
        return self._discover_central(api_token, nid, config)

    def check_health(self, config: dict) -> dict:
        api_token = config.get("api_token", "").strip()
        nid = config.get("network_id", "")
        if api_token and nid:
            members = self._fetch_central_members(api_token, nid)
            if members is None:
                return {"status": "down", "detail": {"api_reachable": False}}
            online = sum(1 for m in members if m.get("online", False))
            total = len(members)
            status = "healthy" if online > 0 else ("degraded" if total > 0 else "down")
            return {"status": status, "detail": {
                "api_reachable": True, "total_members": total, "online": online,
            }}

        local_token = config.get("local_token", "").strip()
        if local_token:
            ok, detail = self._local_status(local_token)
            return {"status": "healthy" if ok else "down", "detail": {"local_service": ok, "info": detail}}

        return {"status": "unknown", "detail": {"error": "No tokens configured"}}

    def check_node_reachability(self, config: dict, address: str) -> bool:
        nodes = self.discover_nodes(config)
        return any(n["address"] == address for n in nodes
                   if n.get("metadata", {}).get("online", False))

    # -- internals --

    @staticmethod
    def _local_status(local_token: str) -> tuple[bool, str]:
        try:
            r = _req.get(f"{_LOCAL_API}/status",
                          headers={"X-ZT1-Auth": local_token}, timeout=_TIMEOUT)
            if r.status_code == 200:
                data = r.json()
                return True, f"Node {data.get('address', '?')} online={data.get('online', '?')}"
            return False, f"HTTP {r.status_code}"
        except Exception as e:
            return False, str(e)

    @staticmethod
    def _central_network(api_token: str, nid: str) -> tuple[bool, str]:
        try:
            r = _req.get(f"{_CENTRAL_API}/network/{nid}",
                          headers={"Authorization": f"token {api_token}"}, timeout=_TIMEOUT)
            if r.status_code == 200:
                data = r.json()
                return True, f"Network '{data.get('config', {}).get('name', nid)}'"
            return False, f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as e:
            return False, str(e)

    @staticmethod
    def _fetch_central_members(api_token: str, nid: str):
        try:
            r = _req.get(f"{_CENTRAL_API}/network/{nid}/member",
                          headers={"Authorization": f"token {api_token}"}, timeout=_TIMEOUT)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        return None

    def _discover_central(self, api_token: str, nid: str, config: dict | None = None) -> list[dict]:
        members = self._fetch_central_members(api_token, nid)
        if not members:
            return []
        config = config or {}

        # Optional role filtering. ZeroTier Central assigns each member tags —
        # a list of [tagId, value] pairs — and the network defines named enums
        # for each tag (e.g. a "role" tag with fleet=1, admin=2). If the fabric
        # names a role to keep, resolve the tag's id + enum map from the network
        # and drop any member that doesn't carry a matching value. If the tag
        # can't be resolved (bad name, API error, no matching enum), we fail
        # OPEN — include everyone — rather than silently hiding the whole fleet.
        role_filter = (config.get("role_filter") or "").strip()
        role_tag_name = (config.get("role_tag_name") or "role").strip() or "role"
        # Always resolve the role tag so every member carries its ZeroTier role
        # NAME in metadata['role'] — discovery persists that as the node's
        # discovery hint, which disc_hint classification rules then map to a
        # Nexus role. (Resolution is independent of the legacy role_filter box.)
        tag_id, enums = self._resolve_role_tag(api_token, nid, role_tag_name)
        val_to_name = {v: k for k, v in (enums or {}).items()}
        target_vals: set[int] = set()
        if role_filter:
            for part in role_filter.replace(",", " ").split():
                if part in enums:
                    target_vals.add(enums[part])
                elif part.lstrip("-").isdigit():
                    target_vals.add(int(part))
        filtering = bool(role_filter) and tag_id is not None and bool(target_vals)

        nodes = []
        for m in members:
            cfg = m.get("config", {})
            # Member tags are [[tagId, value], ...]; find this member's value
            # for the role tag, if any.
            role_val = None
            for t in cfg.get("tags", []) or []:
                if isinstance(t, (list, tuple)) and len(t) >= 2 and t[0] == tag_id:
                    role_val = t[1]
                    break
            if filtering and role_val not in target_vals:
                continue
            addrs = cfg.get("ipAssignments", [])
            ip = addrs[0] if addrs else ""
            if not ip:
                continue
            nodes.append({
                "address": ip,
                "hostname": m.get("name", "") or m.get("description", "") or ip,
                "tags": [],
                "metadata": {
                    "node_id": m.get("nodeId", ""),
                    "online": m.get("online", False),
                    "authorized": cfg.get("authorized", False),
                    "addresses": addrs,
                    "role": val_to_name.get(role_val, role_val) if role_val is not None else "",
                },
            })
        return nodes

    @staticmethod
    def _resolve_role_tag(api_token: str, nid: str, tag_name: str):
        """Look up a ZeroTier Central network tag by name. Returns
        (tag_id, enums) where enums maps value-name -> int, or (None, {}) if the
        network can't be read or has no tag by that name."""
        try:
            r = _req.get(f"{_CENTRAL_API}/network/{nid}",
                          headers={"Authorization": f"token {api_token}"}, timeout=_TIMEOUT)
            if r.status_code == 200:
                net = r.json()
                # Names + enums live in the top-level tagsByName map; the raw
                # config.tags list carries only ids (name/enums are null there).
                t = (net.get("tagsByName") or {}).get(tag_name)
                if t:
                    return t.get("id"), (t.get("enums") or {})
                for t in (net.get("config", {}).get("tags") or []):
                    if t.get("name") == tag_name:
                        return t.get("id"), (t.get("enums") or {})
        except Exception:
            pass
        return None, {}

    def _discover_local(self, config: dict) -> list[dict]:
        local_token = config.get("local_token", "").strip()
        nid = config.get("network_id", "")
        if not local_token or not nid or _req is None:
            return []
        try:
            r = _req.get(f"{_LOCAL_API}/network/{nid}",
                          headers={"X-ZT1-Auth": local_token}, timeout=_TIMEOUT)
            if r.status_code == 200:
                data = r.json()
                addrs = data.get("assignedAddresses", [])
                ip = addrs[0].split("/")[0] if addrs else ""
                if ip:
                    return [{"address": ip, "hostname": ip, "tags": [],
                             "metadata": {"local": True, "addresses": addrs}}]
        except Exception:
            pass
        return []
