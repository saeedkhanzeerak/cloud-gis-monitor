import * as maplibregl from "./vendor/maplibre-gl.mjs";

const REFRESH_MS = 15000;
const ORDER = ["down", "degraded", "unknown", "up"];
const STATUS_TEXT = { up: "Up", degraded: "Degraded", down: "Down", unknown: "Not known" };
const KIND_TEXT = { server: "Server", edge: "Edge collector", service: "External service" };
const $ = (id) => document.getElementById(id);

let nodes = [];
let selected = null;
let lastUpdate = null;

// ---------- small helpers ----------

/** Create an element. Text goes in as text, never as HTML: messages quote remote servers. */
function el(tag, props = {}, ...children) {
  const e = document.createElement(tag);
  Object.assign(e, props);
  e.append(...children.filter((c) => c != null));
  return e;
}

async function get(path) {
  const r = await fetch(path, { headers: { Accept: "application/json" } });
  if (!r.ok) {
    const body = await r.json().catch(() => ({}));
    throw new Error(body.detail || `HTTP ${r.status}`);
  }
  return r.json();
}

function duration(seconds) {
  if (seconds < 90) return `${Math.max(0, Math.round(seconds))} s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  if (seconds < 129600) return `${Math.round(seconds / 3600)} h`;
  return `${Math.round(seconds / 86400)} days`;
}
const since = (iso) => duration((Date.now() - new Date(iso)) / 1000);
const ms = (v) => (v == null ? "" : v < 1000 ? `${Math.round(v)} ms` : `${(v / 1000).toFixed(1)} s`);

function bytes(n) {
  const units = ["B", "kB", "MB", "GB", "TB"];
  const i = n > 0 ? Math.min(4, Math.floor(Math.log(n) / Math.log(1024))) : 0;
  return `${(n / 1024 ** i).toFixed(i && n / 1024 ** i < 10 ? 1 : 0)} ${units[i]}`;
}
const color = (name) => getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim();

// ---------- symbols: the shape shows the kind, colour and mark show the status ----------

const SHAPES = {
  server: "M5 5h14v14H5z",
  edge: "M12 4a8 8 0 1 0 0 16a8 8 0 1 0 0-16z",
  service: "M12 2.5L21.5 12L12 21.5L2.5 12z",
};
const MARKS = {
  up: "M8.5 12.2l2.4 2.4l4.6-5",
  degraded: "M12 8v4.6M12 15.4v.2",
  down: "M9.4 9.4l5.2 5.2M14.6 9.4l-5.2 5.2",
  unknown: "M9 12h6",
};

function icon(kind, status) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", 20);
  svg.setAttribute("height", 20);
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  for (const [d, mark] of [[SHAPES[kind], false], [MARKS[status], true]]) {
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", d);
    path.setAttribute("style", mark
      ? "fill:none;stroke:var(--surface);stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round"
      : `fill:var(--${status})`);
    svg.append(path);
  }
  return svg;
}

/** The same symbol as pixels, for the map. */
function mapImage(kind, status) {
  const ratio = 2, size = 30 * ratio;
  const canvas = el("canvas", { width: size, height: size });
  const c = canvas.getContext("2d");
  c.scale(size / 24, size / 24);
  c.lineCap = c.lineJoin = "round";
  c.strokeStyle = color("surface");
  c.lineWidth = 2.5;
  c.stroke(new Path2D(SHAPES[kind]));
  c.fillStyle = color(status);
  c.fill(new Path2D(SHAPES[kind]));
  c.lineWidth = 2.2;
  c.stroke(new Path2D(MARKS[status]));
  return { image: c.getImageData(0, 0, size, size), ratio };
}

// ---------- map ----------

const tiles = () => [`${location.origin}/tiles/nodes/{z}/{x}/{y}.mvt?t=${Math.floor(Date.now() / REFRESH_MS)}`];
const byStatus = () => ["match", ["get", "status"],
  "down", color("down"), "degraded", color("degraded"), color("link")];

const map = new maplibregl.Map({
  container: "map",
  center: [20, 25],
  zoom: 1.3,
  maxZoom: 14,
  dragRotate: false,
  attributionControl: { compact: false, customAttribution: "Land: Natural Earth" },
  style: {
    version: 8,
    sources: {
      land: { type: "geojson", data: "/static/vendor/land-50m.geojson" },
      // Live nodes come as GeoJSON from Redis and keep working while PostGIS is down.
      // The lines between them come as vector tiles from PostGIS.
      nodes: { type: "geojson", data: { type: "FeatureCollection", features: [] } },
      tiles: { type: "vector", tiles: tiles(), maxzoom: 14 },
    },
    layers: [
      { id: "sea", type: "background", paint: { "background-color": color("sea") } },
      { id: "land", type: "fill", source: "land", paint: { "fill-color": color("land") } },
      { id: "coast", type: "line", source: "land", paint: { "line-color": color("coast"), "line-width": 0.8 } },
      {
        id: "links", type: "line", source: "tiles", "source-layer": "links",
        paint: { "line-color": byStatus(), "line-width": 1.6, "line-dasharray": [3, 2] },
      },
      {
        id: "selected", type: "circle", source: "nodes", filter: ["==", ["get", "id"], ""],
        paint: { "circle-radius": 20, "circle-opacity": 0, "circle-stroke-width": 3, "circle-stroke-color": color("accent") },
      },
      {
        id: "nodes", type: "symbol", source: "nodes",
        layout: {
          "icon-image": ["concat", ["get", "kind"], "-", ["get", "status"]],
          "icon-allow-overlap": true,
          // Problems are drawn on top.
          "symbol-sort-key": ["match", ["get", "status"], "down", 3, "degraded", 2, "unknown", 1, 0],
        },
      },
    ],
  },
});
map.touchZoomRotate.disableRotation();
map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
map.on("error", (e) => console.warn(e.error?.message ?? e));

function paintMap() {
  for (const kind of Object.keys(SHAPES)) {
    for (const status of Object.keys(MARKS)) {
      const { image, ratio } = mapImage(kind, status);
      const id = `${kind}-${status}`;
      if (map.hasImage(id)) map.updateImage(id, image);
      else map.addImage(id, image, { pixelRatio: ratio });
    }
  }
  map.setPaintProperty("sea", "background-color", color("sea"));
  map.setPaintProperty("land", "fill-color", color("land"));
  map.setPaintProperty("coast", "line-color", color("coast"));
  map.setPaintProperty("links", "line-color", byStatus());
  map.setPaintProperty("selected", "circle-stroke-color", color("accent"));
}
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", paintMap);

const popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 16 });
map.on("mousemove", "nodes", (e) => {
  const p = e.features[0].properties;
  map.getCanvas().style.cursor = "pointer";
  popup
    .setLngLat(e.features[0].geometry.coordinates.slice())
    .setDOMContent(el("div", {},
      el("strong", { textContent: p.name }),
      el("div", { className: `status ${p.status}`, textContent: STATUS_TEXT[p.status] })))
    .addTo(map);
});
map.on("mouseleave", "nodes", () => {
  map.getCanvas().style.cursor = "";
  popup.remove();
});
map.on("click", "nodes", (e) => { location.hash = e.features[0].properties.id; });

let shown = "";
function updateMap(geojson) {
  map.getSource("nodes").setData(geojson);
  // New tiles are only needed when a status changed.
  const now = geojson.features.map((f) => f.properties.status).join();
  if (shown && now !== shown) map.getSource("tiles").setTiles(tiles());
  if (!shown) {
    const bounds = new maplibregl.LngLatBounds();
    geojson.features.forEach((f) => bounds.extend(f.geometry.coordinates));
    map.fitBounds(bounds, { padding: 70, maxZoom: 6, animate: false });
  }
  shown = now;
}

// ---------- panel ----------

function headline(counts) {
  const parts = [];
  if (counts.down) parts.push(`${counts.down} down`);
  if (counts.degraded) parts.push(`${counts.degraded} degraded`);
  if (counts.unknown) parts.push(`${counts.unknown} not known`);
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  return parts.length ? `${parts.join(", ")}, ${counts.up} up` : `All ${total} nodes are up`;
}

function row(kind, status, title, right, text, id) {
  const button = el("button", { type: "button" },
    icon(kind, status),
    el("strong", { textContent: title }),
    el("span", { className: "number quiet", textContent: right }),
    el("span", { className: "text", textContent: text }));
  button.addEventListener("click", () => { location.hash = id; });
  return el("li", {}, button);
}

function worstMessage(node) {
  const checks = Object.values(node.checks);
  const worst = checks.find((c) => c.status === node.status);
  return node.status === "up" ? node.region : worst?.message ?? "";
}

function renderOverview(summary) {
  const byId = Object.fromEntries(nodes.map((n) => [n.id, n]));
  $("incidents-section").hidden = !summary.incidents.length;
  $("incidents").replaceChildren(...summary.incidents.map((i) =>
    row(byId[i.node_id]?.kind ?? "server", i.severity === "critical" ? "down" : "degraded",
      `${byId[i.node_id]?.name ?? i.node_id}, ${i.check}`, `for ${since(i.opened_at)}`, i.message, i.node_id)));

  const filter = $("filter").value;
  const visible = nodes
    .filter((n) => !filter || n.kind === filter || (filter === "problem" && n.status !== "up"))
    .sort((a, b) => ORDER.indexOf(a.status) - ORDER.indexOf(b.status) || a.name.localeCompare(b.name));
  $("nodes").replaceChildren(...visible.map((n) =>
    row(n.kind, n.status, n.name, ms(n.latency_ms), worstMessage(n), n.id)));
  if (!visible.length) $("nodes").append(el("li", { className: "quiet", textContent: "No nodes match." }));
}

/** Latency over 24 hours. Periods with failed checks are shaded. */
function chart(points) {
  const W = 340, H = 92, L = 44, B = 18;
  const end = Date.now(), start = end - 86400e3;
  const data = points.map((p) => ({ ...p, t: +new Date(p.at) })).filter((p) => p.t >= start);
  const timed = data.filter((p) => p.latency_ms != null);
  const top = Math.max(...timed.map((p) => p.latency_ms), 1) * 1.1;
  const x = (t) => L + ((t - start) / (end - start)) * (W - L);
  const y = (v) => (H - B) * (1 - v / top);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const add = (tag, attributes, text) => {
    const e = document.createElementNS(svg.namespaceURI, tag);
    for (const [k, v] of Object.entries(attributes)) e.setAttribute(k, v);
    if (text) e.textContent = text;
    svg.append(e);
    return e;
  };
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("role", "img");
  const mean = timed.reduce((a, p) => a + p.latency_ms, 0) / (timed.length || 1);
  const failed = data.reduce((a, p) => a + p.down, 0);
  svg.setAttribute("aria-label", `Response time over 24 hours: average ${ms(mean)}, ${failed} failed checks`);

  const step = Math.max(3, (W - L) / 480);
  for (const p of data.filter((p) => p.down)) {
    add("rect", { class: "outage", x: x(p.t), y: 0, width: step, height: H - B });
  }
  for (const v of [0, top / 2, top]) {
    add("line", { class: "grid", x1: L, x2: W, y1: y(v), y2: y(v) });
    if (v) add("text", { x: L - 6, y: y(v) + (v === top ? 9 : 4), "text-anchor": "end" }, ms(v));
  }
  add("text", { x: L, y: H - 3 }, "24 h ago");
  add("text", { x: W, y: H - 3, "text-anchor": "end" }, "now");
  // An outage or a gap in the data is a gap in the line, not a bridge over it.
  let path = "", last = null;
  for (const p of data) {
    if (p.latency_ms == null) { last = null; continue; }
    const joined = last != null && p.t - last < 3600e3;
    path += `${joined ? "L" : "M"}${x(p.t).toFixed(1)} ${y(p.latency_ms).toFixed(1)}`;
    last = p.t;
  }
  if (timed.length === 1) path += "h3";
  add("path", { class: "series", d: path });
  const cursor = add("line", { class: "cursor", y1: 0, y2: H - B, visibility: "hidden" });

  const tip = el("div", { className: "tip", hidden: true });
  const box = el("div", { className: "chart" }, svg, tip);
  svg.addEventListener("pointermove", (e) => {
    const r = svg.getBoundingClientRect();
    const scale = Math.min(r.width / W, r.height / H);
    const at = (e.clientX - r.left - (r.width - W * scale) / 2) / scale;
    const near = data.reduce((a, p) => (!a || Math.abs(x(p.t) - at) < Math.abs(x(a.t) - at) ? p : a), null);
    if (!near) return;
    cursor.setAttribute("x1", x(near.t));
    cursor.setAttribute("x2", x(near.t));
    cursor.setAttribute("visibility", "visible");
    const time = new Date(near.t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    tip.textContent = `${time}  ${near.latency_ms == null ? "no answer" : ms(near.latency_ms)}` +
      (near.down ? `, ${near.down} failed` : "");
    tip.hidden = false;
    const left = (r.width - W * scale) / 2 + x(near.t) * scale;
    tip.style.left = `${Math.min(Math.max(left, 60), r.width - 60)}px`;
  });
  svg.addEventListener("pointerleave", () => {
    tip.hidden = true;
    cursor.setAttribute("visibility", "hidden");
  });
  return box;
}

function table(head, rows) {
  const cell = (tag) => (v, i) => el(tag, { className: head[i].number ? "number" : "", textContent: v });
  return el("div", { className: "scroll" }, el("table", {},
    el("thead", {}, el("tr", {}, ...head.map((h) => h.text).map(cell("th")))),
    el("tbody", {}, ...rows.map((r) => el("tr", {}, ...r.map(cell("td")))))));
}

const PROBLEM_TEXT = { invalid: "Invalid", unused: "Never used", no_spatial_index: "No spatial index" };
function databaseTables(data) {
  const out = [];
  if (data.tables?.length) {
    out.push(table(
      [{ text: "Table" }, { text: "Size", number: true }, { text: "Bloat", number: true }, { text: "Index use", number: true }],
      data.tables.slice(0, 8).map((t) => [t.table, bytes(t.bytes),
        `${Math.round(t.bloat_pct ?? t.dead_pct)}%`,
        t.index_use_pct == null ? "" : `${Math.round(t.index_use_pct)}%`])));
  }
  if (data.index_problems?.length) {
    out.push(table(
      [{ text: "Index or column" }, { text: "Problem" }, { text: "Size", number: true }],
      data.index_problems.slice(0, 8).map((i) => [`${i.table}: ${i.index}`, PROBLEM_TEXT[i.problem], bytes(i.bytes)])));
  }
  return out;
}

async function renderDetail(id, focus) {
  const node = await get(`/api/v1/nodes/${encodeURIComponent(id)}`);
  const timed = Object.entries(node.checks).filter(([, c]) => c.latency_ms != null).map(([name]) => name);
  if (selected !== id) return;
  // Live part first. History needs PostGIS, and a database that is down answers slowly.
  if (focus) drawDetail(node, timed, null, [], null);
  let historyError = null;
  const history = (path) => get(path).catch((e) => { historyError = e.message; return null; });
  const [sla, ...series] = await Promise.all([
    history("/api/v1/sla?days=30"),
    ...timed.map((name) => history(`/api/v1/nodes/${id}/checks/${name}/series?hours=24`)),
  ]);
  if (selected === id) drawDetail(node, timed, sla?.find((s) => s.node_id === id), series, historyError);
}

function drawDetail(node, timed, own, series, historyError) {
  const back = el("button", { id: "back", type: "button", textContent: "← All nodes" });
  back.addEventListener("click", () => { location.hash = ""; });
  const facts = el("dl", { className: "facts" });
  const fact = (name, value, className = "") =>
    facts.append(el("div", {}, el("dt", { textContent: name }), el("dd", { className, textContent: value })));
  fact("Status", STATUS_TEXT[node.status], `status ${node.status}`);
  if (own) {
    fact(`Availability, last ${since(own.measured_from)}`, `${own.availability_pct.toFixed(2)}%`, "number");
    fact("Outages", `${own.outages}`, "number");
    fact("Total downtime", duration(own.downtime_seconds), "number");
    if (own.coverage_pct < 99) fact("Time observed", `${own.coverage_pct.toFixed(0)}%`, "number");
  }

  const checks = Object.entries(node.checks).map(([name, c]) => {
    const points = series[timed.indexOf(name)];
    return el("section", { className: "check" },
      el("div", { className: "check-head" },
        el("h3", { textContent: name }),
        el("span", { className: `status ${c.status}`, textContent: STATUS_TEXT[c.status] })),
      el("p", { className: "quiet", textContent: c.message }),
      c.at && el("p", { className: "quiet", textContent: `Checked ${since(c.at)} ago` }),
      points?.length ? chart(points) : null,
      ...databaseTables(c.data ?? {}));
  });
  const backHadFocus = document.activeElement?.id === "back";
  $("detail").replaceChildren(...[back,
    el("h2", { textContent: node.name }),
    el("p", { className: "quiet", textContent: `${KIND_TEXT[node.kind]} in ${node.region}` }),
    facts,
    historyError && el("p", { className: "quiet", textContent: `No history shown: ${historyError}.` }),
    ...checks].filter(Boolean));
  if (backHadFocus) back.focus({ preventScroll: true });
}

// ---------- refresh ----------

async function refresh() {
  try {
    const [summary, list, geojson] = await Promise.all([
      get("/api/v1/summary"), get("/api/v1/nodes"), get("/api/v1/nodes.geojson")]);
    nodes = list;
    lastUpdate = Date.now();
    $("headline").textContent = headline(summary.nodes);
    document.title = `${headline(summary.nodes)} · Cloud GIS Monitor`;
    $("notice").hidden = summary.worker_running;
    $("notice").textContent = "No worker is running, so nothing is being checked. The status shown is old.";
    renderOverview(summary);
    updateMap(geojson);
    if (selected) await renderDetail(selected, false);
  } catch (e) {
    $("notice").hidden = false;
    $("notice").textContent = `Cannot refresh: ${e.message}.`;
  }
}

async function select() {
  const id = decodeURIComponent(location.hash.slice(1));
  selected = nodes.some((n) => n.id === id) ? id : null;
  map.setFilter("selected", ["==", ["get", "id"], selected ?? ""]);
  if (!selected) {
    $("detail").hidden = true;
    $("overview").hidden = false;
    return;
  }
  const node = nodes.find((n) => n.id === id);
  map.easeTo({ center: [node.lon, node.lat], zoom: Math.max(map.getZoom(), 3) });
  $("panel").scrollTop = 0;
  $("detail").replaceChildren(el("h2", { textContent: node.name }));
  $("overview").hidden = true;
  $("detail").hidden = false;
  $("detail").focus({ preventScroll: true });
  await renderDetail(id, true);
}

setInterval(() => {
  if (lastUpdate) $("updated").textContent = `Updated ${duration((Date.now() - lastUpdate) / 1000)} ago`;
}, 1000);

for (const kind of Object.keys(SHAPES)) {
  $("legend").append(el("span", {}, icon(kind, "up"), KIND_TEXT[kind]));
}
for (const status of ["up", "degraded", "down", "unknown"]) {
  $("legend").append(el("span", {}, icon("edge", status), STATUS_TEXT[status]));
}
$("filter").addEventListener("change", refresh);

map.on("load", async () => {
  paintMap();
  await refresh();
  addEventListener("hashchange", () => select().catch((e) => console.error(e)));
  if (location.hash) await select();
  setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
});
