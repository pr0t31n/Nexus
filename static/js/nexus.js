/* Nexus v2.1 — Client-side JavaScript
 * Fleet management, fabric wizard, palette engine, socket.io, session timeout.
 */
(function () {
  'use strict';

  var _socket = null;
  var _fleetData = { nodes: [], stats: {}, last_scan: null, fabrics: [] };
  var _expandedNode = null;
  var _statusFilter = '';
  var _roleTab = '';          // '' until roles load; then the default role; '__all__' = every role
  var _roleTabInit = false;
  var _viewerNodeId = null;   // the node you are viewing from (/api/whoami); badged "You"
  var _fabricFilter = '';
  var _sessionTimer = null;
  var _countdownTimer = null;
  var _lastActivity = Date.now();

  // Wizard state
  var _wizardStep = 0;
  var _wizardTypes = [];
  var _wizardSelectedType = '';
  var _wizardConfig = {};

  var PALETTES = [
    { id: 'resume',   label: 'Resume'   },
    { id: 'midnight', label: 'Midnight'  },
    { id: 'amber',    label: 'Amber'     },
    { id: 'frost',    label: 'Frost'     },
    { id: 'crimson',  label: 'Crimson'   },
  ];

  var SESSION_WARN_MS  = 25 * 60 * 1000;
  var SESSION_EXPIRE_S = 300;

  // ── Helpers ────────────────────────────────────────────────────────

  function _esc(s) {
    if (!s) return '';
    var d = document.createElement('div');
    d.textContent = s;
    return d.innerHTML;
  }

  function _$(id) { return document.getElementById(id); }

  function _json(url, opts) {
    opts = opts || {};
    var o = { headers: {} };
    if (opts.method) o.method = opts.method;
    if (opts.body !== undefined) {
      o.headers['Content-Type'] = 'application/json';
      o.body = JSON.stringify(opts.body);
    }
    return fetch(url, o).then(function (r) {
      if (r.status === 401) { window.location.href = '/login'; throw new Error('Session expired'); }
      return r.text().then(function (text) {
        var data = {};
        if (text) {
          try { data = JSON.parse(text); }
          catch (e) { throw new Error('HTTP ' + r.status + ' — non-JSON response from ' + url); }
        }
        if (!r.ok) throw new Error((data && data.error) ? data.error : ('HTTP ' + r.status + ' — ' + url));
        return data;
      });
    });
  }

  // ── Toast + global failure surfacing ──────────────────────────────────────
  // Previously many fetch chains had no .catch(), so a failed request (or a
  // throw inside a .then) silently did nothing — the class of bug behind the
  // dead "Add Network" button. Surface every uncaught rejection as a toast so
  // failures are visible instead of silent, app-wide and regardless of caller.
  function _toast(msg, kind) {
    var host = _$('nx-toast-host');
    if (!host) {
      host = document.createElement('div');
      host.id = 'nx-toast-host';
      document.body.appendChild(host);
    }
    var el = document.createElement('div');
    el.className = 'nx-toast' + (kind ? ' nx-toast--' + kind : '');
    el.textContent = String(msg);
    host.appendChild(el);
    setTimeout(function () { el.classList.add('nx-toast--out'); }, 4000);
    setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 4400);
  }
  window.addEventListener('unhandledrejection', function (e) {
    var reason = e && e.reason;
    console.error('Unhandled promise rejection:', reason);
    var msg = (reason && reason.message) ? reason.message : String(reason);
    if (msg && msg !== 'Session expired') _toast(msg, 'error');
  });
  window.addEventListener('error', function (e) {
    if (e && e.message && e.filename) console.error('Uncaught error:', e.message, e.filename + ':' + e.lineno);
  });

  function _relTime(iso) {
    if (!iso) return 'never';
    var d = new Date(iso);
    var s = Math.floor((Date.now() - d.getTime()) / 1000);
    if (s < 5)  return 'just now';
    if (s < 60) return s + 's ago';
    if (s < 3600) return Math.floor(s / 60) + 'm ago';
    if (s < 86400) return Math.floor(s / 3600) + 'h ago';
    return Math.floor(s / 86400) + 'd ago';
  }

  function _statusDot(status) {
    var cls = 'dot';
    if (status === 'online')   cls += ' dot-online';
    else if (status === 'scanning') cls += ' dot-scanning';
    else cls += ' dot-offline';
    return '<span class="' + cls + '"></span>';
  }

  function _laneDot(status) {
    if (status === 'up') return '<span class="lane-dot lane-up"></span>';
    if (status === 'down') return '<span class="lane-dot lane-down"></span>';
    return '<span class="lane-dot lane-unknown"></span>';
  }

  function _osBadge(os) {
    if (!os) return '';
    var label = os;
    if (os === 'darwin') label = 'macOS';
    else if (os === 'linux') label = 'Linux';
    else if (os.indexOf('win') === 0) label = 'Windows';
    return '<span class="badge badge-os">' + _esc(label) + '</span>';
  }

  // ── Palette Engine ─────────────────────────────────────────────────

  function _initPalette() {
    var sel = _$('paletteSelect');
    if (!sel) return;
    sel.innerHTML = '';
    for (var i = 0; i < PALETTES.length; i++) {
      var o = document.createElement('option');
      o.value = PALETTES[i].id;
      o.textContent = PALETTES[i].label;
      sel.appendChild(o);
    }
    try {
      var saved = localStorage.getItem('nexus-palette');
      if (saved) sel.value = saved;
    } catch (e) {}
    sel.addEventListener('change', function () {
      document.documentElement.setAttribute('data-palette', sel.value);
      try { localStorage.setItem('nexus-palette', sel.value); } catch (e) {}
    });

    var toggle = _$('themeToggle');
    if (!toggle) return;
    try {
      var m = localStorage.getItem('nexus-mode');
      if (m === 'dark') { toggle.checked = true; }
    } catch (e) {}
    _syncModeLabel();

    toggle.addEventListener('change', function () {
      var mode = toggle.checked ? 'dark' : 'light';
      document.documentElement.setAttribute('data-mode', mode);
      try { localStorage.setItem('nexus-mode', mode); } catch (e) {}
      _syncModeLabel();
    });
  }

  function _syncModeLabel() {
    var label = _$('modeLabel');
    var toggle = _$('themeToggle');
    if (label && toggle) label.textContent = toggle.checked ? 'Dark' : 'Light';
  }

  // ── Socket.IO ──────────────────────────────────────────────────────

  function _initSocket() {
    if (typeof io === 'undefined') return;
    _socket = io({ transports: ['websocket', 'polling'] });
    _socket.on('connect', function () {});
    _socket.on('fleet_update', function (data) {
      _fleetData = data;
      _renderFleet();
    });
    _socket.on('fabric_health', function (data) {
      if (!data) return;
      var fabrics = _fleetData.fabrics || [];
      for (var i = 0; i < fabrics.length; i++) {
        if (fabrics[i].id === data.fabric_id) {
          fabrics[i].status = data.status;
          fabrics[i].health_detail = data.detail;
          break;
        }
      }
      _renderNetworksSidebar();
    });
  }

  // ── Fleet Rendering ────────────────────────────────────────────────

  function _renderFleet() {
    _updateStats();
    _updateLastScan();
    _updateBadge();
    _renderRoleTabs();
    _renderGrid();
    _renderNetworksSidebar();
  }

  // ── Role tabs & classification ─────────────────────────────────────

  function _roleList() { return _fleetData.roles || []; }

  function _roleMeta(name) {
    var rs = _roleList();
    for (var i = 0; i < rs.length; i++) if (rs[i].name === name) return rs[i];
    return { name: name, label: name, color: '#6b7280' };
  }

  function _defaultRoleName() {
    var rs = _roleList();
    for (var i = 0; i < rs.length; i++) if (rs[i].is_default) return rs[i].name;
    return 'fleet';
  }

  function _renderRoleTabs() {
    var wrap = _$('roleTabs');
    if (!wrap) return;
    var roles = _roleList();
    if (!roles.length) { wrap.innerHTML = ''; return; }
    if (!_roleTabInit) { _roleTab = _defaultRoleName(); _roleTabInit = true; }

    var nodes = _fleetData.nodes || [];
    var counts = {};
    for (var i = 0; i < nodes.length; i++) {
      var r = nodes[i].role || '';
      counts[r] = (counts[r] || 0) + 1;
    }

    var html = '';
    for (var t = 0; t < roles.length; t++) {
      var ro = roles[t];
      if (!ro.show_tab) continue;
      var active = _roleTab === ro.name ? ' role-tab-active' : '';
      html +=
        '<button class="role-tab' + active + '" data-role="' + _esc(ro.name) + '" ' +
          'style="--role-color:' + _esc(ro.color) + '">' +
          '<span class="role-tab-dot"></span>' + _esc(ro.label) +
          '<span class="role-tab-count">' + (counts[ro.name] || 0) + '</span>' +
        '</button>';
    }
    var allActive = _roleTab === '__all__' ? ' role-tab-active' : '';
    html +=
      '<button class="role-tab' + allActive + '" data-role="__all__">All' +
        '<span class="role-tab-count">' + nodes.length + '</span>' +
      '</button>';
    wrap.innerHTML = html;

    var btns = wrap.querySelectorAll('.role-tab');
    for (var b = 0; b < btns.length; b++) btns[b].addEventListener('click', _onRoleTabClick);
  }

  function _onRoleTabClick() {
    _roleTab = this.getAttribute('data-role');
    _renderRoleTabs();
    _renderGrid();
  }

  function _roleBadges(node) {
    var out = '';
    if (node.role) {
      var m = _roleMeta(node.role);
      out += '<span class="badge badge-role" style="--role-color:' + _esc(m.color) + '" ' +
             'title="role: ' + _esc(node.role) + ' (' + _esc(node.role_source || '') + ')">' +
             _esc(m.label || node.role) + '</span>';
    }
    if (node.is_nexus_host) {
      out += '<span class="badge badge-marker badge-host" title="This node runs Nexus">Nexus host</span>';
    }
    if (_viewerNodeId && node.id === _viewerNodeId) {
      out += '<span class="badge badge-marker badge-you" title="You are viewing from this system">You</span>';
    }
    return out;
  }

  function _onRoleSelect(e) {
    e.stopPropagation();
    var id = parseInt(this.getAttribute('data-node-id'), 10);
    var role = this.value;
    _json('/api/fleet/nodes/' + id + '/role', { method: 'POST', body: { role: role } })
      .then(function (r) { _toast('Role pinned: ' + (r.role || role), 'ok'); })
      .catch(function (err) { _toast(err.message || 'Failed to set role', 'err'); });
  }

  function _onRoleAuto(e) {
    e.stopPropagation();
    var id = parseInt(this.getAttribute('data-node-id'), 10);
    _json('/api/fleet/nodes/' + id + '/role', { method: 'POST', body: { auto: true } })
      .then(function (r) { _toast('Role auto-derived: ' + (r.role || ''), 'ok'); })
      .catch(function (err) { _toast(err.message || 'Failed', 'err'); });
  }

  function _updateStats() {
    var s = _fleetData.stats || {};
    _setText('statTotal',    s.total    || 0);
    _setText('statOnline',   s.online   || 0);
    _setText('statOffline',  s.offline  || 0);
    _setText('statScanning', s.scanning || 0);
    _setText('statEnrolled', s.enrolled || 0);
  }

  function _setText(id, val) {
    var el = _$(id);
    if (!el) return;
    var num = el.querySelector('.stat-num');
    if (num) num.textContent = val;
  }

  function _updateLastScan() {
    var el = _$('lastScan');
    if (el) el.textContent = 'Last scan: ' + _relTime(_fleetData.last_scan);
  }

  function _updateBadge() {
    var badge = _$('badgeFleet');
    if (badge) badge.textContent = (_fleetData.stats || {}).online || 0;
  }

  function _renderGrid() {
    var grid = _$('fleetGrid');
    if (!grid) return;

    var nodes = _filterNodes(_fleetData.nodes || []);
    if (!nodes.length) {
      grid.innerHTML =
        '<div class="empty-state">' +
          '<div class="empty-state-icon">&#9685;</div>' +
          '<div class="empty-state-msg">No nodes match your filters.</div>' +
        '</div>';
      return;
    }

    var html = '';
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i];
      var expanded = _expandedNode === n.id;
      html += _renderNodeCard(n, expanded);
    }
    grid.innerHTML = html;

    var cards = grid.querySelectorAll('.node-card-header');
    for (var j = 0; j < cards.length; j++) {
      cards[j].addEventListener('click', _onCardClick);
    }

    var installBtns = grid.querySelectorAll('.btn-install');
    for (var k = 0; k < installBtns.length; k++) {
      installBtns[k].addEventListener('click', _onInstallClick);
    }

    var roleSelects = grid.querySelectorAll('.role-select');
    for (var rsI = 0; rsI < roleSelects.length; rsI++) {
      roleSelects[rsI].addEventListener('change', _onRoleSelect);
      roleSelects[rsI].addEventListener('click', function (e) { e.stopPropagation(); });
    }
    var roleAutos = grid.querySelectorAll('.role-auto');
    for (var raI = 0; raI < roleAutos.length; raI++) {
      roleAutos[raI].addEventListener('click', _onRoleAuto);
    }
  }

  // The address a service is reachable on. node.addresses arrives ordered by
  // fabric priority (lowest priority number = most preferred), so walk it and
  // take the first lane that's up; fall back to the top-priority address, then
  // to ip_primary. This is what makes a service link resolve to the right IP
  // per the priority assigned to each network.
  function _bestAddr(node) {
    var addrs = node.addresses || [];
    for (var i = 0; i < addrs.length; i++) {
      var s = (addrs[i].lane_status || '').toLowerCase();
      if (s === 'up' || s === 'online' || s === 'reachable') return addrs[i].address;
    }
    if (addrs.length) return addrs[0].address;
    return node.ip_primary || '';
  }

  // Build the clickable URL for a service on its best-reachable address.
  function _toolUrl(node, tool) {
    var ip = _bestAddr(node);
    if (!ip || !tool.port) return '';
    return (tool.proto || 'https') + '://' + ip + ':' + tool.port;
  }

  function _renderNodeCard(node, expanded) {
    var tools = node.tools || [];
    var addrs = node.addresses || [];

    var toolChips = '';
    for (var t = 0; t < tools.length; t++) {
      var tool = tools[t];
      var ver = tool.version ? ' v' + _esc(tool.version) : '';
      var scanCls = tool.scanning ? ' chip-scanning' : '';
      var tUrl = tool.status === 'online' ? _toolUrl(node, tool) : '';
      var chipInner = _statusDot(tool.status) + _esc(tool.tool_name || tool.tool_id) + ver;
      if (tUrl) {
        toolChips +=
          '<a class="chip chip-tool chip-link' + scanCls + '" href="' + _esc(tUrl) + '"' +
            ' target="_blank" rel="noopener" title="Open ' + _esc(tUrl) + '"' +
            ' onclick="event.stopPropagation()">' + chipInner + '</a>';
      } else {
        toolChips += '<span class="chip chip-tool' + scanCls + '">' + chipInner + '</span>';
      }
    }

    // Fabric lane indicators
    var laneHtml = '';
    if (addrs.length) {
      for (var a = 0; a < addrs.length; a++) {
        var addr = addrs[a];
        var fabName = addr.fabric_name || ('Fabric ' + (addr.fabric_id || '?'));
        laneHtml +=
          '<span class="lane-tag">' +
            _laneDot(addr.lane_status) +
            '<span class="lane-name">' + _esc(fabName) + '</span>' +
            '<span class="lane-ip">' + _esc(addr.address) + '</span>' +
          '</span>';
      }
    }

    // Role badge + markers (Nexus host / You)
    var roleBadge = _roleBadges(node);

    var detail = '';
    if (expanded) {
      detail = _renderNodeDetail(node);
    }

    // Prefer a real hostname for the title. Discovery sets hostname == the IP
    // when it couldn't learn a real name, which rendered a redundant "IP  IP".
    // Show "hostname  IP" only when a real hostname exists; otherwise the IP
    // once. (A real hostname is also what lets the same host on two fabrics
    // collapse into a single node/card.)
    var ipPrimary = node.ip_primary || '';
    var rawName = node.display_name || node.hostname || ipPrimary;
    var hasRealName = rawName && rawName !== ipPrimary;
    var titleName = hasRealName ? rawName : ipPrimary;

    return (
      '<div class="node-card' + (expanded ? ' node-expanded' : '') + '" data-node-id="' + node.id + '">' +
        '<div class="node-card-header" data-node-id="' + node.id + '">' +
          '<div class="node-card-left">' +
            _statusDot(node.status) +
            '<strong class="node-hostname">' + _esc(titleName) + '</strong>' +
            (hasRealName ? '<span class="node-ip">' + _esc(ipPrimary) + '</span>' : '') +
            _osBadge(node.os_family) +
            roleBadge +
          '</div>' +
          '<div class="node-card-right">' +
            '<span class="node-tool-count">' + tools.length + ' tool' + (tools.length !== 1 ? 's' : '') + '</span>' +
            '<span class="node-expand-icon">' + (expanded ? '&#9650;' : '&#9660;') + '</span>' +
          '</div>' +
        '</div>' +
        (laneHtml ? '<div class="node-card-lanes">' + laneHtml + '</div>' : '') +
        '<div class="node-card-tools">' + toolChips + '</div>' +
        detail +
      '</div>'
    );
  }

  function _renderNodeDetail(node) {
    var tools = node.tools || [];
    var addrs = node.addresses || [];

    var toolRows = '';
    for (var t = 0; t < tools.length; t++) {
      var tool = tools[t];
      var tUrl = _toolUrl(node, tool);
      var urlCell = tUrl
        ? '<a href="' + _esc(tUrl) + '" target="_blank" rel="noopener">' + _esc(tUrl) + '</a>'
        : _esc((tool.proto || 'https') + '://?:' + (tool.port || ''));
      toolRows +=
        '<tr>' +
          '<td>' + _statusDot(tool.status) + ' ' + _esc(tool.tool_name || tool.tool_id) + '</td>' +
          '<td>' + (tool.version ? _esc(tool.version) : '-') + '</td>' +
          '<td>' + urlCell + '</td>' +
          '<td>' + _esc(tool.status) + (tool.scanning ? ' (scanning)' : '') + '</td>' +
          '<td>' +
            (tool.status === 'online' && tUrl
              ? '<a href="' + _esc(tUrl) + '" target="_blank" rel="noopener" class="btn btn-xs btn-accent">Open</a>'
              : '') +
          '</td>' +
        '</tr>';
    }

    var addrRows = '';
    for (var a = 0; a < addrs.length; a++) {
      var addr = addrs[a];
      var fabName = addr.fabric_name || ('Fabric ' + (addr.fabric_id || '?'));
      addrRows +=
        '<tr>' +
          '<td>' + _esc(addr.address) + '</td>' +
          '<td>' + _esc(fabName) + '</td>' +
          '<td>' + _esc(addr.fabric_type || '-') + '</td>' +
          '<td>' + _laneDot(addr.lane_status) + ' ' + _esc(addr.lane_status || 'unknown') + '</td>' +
          '<td>' + _relTime(addr.last_seen) + '</td>' +
        '</tr>';
    }

    var installedIds = {};
    for (var i = 0; i < tools.length; i++) installedIds[tools[i].tool_name || tools[i].tool_id] = true;

    var REGISTRY = [
      'gauntlet','vantage','quiver','spectre','crucible','nessus','hitman'
    ];
    var missingBtns = '';
    for (var m = 0; m < REGISTRY.length; m++) {
      if (!installedIds[REGISTRY[m]]) {
        missingBtns +=
          '<button class="btn btn-xs btn-muted btn-install" data-tool="' + REGISTRY[m] + '">' +
            'Install ' + REGISTRY[m] +
          '</button>';
      }
    }

    // Classification control
    var roleOpts = '';
    var rs = _roleList();
    for (var ri = 0; ri < rs.length; ri++) {
      var selAttr = rs[ri].name === node.role ? ' selected' : '';
      roleOpts += '<option value="' + _esc(rs[ri].name) + '"' + selAttr + '>' + _esc(rs[ri].label) + '</option>';
    }
    var srcMap = {
      manual: 'manual (pinned)', rule: 'matched a rule',
      nexus_host: 'Nexus-host default', fabric: 'fabric default', 'default': 'global default'
    };
    var srcLabel = srcMap[node.role_source] || (node.role_source || 'default');
    var classifHtml =
      '<h4>Classification</h4>' +
      '<div class="classif-row">' +
        '<select class="role-select" data-node-id="' + node.id + '">' + roleOpts + '</select>' +
        '<button class="btn btn-xs btn-muted role-auto" data-node-id="' + node.id + '">Auto</button>' +
        '<span class="classif-source">source: ' + _esc(srcLabel) + '</span>' +
        (node.is_nexus_host ? '<span class="classif-source">· Nexus host</span>' : '') +
      '</div>';

    return (
      '<div class="node-detail">' +
        classifHtml +
        '<h4>Tools</h4>' +
        '<table class="tbl">' +
          '<thead><tr><th>Tool</th><th>Version</th><th>Address</th><th>Status</th><th></th></tr></thead>' +
          '<tbody>' + toolRows + '</tbody>' +
        '</table>' +
        (addrRows
          ? '<h4>Network Addresses</h4>' +
            '<table class="tbl">' +
              '<thead><tr><th>Address</th><th>Fabric</th><th>Type</th><th>Lane</th><th>Last Seen</th></tr></thead>' +
              '<tbody>' + addrRows + '</tbody>' +
            '</table>'
          : '') +
        (missingBtns
          ? '<h4>Install Missing</h4><div class="install-btns">' + missingBtns + '</div>'
          : '') +
      '</div>'
    );
  }

  function _onCardClick(e) {
    var nodeId = parseInt(this.getAttribute('data-node-id'), 10);
    if (_expandedNode === nodeId) _expandedNode = null;
    else _expandedNode = nodeId;
    _renderGrid();
  }

  function _onInstallClick(e) {
    e.stopPropagation();
    var tool = this.getAttribute('data-tool');
    if (!tool) return;
    this.disabled = true;
    this.textContent = 'Installing...';
    _json('/api/install-tool', { method: 'POST', body: { tool: tool } });
  }

  function _filterNodes(nodes) {
    var q = '';
    var input = _$('searchInput');
    if (input) q = input.value.toLowerCase().trim();

    var result = [];
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i];
      if (_statusFilter && n.status !== _statusFilter) continue;

      // Role tab
      if (_roleTab && _roleTab !== '__all__' && (n.role || '') !== _roleTab) continue;

      // Fabric filter
      if (_fabricFilter) {
        var onFab = false;
        var addrs = n.addresses || [];
        for (var a = 0; a < addrs.length; a++) {
          if (String(addrs[a].fabric_id) === _fabricFilter ||
              (addrs[a].fabric_name || '').toLowerCase() === _fabricFilter.toLowerCase()) {
            onFab = true;
            break;
          }
        }
        if (!onFab) continue;
      }

      if (q) {
        var match = false;
        if ((n.hostname || '').toLowerCase().indexOf(q) !== -1) match = true;
        if ((n.display_name || '').toLowerCase().indexOf(q) !== -1) match = true;
        if ((n.ip_primary || '').indexOf(q) !== -1) match = true;
        if (!match) {
          var tools = n.tools || [];
          for (var t = 0; t < tools.length; t++) {
            if ((tools[t].tool_name || tools[t].tool_id || '').toLowerCase().indexOf(q) !== -1) { match = true; break; }
          }
        }
        if (!match) {
          var addresses = n.addresses || [];
          for (var b = 0; b < addresses.length; b++) {
            if ((addresses[b].fabric_name || '').toLowerCase().indexOf(q) !== -1) { match = true; break; }
            if ((addresses[b].address || '').indexOf(q) !== -1) { match = true; break; }
          }
        }
        if (!match) continue;
      }
      result.push(n);
    }
    return result;
  }

  function _renderNetworksSidebar() {
    var el = _$('networkList');
    if (!el) return;
    var fabrics = _fleetData.fabrics || [];

    if (!fabrics.length) {
      el.innerHTML = '<span class="sidebar-empty">No fabrics configured</span>';
      return;
    }
    var html = '';
    for (var i = 0; i < fabrics.length; i++) {
      var f = fabrics[i];
      var dotCls = 'net-dot';
      if (f.status === 'healthy') dotCls += ' up';
      else if (f.status === 'degraded') dotCls += ' warn';
      else if (f.status === 'down') dotCls += ' down';
      html +=
        '<div class="net-item" data-fid="' + f.id + '">' +
          '<span class="' + dotCls + '"></span>' +
          '<span class="net-name">' + _esc(f.name) + '</span>' +
          '<span class="net-count">' + (f.node_count || 0) + '</span>' +
        '</div>';
    }
    el.innerHTML = html;
  }

  // ── Filter chips ───────────────────────────────────────────────────

  function _initFilters() {
    var chipBox = _$('filterChips');
    if (!chipBox) return;

    var statuses = ['online', 'offline', 'scanning'];
    var html = '';
    for (var i = 0; i < statuses.length; i++) {
      html += '<button class="chip chip-filter" data-status="' + statuses[i] + '">' + statuses[i] + '</button>';
    }
    chipBox.innerHTML = html;

    var chips = chipBox.querySelectorAll('.chip-filter');
    for (var j = 0; j < chips.length; j++) {
      chips[j].addEventListener('click', function () {
        var st = this.getAttribute('data-status');
        if (_statusFilter === st) {
          _statusFilter = '';
          this.classList.remove('chip-active');
        } else {
          _statusFilter = st;
          var all = chipBox.querySelectorAll('.chip-filter');
          for (var k = 0; k < all.length; k++) all[k].classList.remove('chip-active');
          this.classList.add('chip-active');
        }
        _renderGrid();
      });
    }

    var searchInput = _$('searchInput');
    if (searchInput) {
      searchInput.addEventListener('input', function () { _renderGrid(); });
    }
  }

  // ── Settings ───────────────────────────────────────────────────────

  function _loadSettings() {
    _json('/api/settings').then(function (d) {
      var settings = d.settings || {};
      var inputs = document.querySelectorAll('.form-input[data-key]');
      for (var i = 0; i < inputs.length; i++) {
        var key = inputs[i].getAttribute('data-key');
        if (settings[key] !== undefined) inputs[i].value = settings[key];
      }
    });
  }

  function _saveSettings(sectionId) {
    var section = _$(sectionId);
    if (!section) return;
    var inputs = section.querySelectorAll('.form-input[data-key]');
    var payload = {};
    for (var i = 0; i < inputs.length; i++) {
      payload[inputs[i].getAttribute('data-key')] = inputs[i].value;
    }
    _json('/api/settings', { method: 'POST', body: { settings: payload } })
      .then(function () {
        var btn = section.closest('.card');
        if (btn) {
          var b = btn.querySelector('.btn-accent');
          if (b) { b.textContent = 'Saved!'; setTimeout(function () { b.textContent = 'Save'; }, 1500); }
        }
      });
  }

  // ── Audit ──────────────────────────────────────────────────────────

  function _loadAudit() {
    var tbody = _$('auditBody');
    if (!tbody) return;
    _json('/api/audit').then(function (d) {
      var entries = d.entries || [];
      if (!entries.length) {
        tbody.innerHTML = '<tr><td colspan="4" style="text-align:center;opacity:0.5">No audit entries</td></tr>';
        return;
      }
      var html = '';
      for (var i = 0; i < entries.length; i++) {
        var e = entries[i];
        html +=
          '<tr>' +
            '<td style="white-space:nowrap;font-size:0.78rem">' + _esc(e.timestamp || e.ts || '') + '</td>' +
            '<td>' + _esc(e.username || '') + '</td>' +
            '<td>' + _esc(e.action || '') + '</td>' +
            '<td style="font-size:0.78rem">' + _esc(e.detail || '') + '</td>' +
          '</tr>';
      }
      tbody.innerHTML = html;
    });
  }

  // ── Fabrics ────────────────────────────────────────────────────────

  function _loadFabrics() {
    var el = _$('fabricList');
    if (!el) return;
    _json('/api/fabrics').then(function (d) {
      var fabrics = d.fabrics || [];
      if (!fabrics.length) {
        el.innerHTML = '<div class="empty-state-inline">No fabrics configured. Add a network to begin fleet discovery.</div>';
        return;
      }
      var html = '';
      for (var i = 0; i < fabrics.length; i++) {
        var f = fabrics[i];
        var subnets = '';
        try { subnets = JSON.parse(f.subnets || '[]').join(', '); } catch (e) { subnets = f.subnets || ''; }
        var statusCls = f.status === 'healthy' ? 'badge-up' : (f.status === 'down' ? 'badge-down' : 'badge-os');
        html +=
          '<div class="fabric-row" data-fabric-id="' + f.id + '">' +
            '<div class="fabric-info">' +
              '<strong>' + _esc(f.name) + '</strong>' +
              '<span class="badge badge-os">' + _esc(f.fabric_type || '') + '</span>' +
              '<span class="badge ' + statusCls + '">' + _esc(f.status || 'unknown') + '</span>' +
              (f.enabled ? '' : '<span class="badge badge-down">disabled</span>') +
              '<span class="fabric-subnets">' + _esc(subnets) + '</span>' +
            '</div>' +
            '<div class="fabric-actions">' +
              '<button class="btn btn-xs btn-muted btn-fabric-toggle" data-fid="' + f.id + '" data-enabled="' + (f.enabled ? '1' : '0') + '">' +
                (f.enabled ? 'Disable' : 'Enable') +
              '</button>' +
              '<button class="btn btn-xs btn-muted btn-fabric-health" data-fid="' + f.id + '">Health</button>' +
              '<button class="btn btn-xs btn-danger btn-fabric-del" data-fid="' + f.id + '">Delete</button>' +
            '</div>' +
          '</div>';
      }
      el.innerHTML = html;

      el.querySelectorAll('.btn-fabric-del').forEach(function (btn) {
        btn.addEventListener('click', function () {
          var fid = this.getAttribute('data-fid');
          if (!confirm('Delete this fabric? Node addresses on it will be removed.')) return;
          _json('/api/fabrics/' + fid, { method: 'DELETE' }).then(function () { _loadFabrics(); });
        });
      });

      el.querySelectorAll('.btn-fabric-toggle').forEach(function (btn) {
        btn.addEventListener('click', function () {
          var fid = this.getAttribute('data-fid');
          _json('/api/fabrics/' + fid + '/toggle', { method: 'POST' }).then(function () { _loadFabrics(); });
        });
      });

      el.querySelectorAll('.btn-fabric-health').forEach(function (btn) {
        btn.addEventListener('click', function () {
          var fid = this.getAttribute('data-fid');
          this.textContent = '...';
          var self = this;
          _json('/api/fabrics/' + fid + '/health', { method: 'POST' }).then(function (d) {
            self.textContent = d.status || 'done';
            setTimeout(function () { self.textContent = 'Health'; }, 2000);
            _loadFabrics();
          });
        });
      });
    });
  }

  // ── Fabric Wizard ──────────────────────────────────────────────────

  function _openFabricWizard() {
    _wizardStep = 1;
    _wizardSelectedType = '';
    _wizardConfig = {};
    // Show the modal first, so a later render error can't leave the button
    // looking dead (previously .add('show') ran AFTER _renderWizardStep1(), so
    // any throw there — or a rejected fetch with no .catch — silently aborted
    // and the modal never appeared).
    var modal = _$('fabricWizard');
    if (modal) modal.classList.add('show');
    _json('/api/fabric-types').then(function (d) {
      _wizardTypes = d.types || [];
      _renderWizardStep1();
    }).catch(function (err) {
      console.error('Add Network: failed to load fabric types', err);
      var body = _$('wizardBody');
      if (body) body.innerHTML =
        '<p class="text-muted">Failed to load network types: ' + _esc(String(err)) + '</p>';
    });
  }

  function _closeFabricWizard() {
    _$('fabricWizard').classList.remove('show');
    _wizardStep = 0;
  }

  function _renderWizardStep1() {
    _wizardStep = 1;
    var title = _$('wizardTitle');
    if (title) title.textContent = 'Add Network — Choose Type';
    var next = _$('wizardNext');
    // Restore the Next handler. _renderWizardStep3 reassigns next.onclick to a
    // close/back handler, which shadows the inline onclick="NX.wizardNext()".
    // Without this reset, a second run of the wizard (after one network was
    // added) would fire the stale "Done -> close" handler on Next, so the modal
    // just closed instead of advancing to step 2.
    if (next) { next.textContent = 'Next'; next.disabled = true; next.onclick = function () { _wizardNext(); }; }

    var body = _$('wizardBody');
    if (!body) return;

    var categories = {};
    for (var i = 0; i < _wizardTypes.length; i++) {
      var t = _wizardTypes[i];
      var cat = t.category || 'other';
      if (!categories[cat]) categories[cat] = [];
      categories[cat].push(t);
    }

    var catLabels = {
      'vpn': 'VPN / Tunnel',
      'overlay': 'Overlay / Mesh',
      'cloud': 'Cloud VPC',
      'direct': 'Direct / Local'
    };
    var catOrder = ['vpn', 'overlay', 'cloud', 'direct'];

    var html = '<div class="wizard-type-list">';
    for (var c = 0; c < catOrder.length; c++) {
      var key = catOrder[c];
      var types = categories[key];
      if (!types || !types.length) continue;
      html += '<div class="wizard-cat-label">' + _esc(catLabels[key] || key) + '</div>';
      for (var j = 0; j < types.length; j++) {
        var tp = types[j];
        html +=
          '<label class="wizard-type-option" data-type="' + _esc(tp.type_id) + '">' +
            '<input type="radio" name="fabric_type" value="' + _esc(tp.type_id) + '">' +
            '<span class="wizard-type-name">' + _esc(tp.display_name) + '</span>' +
          '</label>';
      }
    }
    html += '</div>';
    body.innerHTML = html;

    body.querySelectorAll('input[name="fabric_type"]').forEach(function (radio) {
      radio.addEventListener('change', function () {
        _wizardSelectedType = this.value;
        if (next) next.disabled = false;
        body.querySelectorAll('.wizard-type-option').forEach(function (opt) {
          opt.classList.toggle('selected', opt.getAttribute('data-type') === _wizardSelectedType);
        });
      });
    });
  }

  function _renderWizardStep2() {
    _wizardStep = 2;
    var title = _$('wizardTitle');
    var typeInfo = null;
    for (var i = 0; i < _wizardTypes.length; i++) {
      if (_wizardTypes[i].type_id === _wizardSelectedType) { typeInfo = _wizardTypes[i]; break; }
    }
    if (!typeInfo) return;

    if (title) title.textContent = 'Configure: ' + (typeInfo.display_name || _wizardSelectedType);
    var next = _$('wizardNext');
    if (next) next.textContent = 'Test & Save';

    var body = _$('wizardBody');
    if (!body) return;

    var fields = typeInfo.fields || [];
    var html = '<div class="wizard-form">';

    // Name field (always)
    html +=
      '<div class="wizard-field">' +
        '<label>Name <span class="wizard-req">*</span></label>' +
        '<input type="text" class="form-input wizard-input" data-field="name" placeholder="e.g. Primary VLAN0" style="width:100%;text-align:left">' +
      '</div>';

    // Subnets field (always)
    html +=
      '<div class="wizard-field">' +
        '<label>Subnets <span class="wizard-req">*</span></label>' +
        '<textarea class="form-input wizard-input" data-field="subnets" rows="3" ' +
          'placeholder="One CIDR per line\ne.g. 10.233.160.0/22" style="width:100%;text-align:left;resize:vertical"></textarea>' +
      '</div>';

    // Priority
    html +=
      '<div class="wizard-field">' +
        '<label>Priority</label>' +
        '<input type="number" class="form-input wizard-input" data-field="priority" value="100" min="1" max="999" style="width:80px">' +
        '<span class="wizard-hint">Lower = preferred for dispatch</span>' +
      '</div>';

    // Default role for nodes discovered on this fabric (overrides the global
    // default of 'fleet'; still beaten by rules and manual pins).
    var drOpts = '<option value="">(global default)</option>';
    for (var dr = 0; dr < _rolesCache.length; dr++)
      drOpts += '<option value="' + _esc(_rolesCache[dr].name) + '">' + _esc(_rolesCache[dr].label) + '</option>';
    html +=
      '<div class="wizard-field">' +
        '<label>Default role</label>' +
        '<select class="form-input wizard-input" data-field="default_role" style="width:160px">' + drOpts + '</select>' +
        '<span class="wizard-hint">Role for hosts found here, unless a rule says otherwise</span>' +
      '</div>';

    // Type-specific fields. Skip any the wizard already renders itself (Name,
    // Subnets, Priority) so an adapter that also declares one — e.g. Direct LAN
    // and OpenVPN both declare "subnets" — doesn't show it a second time.
    for (var f = 0; f < fields.length; f++) {
      var fd = fields[f];
      if (fd.name === 'name' || fd.name === 'subnets' || fd.name === 'priority') continue;
      var req = fd.required ? '<span class="wizard-req">*</span>' : '';
      var inputType = fd.secret ? 'password' : (fd.type === 'number' ? 'number' : 'text');

      if (fd.type === 'select') {
        var dynAttr = fd.dynamic ? ' data-dynamic="' + _esc(fd.dynamic) + '"' : '';
        html += '<div class="wizard-field"><label>' + _esc(fd.label) + ' ' + req + '</label>' +
          '<select class="form-input wizard-input" data-field="' + _esc(fd.name) + '"' + dynAttr + ' style="width:100%">';
        if (fd.dynamic) {
          html += '<option value="">Loading…</option>';
        } else {
          var opts = fd.options || [];
          for (var o = 0; o < opts.length; o++) {
            var ov = opts[o], oval, olab;
            if (ov && typeof ov === 'object') { oval = ov.value; olab = ov.label || ov.value; }
            else { oval = ov; olab = ov; }
            html += '<option value="' + _esc(oval) + '">' + _esc(olab) + '</option>';
          }
        }
        html += '</select></div>';
      } else if (fd.type === 'textarea') {
        html += '<div class="wizard-field"><label>' + _esc(fd.label) + ' ' + req + '</label>' +
          '<textarea class="form-input wizard-input" data-field="' + _esc(fd.name) + '" rows="3" ' +
          'placeholder="' + _esc(fd.hint || '') + '" style="width:100%;text-align:left;resize:vertical"></textarea></div>';
      } else {
        html += '<div class="wizard-field"><label>' + _esc(fd.label) + ' ' + req + '</label>' +
          '<input type="' + inputType + '" class="form-input wizard-input" data-field="' + _esc(fd.name) + '" ' +
          'placeholder="' + _esc(fd.hint || '') + '"' +
          (fd.default_val ? ' value="' + _esc(fd.default_val) + '"' : '') +
          ' style="width:100%;text-align:left"></div>';
      }
    }
    html += '</div>';
    body.innerHTML = html;
    _populateDynamicSelects(body);
  }

  // Fill any <select data-dynamic="..."> in the wizard from a live endpoint.
  // Currently: "interfaces" -> the Nexus host's local interfaces (name + IP),
  // for the Direct-LAN wizard.
  function _populateDynamicSelects(body) {
    var sels = body.querySelectorAll('select[data-dynamic="interfaces"]');
    if (!sels.length) return;
    _json('/api/local-interfaces').then(function (d) {
      var ifaces = d.interfaces || [];
      var opts = '';
      for (var i = 0; i < ifaces.length; i++) {
        var nm = ifaces[i].name || '';
        var ip = ifaces[i].ip || '';
        var label = ip ? (nm + ' — ' + ip) : (nm + ' (no IP)');
        opts += '<option value="' + _esc(nm) + '">' + _esc(label) + '</option>';
      }
      if (!opts) opts = '<option value="">(no interfaces found)</option>';
      for (var s = 0; s < sels.length; s++) sels[s].innerHTML = opts;
    }).catch(function () {
      for (var s = 0; s < sels.length; s++) {
        sels[s].innerHTML = '<option value="">(failed to load interfaces)</option>';
      }
    });
  }

  function _renderWizardStep3(result) {
    _wizardStep = 3;
    var title = _$('wizardTitle');
    if (title) title.textContent = result.ok ? 'Network Added' : 'Connection Test';
    var next = _$('wizardNext');
    if (next) {
      if (result.ok) {
        next.textContent = 'Done';
        next.onclick = function () { _closeFabricWizard(); _loadFabrics(); };
      } else {
        next.textContent = 'Back';
        next.onclick = function () { _renderWizardStep2(); next.onclick = function () { _wizardNext(); }; };
      }
    }

    var body = _$('wizardBody');
    if (!body) return;
    var checks = result.checks || [];
    var html = '<div class="wizard-results">';
    for (var i = 0; i < checks.length; i++) {
      var c = checks[i];
      var icon = c.passed ? '<span class="wiz-check-pass">&#10003;</span>' : '<span class="wiz-check-fail">&#10007;</span>';
      html += '<div class="wiz-check-row">' + icon + ' ' + _esc(c.label) +
        (c.detail ? '<span class="wiz-check-detail">' + _esc(c.detail) + '</span>' : '') +
        '</div>';
    }
    if (result.ok) {
      html += '<div class="wiz-check-ok">Network added successfully.</div>';
    } else {
      html += '<div class="wiz-check-err">' + _esc(result.error || 'Connection test failed.') + '</div>';
    }
    html += '</div>';
    body.innerHTML = html;
  }

  function _wizardNext() {
    if (_wizardStep === 1) {
      if (!_wizardSelectedType) return;
      _renderWizardStep2();
    } else if (_wizardStep === 2) {
      var body = _$('wizardBody');
      if (!body) return;
      var inputs = body.querySelectorAll('.wizard-input');
      var config = {};
      var subnets = [];
      var name = '';
      var priority = 100;
      var defaultRole = '';

      for (var i = 0; i < inputs.length; i++) {
        var field = inputs[i].getAttribute('data-field');
        var val = (inputs[i].value || '').trim();
        if (field === 'name') { name = val; continue; }
        if (field === 'subnets') {
          subnets = val.split(/[\n,]+/).map(function (s) { return s.trim(); }).filter(Boolean);
          continue;
        }
        if (field === 'priority') { priority = parseInt(val, 10) || 100; continue; }
        if (field === 'default_role') { defaultRole = val; continue; }
        if (val) config[field] = val;
      }

      if (!name) { alert('Name is required.'); return; }
      if (!subnets.length) { alert('At least one subnet is required.'); return; }

      var btn = _$('wizardNext');
      if (btn) { btn.disabled = true; btn.textContent = 'Testing...'; }

      _json('/api/fabrics', {
        method: 'POST',
        body: {
          name: name,
          fabric_type: _wizardSelectedType,
          config: config,
          subnets: subnets,
          priority: priority,
          default_role: defaultRole
        }
      }).then(function (d) {
        if (btn) { btn.disabled = false; }
        _renderWizardStep3(d);
      }).catch(function () {
        if (btn) { btn.disabled = false; btn.textContent = 'Test & Save'; }
      });
    }
  }

  // ── Session Timeout ────────────────────────────────────────────────

  function _initSessionTimeout() {
    _resetSessionTimer();
    var events = ['click', 'keydown', 'mousemove', 'scroll', 'touchstart'];
    for (var i = 0; i < events.length; i++) {
      document.addEventListener(events[i], _onActivity, { passive: true });
    }
  }

  function _onActivity() {
    _lastActivity = Date.now();
    var overlay = _$('sessionTimeoutOverlay');
    if (overlay && overlay.classList.contains('show')) return;
    _resetSessionTimer();
  }

  function _resetSessionTimer() {
    clearTimeout(_sessionTimer);
    clearInterval(_countdownTimer);
    _sessionTimer = setTimeout(_showTimeoutWarning, SESSION_WARN_MS);
  }

  function _showTimeoutWarning() {
    var overlay = _$('sessionTimeoutOverlay');
    if (overlay) overlay.classList.add('show');
    var remaining = SESSION_EXPIRE_S;
    _updateCountdown(remaining);
    _countdownTimer = setInterval(function () {
      remaining--;
      if (remaining <= 0) {
        clearInterval(_countdownTimer);
        window.location.href = '/logout';
        return;
      }
      _updateCountdown(remaining);
    }, 1000);
  }

  function _updateCountdown(seconds) {
    var el = _$('sessionTimeoutCountdown');
    if (!el) return;
    var m = Math.floor(seconds / 60);
    var s = seconds % 60;
    el.textContent = m + ':' + (s < 10 ? '0' : '') + s;
  }

  function _sessionContinue() {
    clearInterval(_countdownTimer);
    var overlay = _$('sessionTimeoutOverlay');
    if (overlay) overlay.classList.remove('show');
    _json('/api/session_ping', { method: 'POST' });
    _resetSessionTimer();
  }

  // ── Scan trigger ───────────────────────────────────────────────────

  function _triggerScan() {
    var btn = _$('scanBtn');
    if (btn) { btn.disabled = true; btn.textContent = 'Scanning...'; }
    _json('/api/fleet/scan', { method: 'POST' }).then(function () {
      setTimeout(function () {
        if (btn) { btn.disabled = false; btn.textContent = 'Scan Now'; }
      }, 3000);
    });
  }

  // ── Roles & Classification (settings page) ─────────────────────────

  var _rolesCache = [];

  function _loadClassification() {
    if (!_$('rolesList')) return;   // only on the settings page
    _json('/api/roles').then(function (d) {
      _rolesCache = d.roles || [];
      _renderRolesList();
      _populateRoleSelect();
    });
    _loadRulesList();
    _populateFabricSelect();
    var imp = _$('importFile');
    if (imp && !imp._bound) {
      imp._bound = true;
      imp.addEventListener('change', function () { if (this.files && this.files[0]) _importProfile(this.files[0]); });
    }
  }

  function _renderRolesList() {
    var el = _$('rolesList'); if (!el) return;
    var html = '';
    for (var i = 0; i < _rolesCache.length; i++) {
      var r = _rolesCache[i];
      var del = (r.builtin || r.is_default) ? '' :
        '<button class="btn btn-xs btn-muted" onclick="NX.deleteRole(\'' + _esc(r.name) + '\')">Remove</button>';
      html +=
        '<div class="role-item">' +
          '<span class="role-swatch" style="background:' + _esc(r.color) + '"></span>' +
          '<span class="role-item-label">' + _esc(r.label) + '</span>' +
          '<code class="role-item-name">' + _esc(r.name) + '</code>' +
          (r.is_default ? '<span class="badge badge-accent">default</span>' : '') +
          (r.builtin ? '<span class="classif-source">builtin</span>' : '') +
          del +
        '</div>';
    }
    el.innerHTML = html || '<div class="empty-state-inline">No roles.</div>';
  }

  function _populateRoleSelect() {
    var sel = _$('ruleRole'); if (!sel) return;
    var html = '<option value="">(exclude — no role)</option>';
    for (var i = 0; i < _rolesCache.length; i++)
      html += '<option value="' + _esc(_rolesCache[i].name) + '">' + _esc(_rolesCache[i].label) + '</option>';
    sel.innerHTML = html;
  }

  function _populateFabricSelect() {
    var sel = _$('ruleFabric');
    var ztSel = _$('ztFabric');
    if (!sel && !ztSel) return;
    _json('/api/fabrics').then(function (d) {
      var fabs = d.fabrics || [];
      if (sel) {
        var html = '<option value="">Global (any fabric)</option>';
        for (var i = 0; i < fabs.length; i++)
          html += '<option value="' + fabs[i].id + '">' + _esc(fabs[i].name) + '</option>';
        sel.innerHTML = html;
      }
      if (ztSel) {
        var zh = '';
        for (var z = 0; z < fabs.length; z++)
          if (fabs[z].fabric_type === 'zerotier')
            zh += '<option value="' + fabs[z].id + '">' + _esc(fabs[z].name) + '</option>';
        ztSel.innerHTML = zh || '<option value="">(no ZeroTier fabric)</option>';
      }
    }).catch(function () {});
  }

  function _fetchZtRoles() {
    var fid = _$('ztFabric').value;
    if (!fid) { _toast('Add a ZeroTier fabric first', 'err'); return; }
    _json('/api/fabrics/zerotier-roles', { method: 'POST', body: { fabric_id: fid } })
      .then(function (d) {
        var roles = d.roles || [];
        var opts = '<option value="">(ignore)</option>';
        for (var i = 0; i < _rolesCache.length; i++)
          opts += '<option value="' + _esc(_rolesCache[i].name) + '">' + _esc(_rolesCache[i].label) + '</option>';
        opts += '<option value="__exclude__">Exclude (don\'t import)</option>';
        var rows = '';
        for (var r = 0; r < roles.length; r++) {
          var guess = '';
          for (var g = 0; g < _rolesCache.length; g++)
            if (_rolesCache[g].name === roles[r]) guess = roles[r];
          rows +=
            '<tr><td><code>' + _esc(roles[r]) + '</code></td><td>&rarr;</td>' +
            '<td><select class="form-input zt-map" data-zt="' + _esc(roles[r]) + '">' +
              opts.replace('value="' + guess + '"', 'value="' + guess + '" selected') +
            '</select></td></tr>';
        }
        _$('ztMapping').innerHTML =
          '<table class="tbl"><thead><tr><th>ZeroTier role</th><th></th><th>Nexus role</th></tr></thead><tbody>' +
          rows + '</tbody></table>' +
          '<div class="rule-add-grid"><button class="btn btn-sm btn-accent" onclick="NX.applyZtMapping(' + fid + ')">Save mapping</button></div>';
      })
      .catch(function (e) { _toast(e.message || 'Fetch failed', 'err'); });
  }

  function _applyZtMapping(fid) {
    var sels = document.querySelectorAll('#ztMapping .zt-map');
    var chain = Promise.resolve();
    var made = 0;
    for (var i = 0; i < sels.length; i++) {
      (function (sel) {
        var zt = sel.getAttribute('data-zt');
        var v = sel.value;
        if (!v) return;                      // ignore
        var body = { fabric_id: fid, match_type: 'disc_hint', match_value: zt };
        if (v === '__exclude__') { body.do_import = false; body.role = ''; }
        else { body.role = v; body.do_import = true; }
        made++;
        chain = chain.then(function () {
          return _json('/api/classification-rules', { method: 'POST', body: body }).catch(function () {});
        });
      })(sels[i]);
    }
    chain.then(function () {
      _toast(made ? ('Mapping saved (' + made + ' rules)') : 'Nothing to map', made ? 'ok' : 'err');
      _loadRulesList();
    });
  }

  function _exportProfile() {
    _json('/api/classification/export').then(function (d) {
      var blob = new Blob([JSON.stringify(d, null, 2)], { type: 'application/json' });
      var a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'nexus-role-profile.json';
      document.body.appendChild(a); a.click();
      document.body.removeChild(a); URL.revokeObjectURL(a.href);
    }).catch(function (e) { _toast(e.message || 'Export failed', 'err'); });
  }

  function _importProfile(file) {
    var reader = new FileReader();
    reader.onload = function () {
      var prof;
      try { prof = JSON.parse(reader.result); }
      catch (e) { _toast('Not valid JSON', 'err'); return; }
      _json('/api/classification/import', {
        method: 'POST',
        body: { profile: prof, replace_rules: _$('importReplace').checked }
      }).then(function (r) {
        _toast('Imported (' + (r.rules_imported || 0) + ' rules)', 'ok');
        _loadClassification();
      }).catch(function (e) { _toast(e.message || 'Import failed', 'err'); });
    };
    reader.readAsText(file);
  }

  function _loadRulesList() {
    var el = _$('rulesList'); if (!el) return;
    _json('/api/classification-rules').then(function (d) {
      var rules = d.rules || [];
      if (!rules.length) {
        el.innerHTML = '<div class="empty-state-inline">No rules — every node falls to the fabric or global default.</div>';
        return;
      }
      var rows = '';
      for (var i = 0; i < rules.length; i++) {
        var r = rules[i];
        var action = r.do_import
          ? ('&rarr; ' + _esc(r.role || '?'))
          : '<span style="color:var(--danger,#ef4444)">exclude</span>';
        rows +=
          '<tr>' +
            '<td>' + _esc(r.fabric_name || 'Global') + '</td>' +
            '<td>' + _esc(r.match_type) + '</td>' +
            '<td><code>' + _esc(r.match_value) + '</code></td>' +
            '<td>' + action + '</td>' +
            '<td>' + (r.enabled ? 'on' : 'off') + '</td>' +
            '<td><button class="btn btn-xs btn-muted" onclick="NX.deleteRule(' + r.id + ')">Delete</button></td>' +
          '</tr>';
      }
      el.innerHTML =
        '<table class="tbl"><thead><tr><th>Scope</th><th>Match</th><th>Value</th>' +
        '<th>Role</th><th>On</th><th></th></tr></thead><tbody>' + rows + '</tbody></table>';
    });
  }

  function _addRole() {
    var name = (_$('newRoleName').value || '').trim();
    var label = (_$('newRoleLabel').value || '').trim();
    var color = _$('newRoleColor').value || '#6b7280';
    if (!name) { _toast('Role name required', 'err'); return; }
    _json('/api/roles', { method: 'POST', body: { name: name, label: label, color: color } })
      .then(function () {
        _toast('Role added', 'ok');
        _$('newRoleName').value = ''; _$('newRoleLabel').value = '';
        _loadClassification();
      })
      .catch(function (e) { _toast(e.message || 'Failed', 'err'); });
  }

  function _deleteRole(name) {
    if (!window.confirm('Remove role "' + name + '"? Nodes and rules using it move to the default role.')) return;
    _json('/api/roles/' + encodeURIComponent(name), { method: 'DELETE' })
      .then(function () { _toast('Role removed', 'ok'); _loadClassification(); })
      .catch(function (e) { _toast(e.message || 'Failed', 'err'); });
  }

  function _ruleFromForm() {
    return {
      fabric_id: _$('ruleFabric').value || null,
      match_type: _$('ruleType').value,
      match_value: (_$('ruleValue').value || '').trim(),
      role: _$('ruleRole').value,
      do_import: _$('ruleImport').checked
    };
  }

  function _addRule() {
    var body = _ruleFromForm();
    if (!body.match_value) { _toast('Match value required', 'err'); return; }
    _json('/api/classification-rules', { method: 'POST', body: body })
      .then(function () {
        _toast('Rule added & applied', 'ok');
        _$('ruleValue').value = '';
        _loadRulesList();
        if (_$('rulePreviewTable')) _$('rulePreviewTable').innerHTML = '';
      })
      .catch(function (e) { _toast(e.message || 'Failed', 'err'); });
  }

  function _deleteRule(id) {
    _json('/api/classification-rules/' + id, { method: 'DELETE' })
      .then(function () { _toast('Rule deleted', 'ok'); _loadRulesList(); })
      .catch(function (e) { _toast(e.message || 'Failed', 'err'); });
  }

  function _reclassifyNow() {
    _json('/api/fleet/reclassify', { method: 'POST' })
      .then(function (r) { _toast('Reclassified ' + (r.reclassified || 0) + ' nodes', 'ok'); })
      .catch(function (e) { _toast(e.message || 'Failed', 'err'); });
  }

  function _previewRules() {
    // If the add-rule form has a value, preview the effect of ADDING that rule;
    // otherwise just show how the current rules classify the fleet.
    var extra = [];
    var mv = (_$('ruleValue').value || '').trim();
    if (mv) { var r = _ruleFromForm(); r.sort_order = 50; extra.push(r); }
    _json('/api/classification-rules/preview', { method: 'POST', body: { extra_rules: extra } })
      .then(function (d) {
        var nodes = d.nodes || [];
        _$('rulePreview').textContent =
          (d.changed || 0) + ' of ' + nodes.length + ' nodes would change' +
          (mv ? ' (including the unsaved rule above)' : '');
        var rows = '';
        for (var i = 0; i < nodes.length; i++) {
          var n = nodes[i];
          rows +=
            '<tr' + (n.changed ? ' style="font-weight:700"' : '') + '>' +
              '<td>' + _esc(n.hostname) + '</td>' +
              '<td>' + _esc(n.current || '-') + '</td>' +
              '<td>' + (n.changed ? '&rarr; ' : '') + _esc(n.predicted) + '</td>' +
              '<td>' + _esc(n.source) + '</td>' +
            '</tr>';
        }
        _$('rulePreviewTable').innerHTML =
          '<table class="tbl"><thead><tr><th>Host</th><th>Now</th><th>Would be</th>' +
          '<th>Via</th></tr></thead><tbody>' + rows + '</tbody></table>';
      })
      .catch(function (e) { _toast(e.message || 'Failed', 'err'); });
  }

  // ── Init ───────────────────────────────────────────────────────────

  function _init() {
    _initPalette();
    _initSocket();
    _initFilters();
    _initSessionTimeout();

    _json('/api/fleet').then(function (d) {
      _fleetData = d;
      _renderFleet();
    });

    // Identify the system you're viewing from, to badge its card "You".
    _json('/api/whoami').then(function (w) {
      if (w && w.node_id) { _viewerNodeId = w.node_id; _renderGrid(); }
    }).catch(function () {});
  }

  document.addEventListener('DOMContentLoaded', _init);

  // ── Public API ─────────────────────────────────────────────────────

  window.NX = {
    toast:              _toast,
    triggerScan:        _triggerScan,
    saveSettings:       _saveSettings,
    loadSettings:       _loadSettings,
    loadAudit:          _loadAudit,
    loadFabrics:        _loadFabrics,
    openFabricWizard:   _openFabricWizard,
    closeFabricWizard:  _closeFabricWizard,
    wizardNext:         _wizardNext,
    sessionContinue:    _sessionContinue,
    loadClassification: _loadClassification,
    addRole:            _addRole,
    deleteRole:         _deleteRole,
    addRule:            _addRule,
    deleteRule:         _deleteRule,
    reclassifyNow:      _reclassifyNow,
    previewRules:       _previewRules,
    fetchZtRoles:       _fetchZtRoles,
    applyZtMapping:     _applyZtMapping,
    exportProfile:      _exportProfile,
    importProfile:      _importProfile,
  };

})();
