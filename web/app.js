/* Thread network dashboard frontend: d3-force topology + live WS updates. */
"use strict";

const ROLE_COLOR = {
  leader: "var(--role-leader)",
  router: "var(--role-router)",
  "border-router": "var(--role-router)",
  reed: "var(--role-router)",
  "end-device": "var(--role-ed)",
  "sleepy-end-device": "var(--role-sed)",
  unknown: "var(--role-unknown)",
};
const ROLE_SHAPE = {
  leader: d3.symbolStar,
  router: d3.symbolCircle,
  "border-router": d3.symbolCircle,
  reed: d3.symbolCircle,
  "end-device": d3.symbolSquare,
  "sleepy-end-device": d3.symbolDiamond,
  unknown: d3.symbolTriangle,
};
const ROLE_SIZE = {
  leader: 420, router: 300, "border-router": 300, reed: 300,
  "end-device": 170, "sleepy-end-device": 170, unknown: 150,
};
const ROLE_LABEL = {
  leader: "Leader", router: "Router", "border-router": "Router", reed: "REED",
  "end-device": "End Device", "sleepy-end-device": "Sleepy ED", unknown: "未知",
};

let state = null;
let selected = null;
let wsFailures = 0;

// ?scheme=dark|light forces a color scheme (default: follow the OS).
{
  const scheme = new URLSearchParams(location.search).get("scheme");
  if (scheme === "dark" || scheme === "light") {
    document.documentElement.style.colorScheme = scheme;
  }
}
// Persistent simulation objects so positions survive updates.
const nodeCache = new Map();

let groupByArea = localStorage.getItem("groupByArea") !== "0";
let showBindings = localStorage.getItem("showBindings") === "1";
let showGroups = localStorage.getItem("showGroups") === "1";

// Distinct hues for Matter group rings; assigned by first-seen order.
const GROUP_PALETTE = [
  "#7b52d1", "#1baf7a", "#2a78d6", "#eda100", "#d03b3b", "#0f9bb0", "#c85fb0",
];
const groupColorById = new Map();
function groupColor(gid) {
  if (!groupColorById.has(gid)) {
    groupColorById.set(gid, GROUP_PALETTE[groupColorById.size % GROUP_PALETTE.length]);
  }
  return groupColorById.get(gid);
}
// Global group name map + member lists, recomputed each render.
let groupNames = new Map();
let groupMembers = new Map();
function computeGroups() {
  groupNames = new Map();
  groupMembers = new Map();
  for (const [ext, n] of Object.entries(state.nodes || {})) {
    for (const g of (n.matter && n.matter.groups) || []) {
      if (g.name && !groupNames.has(g.groupId)) groupNames.set(g.groupId, g.name);
      groupColor(g.groupId);
      if (g.member) {
        if (!groupMembers.has(g.groupId)) groupMembers.set(g.groupId, []);
        groupMembers.get(g.groupId).push(ext);
      }
    }
  }
}
function groupLabel(gid) {
  return groupNames.get(gid) ? `${groupNames.get(gid)}(#${gid})` : `组 ${gid}`;
}

// Manual layout: dragged nodes stay pinned (fx/fy) and are saved per browser,
// as are dragged area centers; restored on the next visit.
function loadJSON(key) {
  try { return JSON.parse(localStorage.getItem(key)) || {}; } catch { return {}; }
}
const savedNodePos = loadJSON("nodePos");
const savedAreaPos = loadJSON("areaPos");
const persistNodePos = () => localStorage.setItem("nodePos", JSON.stringify(savedNodePos));
const persistAreaPos = () => localStorage.setItem("areaPos", JSON.stringify(savedAreaPos));

const svg = d3.select("#graph");
svg.append("defs").append("marker")
  .attr("id", "bind-arrow").attr("viewBox", "0 -4 8 8")
  .attr("refX", 14).attr("refY", 0)
  .attr("markerWidth", 7).attr("markerHeight", 7)
  .attr("orient", "auto")
  .append("path").attr("d", "M0,-4L8,0L0,4");
const gRoot = svg.append("g");
const gHulls = gRoot.append("g");
const gLinks = gRoot.append("g");
const gBindings = gRoot.append("g");
const gGroupRings = gRoot.append("g");
const gNodes = gRoot.append("g");
const tooltip = document.getElementById("tooltip");

svg.call(
  d3.zoom().scaleExtent([0.25, 4]).on("zoom", (ev) => gRoot.attr("transform", ev.transform))
);

// Cluster centers per HA area (recomputed on each render).
let areaCenters = new Map();

function centerFor(d) {
  return areaCenters.get(d.data.area || "__none__") || { x: 0, y: 0 };
}

const sim = d3
  .forceSimulation()
  .force("link", d3.forceLink().id((d) => d.id).distance((l) => (l.kind === "child" ? 46 : 110)).strength((l) => (l.kind === "child" ? 0.7 : groupByArea ? 0.02 : 0.25)))
  .force("charge", d3.forceManyBody().strength(-320))
  .force("collide", d3.forceCollide().radius(24))
  .force("x", d3.forceX((d) => centerFor(d).x).strength(() => (groupByArea ? 0.14 : 0.03)))
  .force("y", d3.forceY((d) => centerFor(d).y).strength(() => (groupByArea ? 0.14 : 0.03)))
  .on("tick", ticked);

function computeAreaCenters(nodes) {
  areaCenters = new Map();
  if (!groupByArea) return;
  // One circle per area sized by member count, packed without overlap;
  // nodes are then confined to their circle so hulls cannot intersect.
  const counts = d3.rollup(nodes, (v) => v.length, (d) => d.data.area || "__none__");
  const circles = [...counts.entries()]
    .sort((a, b) => d3.ascending(a[0], b[0]))
    .map(([area, count]) => ({ area, r: 46 + 30 * Math.sqrt(count) }));
  d3.packSiblings(circles);
  const rect = document.getElementById("graph-wrap").getBoundingClientRect();
  const enclose = d3.packEnclose(circles);
  const s = Math.min(1, (Math.min(rect.width, rect.height) * 0.47) / enclose.r);
  for (const c of circles) {
    const saved = savedAreaPos[c.area];
    areaCenters.set(c.area, {
      x: saved ? saved.x : (c.x - enclose.x) * s,
      y: saved ? saved.y : (c.y - enclose.y) * s,
      r: c.r * s,
    });
  }
}

function confineToArea() {
  const MARGIN = 30;
  for (const d of sim.nodes()) {
    if (d.fx != null) continue; // don't fight an active drag
    const c = areaCenters.get(d.data.area || "__none__");
    if (!c) continue;
    const dx = d.x - c.x, dy = d.y - c.y;
    const dist = Math.hypot(dx, dy);
    const maxR = Math.max(10, c.r - MARGIN);
    if (dist > maxR) {
      const k = maxR / dist;
      d.x = c.x + dx * k;
      d.y = c.y + dy * k;
    }
  }
}

function resize() {
  const r = document.getElementById("graph-wrap").getBoundingClientRect();
  svg.attr("viewBox", [-r.width / 2, -r.height / 2, r.width, r.height]);
}
window.addEventListener("resize", resize);
resize();

/* ---------- websocket ---------- */

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onmessage = (ev) => {
    const data = JSON.parse(ev.data);
    wsFailures = 0;
    document.getElementById("disconnected").classList.add("hidden");
    if (!data.nodes) return; // server keepalive
    state = data;
    render();
  };
  ws.onclose = () => {
    wsFailures += 1;
    if (wsFailures >= 2) {
      document.getElementById("disconnected").classList.remove("hidden");
    }
    setTimeout(connect, 3000);
  };
  ws.onerror = () => ws.close();
}
// First paint from a plain fetch — instant render even before the WS delivers.
fetch("/api/state").then((r) => r.json()).then((s) => {
  if (!state) { state = s; render(); }
});
connect();

/* ---------- rendering ---------- */

function shortName(n) {
  if (n.name) return n.name;
  const tail = (n.extAddress || "").slice(-4);
  return n.thread && n.thread.stale ? `${tail} (残留)` : tail;
}

function bestRssi(n) {
  if (n.child && n.child.averageRssi != null) return n.child.averageRssi;
  const nb = (n.matter && n.matter.neighbors) || [];
  if (nb.length) return Math.max(...nb.map((x) => x.averageRssi).filter((v) => v != null));
  return null;
}

function frameErr(n) {
  return n.child && n.child.frameErrorRate != null ? n.child.frameErrorRate : null;
}

function render() {
  renderSummary();
  renderGraph();
  renderTable();
  if (selected && state.nodes[selected]) renderSidebar(state.nodes[selected]);
}

function renderSummary() {
  const s = state.summary || {};
  const nodes = Object.values(state.nodes || {});
  const routers = nodes.filter((n) => ["router", "border-router", "leader", "reed"].includes(n.role)).length;
  const offline = nodes.filter((n) => n.online === false).length;
  const leader = nodes.find((n) => n.role === "leader");
  const channel = s.channel ??
    nodes.map((n) => n.matter && n.matter.channel).find((c) => c != null);

  const chips = [
    `<span class="chip">网络 <b>${s.networkName ?? "?"}</b></span>`,
    `<span class="chip">信道 <b>${channel ?? "?"}</b></span>`,
    `<span class="chip">Leader <b>${leader ? shortName(leader) : "?"}</b></span>`,
    `<span class="chip">分区 <b>${s.leaderData ? s.leaderData.partitionId : "?"}</b></span>`,
    `<span class="chip">路由器 <b>${routers}</b></span>`,
    `<span class="chip">节点 <b>${nodes.length}</b></span>`,
    `<span class="chip ${offline ? "bad" : ""}">离线 <b>${offline}</b></span>`,
  ];
  document.getElementById("summary").innerHTML = chips.join("");

  const srcNames = { otbr: "OTBR", "otbr-diag": "网络诊断", matter: "Matter", ha: "HA", mdns: "mDNS" };
  document.getElementById("sources").innerHTML = Object.entries(state.sources || {})
    .map(([k, v]) => {
      let label = srcNames[k] || k;
      if (k === "ha" && !v.ok && /authorize/.test(v.detail || "")) {
        label = `<a href="/auth/login">HA 未授权,点击登录</a>`;
      }
      return `<span class="chip ${v.ok ? "src-ok" : "src-bad"}" title="${esc(v.detail || "")}">${label}</span>`;
    })
    .join("");
}

function linkQuality(e) {
  if (e.lqIn != null && e.lqOut != null) return Math.min(e.lqIn, e.lqOut) || 1;
  const r = e.averageRssi;
  if (r == null) return 2;
  return r > -80 ? 3 : r > -92 ? 2 : 1;
}

function isWeak(e) {
  const q = linkQuality(e);
  return q <= 1 || (e.averageRssi != null && e.averageRssi <= -95) || (e.frameErrorRate || 0) > 0.2;
}

function renderGraph() {
  const nodes = Object.entries(state.nodes).map(([id, n]) => {
    let cached = nodeCache.get(id);
    if (!cached) {
      cached = { id };
      const p = savedNodePos[id];
      if (p) Object.assign(cached, { x: p.x, y: p.y, fx: p.x, fy: p.y });
      nodeCache.set(id, cached);
    }
    Object.assign(cached, { data: n });
    return cached;
  });
  for (const id of [...nodeCache.keys()]) {
    if (!state.nodes[id]) nodeCache.delete(id);
  }
  const links = (state.edges || [])
    .filter((e) => state.nodes[e.a] && state.nodes[e.b])
    .map((e) => ({ ...e, source: e.a, target: e.b }));

  const link = gLinks
    .selectAll("line.link")
    .data(links, (d) => `${d.a}|${d.b}`)
    .join("line")
    .attr("class", (d) =>
      `link ${d.kind === "child" ? "child" : `q${linkQuality(d)}`}${isWeak(d) ? " weak" : ""}`)
    .on("mousemove", (ev, d) => showTip(ev, linkTip(d)))
    .on("mouseleave", hideTip);

  const node = gNodes
    .selectAll("g.node")
    .data(nodes, (d) => d.id)
    .join((enter) => {
      const g = enter.append("g").attr("class", "node");
      g.append("path").attr("class", "shape");
      g.append("g").attr("class", "br-badge");
      g.append("text").attr("class", "label");
      g.call(
        d3.drag()
          .on("start", (ev, d) => { if (!ev.active) sim.alphaTarget(0.2).restart(); d.fx = d.x; d.fy = d.y; })
          .on("drag", (ev, d) => { d.fx = ev.x; d.fy = ev.y; })
          .on("end", (ev, d) => {
            if (!ev.active) sim.alphaTarget(0);
            // Keep the node pinned where the user dropped it.
            savedNodePos[d.id] = { x: d.fx, y: d.fy };
            persistNodePos();
            syncPinned();
          })
      );
      g.on("click", (ev, d) => { selected = d.id; renderSidebar(d.data); highlight(); });
      g.on("dblclick", (ev, d) => {
        ev.stopPropagation(); // keep d3.zoom's dblclick from firing
        d.fx = d.fy = null;
        delete savedNodePos[d.id];
        persistNodePos();
        syncPinned();
        sim.alpha(0.3).restart();
      });
      g.on("mousemove", (ev, d) => showTip(ev, nodeTip(d.data)));
      g.on("mouseleave", hideTip);
      return g;
    });

  node
    .attr("class", (d) => {
      const off = d.data.online === false ? " offline" : "";
      const sel = d.id === selected ? " selected" : "";
      const pin = d.fx != null ? " pinned" : "";
      return `node${off}${sel}${pin}`;
    });
  node
    .select("path.shape")
    .attr("d", (d) => d3.symbol(ROLE_SHAPE[d.data.role] || d3.symbolTriangle,
      ROLE_SIZE[d.data.role] || 150)())
    .style("fill", (d) => ROLE_COLOR[d.data.role] || ROLE_COLOR.unknown);
  node
    .select("text.label")
    .attr("dy", (d) => (["leader", "router", "border-router", "reed"].includes(d.data.role) ? 24 : 18))
    .text((d) => shortName(d.data));
  node.select("g.br-badge").each(function (d) {
    const g = d3.select(this);
    g.selectAll("*").remove();
    if (d.data.borderRouter) {
      g.attr("transform", "translate(10,-10)");
      g.append("circle").attr("r", 7);
      g.append("text").attr("dy", 2.5).text("BR");
    }
  });

  computeGroups();
  renderBindings();
  renderGroupRings();
  renderGroupLegend();

  computeAreaCenters(nodes);
  sim.nodes(nodes);
  sim.force("link").links(links);
  sim.alpha(0.25).restart();
}

// Matter binding edges are a display-only overlay: they don't join the force
// simulation, so toggling them never disturbs the mesh layout. A group binding
// (target is a group, not a node) fans out to every member that holds the key.
function bindingLinks() {
  if (!showBindings) return [];
  const extByNodeId = new Map();
  for (const [ext, n] of Object.entries(state.nodes)) {
    if (n.matter && n.matter.nodeId != null) extByNodeId.set(n.matter.nodeId, ext);
  }
  const agg = new Map(); // one edge per (source, target), clusters/group merged
  const add = (src, dst, cluster, group) => {
    if (!dst || dst === src) return;
    const key = `${src}|${dst}`;
    let e = agg.get(key);
    if (!e) {
      e = { a: src, b: dst, clusters: new Set(), group: group ?? null,
            sn: nodeCache.get(src), tn: nodeCache.get(dst) };
      agg.set(key, e);
    }
    if (cluster != null) e.clusters.add(cluster);
    if (group != null) e.group = group;
  };
  for (const [ext, n] of Object.entries(state.nodes)) {
    for (const b of (n.matter && n.matter.bindings) || []) {
      if (b.group != null) {
        for (const dst of groupMembers.get(b.group) || []) add(ext, dst, b.cluster, b.group);
      } else if (b.targetNodeId != null) {
        add(ext, extByNodeId.get(b.targetNodeId), b.cluster, null);
      }
    }
  }
  return [...agg.values()];
}

// One ring per (member node, group). Purely decorative overlay.
function ringData() {
  if (!showGroups) return [];
  const out = [];
  for (const [ext, n] of Object.entries(state.nodes)) {
    let i = 0;
    const gs = ((n.matter && n.matter.groups) || []).filter((g) => g.member);
    for (const g of gs) {
      out.push({ key: `${ext}|${g.groupId}`, ext, gid: g.groupId,
                 ring: i++, node: nodeCache.get(ext) });
    }
  }
  return out;
}

function renderGroupRings() {
  gGroupRings
    .selectAll("circle.group-ring")
    .data(ringData(), (d) => d.key)
    .join("circle")
    .attr("class", "group-ring")
    .attr("r", (d) => 15 + d.ring * 4)
    .style("stroke", (d) => groupColor(d.gid))
    .on("mousemove", (ev, d) => showTip(ev, `<b>${esc(groupLabel(d.gid))}</b><br><span class="tt-sub">Matter 分组成员</span>`))
    .on("mouseleave", hideTip);
}

function renderGroupLegend() {
  const el = document.getElementById("group-legend");
  const ids = [...groupNames.keys(), ...[...groupMembers.keys()].filter((g) => !groupNames.has(g))];
  if (!showGroups || !ids.length) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  el.classList.remove("hidden");
  el.innerHTML = `<div class="lg-title">Matter 分组</div>` +
    [...new Set(ids)].sort((a, b) => a - b).map((gid) => {
      const cnt = (groupMembers.get(gid) || []).length;
      return `<div class="lg-row"><span class="lg-ring" style="border-color:${groupColor(gid)}"></span>${esc(groupLabel(gid))} · ${cnt}</div>`;
    }).join("");
}

function renderBindings() {
  gBindings
    .selectAll("path.binding")
    .data(bindingLinks(), (d) => `${d.a}|${d.b}`)
    .join("path")
    .attr("class", "binding")
    .on("mousemove", (ev, d) => showTip(ev, bindingTip(d)))
    .on("mouseleave", hideTip);
}

function bindingPath(d) {
  const s = d.sn, t = d.tn;
  if (!s || !t || s.x == null || t.x == null) return "";
  // Slight arc so bindings don't sit on top of mesh links between the same pair.
  const dx = t.x - s.x, dy = t.y - s.y;
  const len = Math.hypot(dx, dy) || 1;
  const k = Math.min(26, len * 0.18);
  const mx = (s.x + t.x) / 2 - (dy / len) * k;
  const my = (s.y + t.y) / 2 + (dx / len) * k;
  return `M${s.x},${s.y}Q${mx},${my} ${t.x},${t.y}`;
}

function syncPinned() {
  gNodes.selectAll("g.node").classed("pinned", (d) => d.fx != null);
}

function renderHulls() {
  if (!groupByArea) {
    gHulls.selectAll("*").remove();
    return;
  }
  const byArea = d3.group(
    sim.nodes().filter((d) => d.data.area && d.x != null),
    (d) => d.data.area
  );
  const hulls = [];
  for (const [area, members] of byArea) {
    if (!members.length) continue;
    // Pad each point in 8 directions so the hull surrounds the marks.
    const pts = [];
    const PAD = 26;
    for (const m of members) {
      for (let a = 0; a < 8; a++) {
        pts.push([m.x + PAD * Math.cos((a * Math.PI) / 4), m.y + PAD * Math.sin((a * Math.PI) / 4)]);
      }
    }
    const hull = d3.polygonHull(pts);
    if (hull) hulls.push({ area, hull, top: d3.least(members, (m) => m.y) });
  }

  const sel = gHulls.selectAll("g.hull").data(hulls, (d) => d.area);
  const enter = sel.enter().append("g").attr("class", "hull");
  enter.append("path");
  enter.append("text");
  enter.call(hullDrag);
  sel.exit().remove();
  const all = enter.merge(sel);
  all.select("path").attr("d", (d) => `M${d.hull.join("L")}Z`);
  all
    .select("text")
    .attr("x", (d) => d3.polygonCentroid(d.hull)[0])
    .attr("y", (d) => d3.min(d.hull, (p) => p[1]) - 6)
    .text((d) => d.area);
}

function ticked() {
  if (groupByArea) confineToArea();
  gLinks.selectAll("line.link")
    .attr("x1", (d) => d.source.x).attr("y1", (d) => d.source.y)
    .attr("x2", (d) => d.target.x).attr("y2", (d) => d.target.y);
  gBindings.selectAll("path.binding").attr("d", bindingPath);
  gGroupRings.selectAll("circle.group-ring")
    .attr("cx", (d) => (d.node && d.node.x) || 0)
    .attr("cy", (d) => (d.node && d.node.y) || 0);
  gNodes.selectAll("g.node").attr("transform", (d) => `translate(${d.x},${d.y})`);
  renderHulls();
}

function highlight() {
  gNodes.selectAll("g.node").classed("selected", (d) => d.id === selected);
}

// Dragging a hull moves the whole area: its cluster center plus every member
// node (pinned members keep their offsets and their saved positions follow).
const hullDrag = d3.drag()
  .on("start", () => sim.alphaTarget(0.12).restart())
  .on("drag", (ev, d) => {
    const c = areaCenters.get(d.area);
    if (c) {
      c.x += ev.dx; c.y += ev.dy;
      savedAreaPos[d.area] = { x: c.x, y: c.y };
    }
    for (const m of sim.nodes()) {
      if ((m.data.area || "__none__") !== d.area) continue;
      m.x += ev.dx; m.y += ev.dy;
      if (m.fx != null) {
        m.fx += ev.dx; m.fy += ev.dy;
        savedNodePos[m.id] = { x: m.fx, y: m.fy };
      }
    }
  })
  .on("end", () => {
    sim.alphaTarget(0);
    persistAreaPos();
    persistNodePos();
  });

/* ---------- tooltip ---------- */

function esc(s) {
  return String(s ?? "").replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

function showTip(ev, html) {
  tooltip.innerHTML = html;
  tooltip.classList.remove("hidden");
  const x = Math.min(ev.clientX + 14, window.innerWidth - 280);
  tooltip.style.left = `${x}px`;
  tooltip.style.top = `${ev.clientY + 12}px`;
}
function hideTip() { tooltip.classList.add("hidden"); }

function nodeTip(n) {
  const rssi = bestRssi(n);
  const esp = n.esphome || {}, br = n.br || {}, thread = n.thread || {};
  const brDev = [br.vendor, br.model].filter(Boolean).join(" ");
  const parts = [
    `<b>${esc(shortName(n))}</b> <span class="tt-sub">${ROLE_LABEL[n.role] || n.role}${n.borderRouter ? " · BR" : ""}${Object.keys(esp).length ? " · ESPHome" : ""}</span>`,
    n.rloc16 ? `RLOC16 ${esc(n.rloc16)}` : null,
    rssi != null ? `RSSI ${rssi} dBm` : null,
    n.matter?.batteryPercent != null ? `电池 ${n.matter.batteryPercent}%` : null,
    esp.board ? `开发板 ${esc(esp.board)}` : null,
    brDev ? esc(brDev) : null,
    n.online === false
      ? `<span style="color:var(--status-critical)">离线${thread.stale ? " · OTBR缓存残留" : ""}</span>`
      : null,
  ];
  return parts.filter(Boolean).join("<br>");
}

const CLUSTER_NAMES = {
  3: "Identify", 4: "Groups", 6: "OnOff", 8: "Level",
  257: "DoorLock", 258: "WindowCovering", 513: "Thermostat", 768: "Color",
};
function clusterName(c) {
  return CLUSTER_NAMES[c] || `0x${c.toString(16)}`;
}

function bindingTip(d) {
  const cl = [...d.clusters].sort((a, b) => a - b).map(clusterName).join(", ");
  return [
    `<b>${esc(shortName(state.nodes[d.a]))} → ${esc(shortName(state.nodes[d.b]))}</b>`,
    `<span class="tt-sub">Matter 绑定${d.group != null ? ` · 经${esc(groupLabel(d.group))}` : ""}</span>`,
    cl || (d.group != null ? "全部命令" : null),
  ].filter(Boolean).join("<br>");
}

function linkTip(e) {
  const rows = [
    `<b>${esc(shortName(state.nodes[e.a]))} ↔ ${esc(shortName(state.nodes[e.b]))}</b>`,
    e.kind === "child" ? `<span class="tt-sub">父子链路</span>` : `<span class="tt-sub">路由器链路</span>`,
    e.lqIn != null ? `LQ in/out ${e.lqIn}/${e.lqOut}` : null,
    e.averageRssi != null ? `RSSI 平均 ${e.averageRssi} / 最近 ${e.lastRssi} dBm` : null,
    e.linkMargin != null ? `链路余量 ${e.linkMargin} dB` : null,
    e.frameErrorRate != null ? `误帧率 ${(e.frameErrorRate * 100).toFixed(1)}%` : null,
  ];
  return rows.filter(Boolean).join("<br>");
}

/* ---------- sidebar ---------- */

function kv(rows) {
  const items = rows
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`)
    .join("");
  return items ? `<dl class="kv">${items}</dl>` : `<div class="subtle">无数据</div>`;
}

function fmtDuration(sec) {
  if (sec == null) return null;
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}

function fmtMac(m) {
  if (!m || m.length !== 12) return m;
  return m.match(/.{2}/g).join(":");
}

function fmtIsoTime(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const ageSec = Math.max(0, Math.round((Date.now() - d.getTime()) / 1000));
  const pad = (x) => String(x).padStart(2, "0");
  const stamp = `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  return ageSec >= 120 ? `${stamp} (${fmtDuration(ageSec)}前)` : stamp;
}

function renderSidebar(n) {
  const el = document.getElementById("sidebar");
  el.classList.remove("hidden");
  const diag = n.diag || {}, child = n.child || {}, br = n.br || {}, matter = n.matter || {}, esphome = n.esphome || {}, ha = n.ha || {}, thread = n.thread || {};

  const online = n.online === false
    ? `<span class="pill offline">离线</span>`
    : n.online ? `<span class="pill online">在线</span>` : `<span class="pill">未知</span>`;

  let html = `
    <h2>${esc(shortName(n))} ${online}</h2>
    <div class="subtle">${ROLE_LABEL[n.role] || n.role}${n.borderRouter ? " · Border Router" : ""}${Object.keys(esphome).length ? " · ESPHome" : ""}${diag.stale ? " · 诊断数据过期" : ""}${thread.stale ? " · OTBR 缓存残留" : ""}</div>

    <h3>Thread</h3>
    ${kv([
      ["Ext Address", esc(n.extAddress)],
      ["RLOC16", esc(n.rloc16)],
      ["Router ID", diag.routerId],
      ["模式", fmtMode(child.rxOnWhenIdle != null ? child : (thread.mode || {}))],
      ["版本", diag.version ?? child.version ?? br.threadVersion],
      ["mDNS 名称", esc((n.mdns || {}).name || esphome.server || br.server)],
      ["OMR 地址", esc(thread.omrIpv6Address)],
      ["IPv6", (diag.ipv6Addresses || []).map(esc).join("<br>")],
      ["最后发现", thread.updated ? `${esc(fmtIsoTime(thread.updated))}${thread.stale ? " · 已失联" : ""}` : null],
    ])}`;

  if (Object.keys(br).length) {
    html += `<h3>Border Router</h3>${kv([
      ["名称", esc(br.name)],
      ["设备", [br.vendor, br.model].filter(Boolean).map(esc).join(" · ")],
      ["Thread 版本", esc(br.threadVersion)],
      ["局域网地址", esc(br.host)],
      ["主机", esc(br.server)],
    ])}`;
  }

  if (child.parent) {
    html += `<h3>父子链路</h3>${kv([
      ["父节点", esc(shortName(state.nodes[child.parent] || { extAddress: child.parent }))],
      ["RSSI 平均/最近", child.averageRssi != null ? `${child.averageRssi} / ${child.lastRssi} dBm` : null],
      ["链路余量", child.linkMargin != null ? `${child.linkMargin} dB` : null],
      ["误帧率", child.frameErrorRate != null ? `${(child.frameErrorRate * 100).toFixed(2)}%` : null],
      ["消息错误率", child.messageErrorRate != null ? `${(child.messageErrorRate * 100).toFixed(2)}%` : null],
      ["连接时长", fmtDuration(child.connectionTime)],
      ["超时", child.timeout != null ? `${child.timeout}s` : null],
      ["CSL", child.cslSynchronized != null ? (child.cslSynchronized ? "同步" : "未同步") : null],
    ])}`;
  }

  if (Object.keys(matter).length) {
    html += `<h3>Matter</h3>${kv([
      ["设备", [matter.vendorName, matter.productName].filter(Boolean).map(esc).join(" ")],
      ["Node ID", matter.nodeId],
      ["标签", esc(matter.nodeLabel)],
      ["序列号", esc(matter.serialNumber)],
      ["固件", esc(matter.softwareVersion)],
      ["路由角色", matter.routingRoleName],
      ["电池", matter.batteryPercent != null ? `${matter.batteryPercent}%` : null],
      ["运行时间", fmtDuration(matter.uptime)],
      ["重启次数", matter.rebootCount],
      ["可用", matter.available != null ? (matter.available ? "是" : "否") : null],
    ])}`;
    const grps = matter.groups || [];
    if (grps.length) {
      html += `<div class="subtle" style="margin-top:6px">分组(${grps.length})</div>
        <table class="mini-table"><tr><th>组</th><th>端点</th><th>身份</th></tr>` +
        grps.map((g) =>
          `<tr><td>${esc(g.name ? `${g.name}(#${g.groupId})` : `组 ${g.groupId}`)}</td>
           <td>${g.endpoints != null ? esc((g.endpoints || []).join(", ")) : ""}</td>
           <td>${g.member ? "成员" : "持组密钥"}</td></tr>`).join("") + `</table>`;
    }
    const binds = matter.bindings || [];
    if (binds.length) {
      html += `<div class="subtle" style="margin-top:6px">Matter 绑定(${binds.length})</div>
        <table class="mini-table"><tr><th>目标</th><th>Cluster</th></tr>` +
        binds.map((b) => {
          const target = b.group != null
            ? (state && groupNames.get(b.group) ? `${groupNames.get(b.group)}(#${b.group})` : `组 ${b.group}`)
            : `${matterNodeName(b.targetNodeId)}${b.targetEndpoint != null ? ` · ep${b.targetEndpoint}` : ""}`;
          return `<tr><td>${esc(target)}</td>
            <td>${b.cluster != null ? esc(clusterName(b.cluster)) : "整个端点"}</td></tr>`;
        }).join("") + `</table>`;
    }
    const acl = matter.acl || [];
    if (acl.length) {
      html += `<div class="subtle" style="margin-top:6px">访问控制(ACL,${acl.length})</div>
        <table class="mini-table"><tr><th>主体</th><th>权限</th><th>目标</th></tr>` +
        acl.map((e) => {
          const subj = (e.subjects || []).map((s) => aclSubject(s, e.authMode)).join(", ") ||
            (e.authMode === 3 ? "任意组" : "任意");
          const tgt = (e.targets || []).length
            ? e.targets.map((t) => t.cluster != null ? clusterName(t.cluster) : `ep${t.endpoint}`).join(", ")
            : "全部";
          return `<tr><td>${esc(subj)}</td>
            <td>${esc(e.privilegeName || e.privilege)}${e.authModeName ? ` · ${esc(e.authModeName)}` : ""}</td>
            <td>${esc(tgt)}</td></tr>`;
        }).join("") + `</table>`;
    }
    const nbs = matter.neighbors || [];
    if (nbs.length) {
      html += `<div class="subtle" style="margin-top:6px">设备视角邻居表(${nbs.length})</div>
        <table class="mini-table"><tr><th>邻居</th><th>RSSI</th><th>LQI</th><th>关系</th></tr>` +
        nbs.slice(0, 12).map((b) => {
          const peer = state.nodes[b.extAddress];
          return `<tr><td>${esc(peer ? shortName(peer) : b.extAddress.slice(-4))}</td>
            <td>${b.averageRssi ?? "?"} dBm</td><td>${b.lqi ?? "?"}</td>
            <td>${b.isChild ? "子" : "邻"}</td></tr>`;
        }).join("") + `</table>`;
    }
  }

  if (Object.keys(esphome).length) {
    html += `<h3>ESPHome</h3>${kv([
      ["节点名", esc(esphome.name)],
      ["友好名称", esc(esphome.friendlyName)],
      ["开发板", [esphome.board, esphome.platform].filter(Boolean).map(esc).join(" · ")],
      ["版本", esc(esphome.version)],
      ["项目", [esphome.projectName, esphome.projectVersion].filter(Boolean).map(esc).join(" ")],
      ["MAC", esc(fmtMac(esphome.mac))],
      ["主机", esc(esphome.server)],
    ])}`;
  }

  if (Object.keys(ha).length) {
    html += `<h3>Home Assistant</h3>${kv([
      ["名称", esc(ha.name)],
      ["区域", esc(ha.area)],
      ["厂商/型号", [ha.manufacturer, ha.model].filter(Boolean).map(esc).join(" / ")],
      ["固件", esc(ha.swVersion)],
      ["可用", ha.available != null ? (ha.available ? "是" : "否") : null],
    ])}`;
    const ents = ha.entities || [];
    if (ents.length) {
      html += `<div class="subtle" style="margin-top:6px">实体(${ents.length})</div>
        <table class="mini-table">` +
        ents.slice(0, 15).map((e) =>
          `<tr><td title="${esc(e.entityId)}">${esc(e.name || e.entityId)}</td>
           <td>${esc(e.state)}${e.unit ? " " + esc(e.unit) : ""}</td></tr>`).join("") +
        `</table>`;
    }
  }

  document.getElementById("sidebar-content").innerHTML = html;
}

function aclSubject(subject, authMode) {
  // Group auth-mode → subject is a group id; CASE → a node id. 112233 is the
  // well-known controller/admin node id used by the Matter server fabric.
  if (authMode === 3) return groupLabel(subject);
  if (subject === 112233) return "管理器";
  return matterNodeName(subject);
}

function matterNodeName(nodeId) {
  for (const n of Object.values(state.nodes)) {
    if (n.matter && n.matter.nodeId === nodeId) return shortName(n);
  }
  const o = ((state.summary || {}).otherMatter || []).find((x) => x.nodeId === nodeId);
  if (o) return o.nodeLabel || [o.vendorName, o.productName].filter(Boolean).join(" ") || `节点 ${nodeId}`;
  return `节点 ${nodeId}`;
}

function fmtMode(m) {
  if (!m || m.rxOnWhenIdle == null) return null;
  const bits = [];
  bits.push(m.rxOnWhenIdle ? "rx-on" : "sleepy");
  bits.push((m.deviceTypeFTD ?? m.fullThreadDevice) ? "FTD" : "MTD");
  if (m.fullNetworkData) bits.push("full-netdata");
  return bits.join(" · ");
}

/* ---------- table view ---------- */

function renderTable() {
  const tbody = document.querySelector("#node-table tbody");
  const rows = Object.values(state.nodes)
    .sort((a, b) => (a.role > b.role ? 1 : -1))
    .map((n) => {
      const rssi = bestRssi(n);
      const err = frameErr(n);
      const srcs = ["thread", "diag", "child", "br", "matter", "esphome", "ha", "mdns"]
        .filter((s) => n[s] && Object.keys(n[s]).length).join(", ");
      return `<tr data-ext="${n.extAddress}">
        <td>${esc(shortName(n))}</td>
        <td>${ROLE_LABEL[n.role] || n.role}${n.borderRouter ? " · BR" : ""}</td>
        <td>${esc(n.rloc16 ?? "")}</td>
        <td>${rssi != null ? rssi + " dBm" : ""}</td>
        <td>${err != null ? (err * 100).toFixed(1) + "%" : ""}</td>
        <td>${n.matter?.batteryPercent != null ? n.matter.batteryPercent + "%" : ""}</td>
        <td>${n.online === false ? "离线" : n.online ? "在线" : "?"}</td>
        <td class="subtle">${srcs}</td>
      </tr>`;
    });
  tbody.innerHTML = rows.join("");
  tbody.querySelectorAll("tr").forEach((tr) =>
    tr.addEventListener("click", () => {
      selected = tr.dataset.ext;
      document.getElementById("table-view").classList.add("hidden");
      renderSidebar(state.nodes[selected]);
      highlight();
    })
  );

  const others = (state.summary || {}).otherMatter || [];
  const wrap = document.getElementById("other-matter");
  if (!others.length) {
    wrap.innerHTML = "";
  } else {
    wrap.innerHTML = `<h3>非 Thread 的 Matter 设备(${others.length},不在网状图中)</h3>
      <table class="mini-table"><tr><th>设备</th><th>网络</th><th>Node ID</th><th>在线</th></tr>` +
      others.map((o) =>
        `<tr><td>${esc(o.nodeLabel || [o.vendorName, o.productName].filter(Boolean).join(" ") || "?")}</td>
         <td>${esc(o.network)}</td><td>${o.nodeId}</td>
         <td>${o.available ? "在线" : "离线"}</td></tr>`).join("") +
      `</table>`;
  }
}

/* ---------- controls ---------- */

document.getElementById("btn-refresh").addEventListener("click", async () => {
  await fetch("/api/refresh", { method: "POST" });
});
document.getElementById("btn-table").addEventListener("click", () => {
  document.getElementById("table-view").classList.toggle("hidden");
});
const btnArea = document.getElementById("btn-area");
function syncAreaBtn() {
  btnArea.classList.toggle("active", groupByArea);
}
btnArea.addEventListener("click", () => {
  groupByArea = !groupByArea;
  localStorage.setItem("groupByArea", groupByArea ? "1" : "0");
  syncAreaBtn();
  if (state) renderGraph();
});
syncAreaBtn();
const btnBinding = document.getElementById("btn-binding");
function syncBindingBtn() {
  btnBinding.classList.toggle("active", showBindings);
  document.getElementById("lg-binding").classList.toggle("hidden", !showBindings);
}
btnBinding.addEventListener("click", () => {
  showBindings = !showBindings;
  localStorage.setItem("showBindings", showBindings ? "1" : "0");
  syncBindingBtn();
  if (state) { renderBindings(); ticked(); }
});
syncBindingBtn();
const btnGroup = document.getElementById("btn-group");
function syncGroupBtn() {
  btnGroup.classList.toggle("active", showGroups);
}
btnGroup.addEventListener("click", () => {
  showGroups = !showGroups;
  localStorage.setItem("showGroups", showGroups ? "1" : "0");
  syncGroupBtn();
  if (state) { renderGroupRings(); renderGroupLegend(); ticked(); }
});
syncGroupBtn();
document.getElementById("btn-reset").addEventListener("click", () => {
  localStorage.removeItem("nodePos");
  localStorage.removeItem("areaPos");
  for (const k of Object.keys(savedNodePos)) delete savedNodePos[k];
  for (const k of Object.keys(savedAreaPos)) delete savedAreaPos[k];
  for (const d of sim.nodes()) d.fx = d.fy = null;
  syncPinned();
  if (state) renderGraph();
  sim.alpha(0.8).restart();
});
document.getElementById("sidebar-close").addEventListener("click", () => {
  document.getElementById("sidebar").classList.add("hidden");
  selected = null;
  highlight();
});

/* legend shapes */
document.querySelectorAll(".lgs").forEach((p) => {
  const role = p.dataset.role;
  p.setAttribute("d", d3.symbol(ROLE_SHAPE[role], 100)());
  p.setAttribute("transform", "translate(8,8)");
  p.style.fill = ROLE_COLOR[role];
});
