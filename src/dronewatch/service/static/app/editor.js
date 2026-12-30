// ---------- розстановка датчиків (лише демо: у бойовому режимі датчики з ключами задає конфіг) ----------
// Датчик ставиться кліком по карті, перетягується мишею, прибирається кнопкою ×. Кожна зміна це повна нова розстановка
// на сервері (PUT /api/layout): він перевіряє її й перезапускає симуляцію, тож карта завжди показує те, що рахує рушій.
import { serverText, serverZoneName, t } from "./i18n.js";
import { S, api, esc, paint, trails } from "./core.js";
import { fc, feat, pushData, pushSensors, pushZones, toLL } from "./map.js";
import { frameFor } from "./geo.js";
import { openSensors, renderSensors } from "./panels.js";
import { stopViewer } from "./viewer3d.js";

let layoutChain = Promise.resolve();
let layoutVersion = 0, pendingLayouts = 0;

// Зберігаємо послідовно. Змінити локальну розстановку може тільки остання відповідь.
function queueLayout(save) {
  const version = ++layoutVersion;
  pendingLayouts++;
  layoutChain = layoutChain.then(() => save(version)).finally(() => { pendingLayouts--; });
}
export const typeInfo = id => ((S.cfg && S.cfg.sensor_types) || []).find(trk => trk.id === id);
const round1 = v => Math.round(v * 10) / 10;

function fromLL(lng, lat) {   // обернене до toLL: градуси -> метри (схід, північ)
  return frameFor(S.cfg.origin).toXY(lng, lat);
}

function notice(text) {
  const el = document.createElement("div");
  el.className = "toast WARNING"; el.textContent = text;
  document.getElementById("toast").appendChild(el);
  setTimeout(() => el.remove(), 6000);
}

export function sensorSpec(type) {
  const sg = type.sigma, radar = type.label === "radar";
  const acc = radar ? t("spec.accuracy_radar", { r: sg[0], a: sg[1], e: sg[2] }) : t("spec.accuracy_bearing", { a: sg[0] });
  const view = type.fov_deg < 360 ? t("spec.sector_handle", { fov: type.fov_deg }) : t("spec.all_round");
  return t("spec.palette", { name: serverText(type.name), range: type.max_range, view, pd: Math.round(type.pd * 100), acc,
    gives: radar ? t("spec.gives_radar") : t("spec.gives_bearing") });
}

// ---------- підсвітка покриття (рахує сервер: POST /api/coverage) ----------
// Клас клітинки буферної зони: що система зможе зробити з ціллю саме тут
const COVERAGE = [
  { name: "blind",  color: "#ff3b63", label: t("coverage.blind") },
  { name: "weak",   color: "#ffb020", label: t("coverage.weak") },
  { name: "good",   color: "#9be564", label: t("coverage.good") },
  { name: "strong", color: "#33e6c2", label: t("coverage.strong") },
];
// Карта «з якої висоти видно»: групи порогів, межі ті самі, що FLOOR_BINS_M на сервері; остання група: не видно зовсім
const FLOOR = [
  { max: 10,       color: "#33e6c2", label: t("floor.10") },
  { max: 30,       color: "#9be564", label: t("floor.30") },
  { max: 60,       color: "#ffd84d", label: t("floor.60") },
  { max: 120,      color: "#ff9330", label: t("floor.120") },
  { max: Infinity, color: "#d9542b", label: t("floor.high") },
  { max: null,     color: "#ff3b63", label: t("floor.never") },
];
const floorColor = m => (m === null ? FLOOR[FLOOR.length - 1] : FLOOR.find(f => m <= f.max)).color;
const floorOn = () => document.getElementById("cov-floor").checked;
// Карта точності: похибка позиції (1σ, м) за межами BINS_M на сервері (accuracy.py); перед останньою групою «немає позиції»
const ACC = [
  { max: 5,        color: "#33e6c2", label: t("acc.5") },
  { max: 10,       color: "#9be564", label: t("acc.10") },
  { max: 25,       color: "#ffd84d", label: t("acc.25") },
  { max: 50,       color: "#ff9330", label: t("acc.50") },
  { max: 100,      color: "#d9542b", label: t("acc.100") },
  { max: Infinity, color: "#8a1f3d", label: t("acc.high") },
  { max: null,     color: "#ff3b63", label: t("acc.none") },
];
const accColor = m => (m === null ? ACC[ACC.length - 1] : ACC.find(f => m <= f.max)).color;
const accOn = () => document.getElementById("cov-acc").checked;
const sizeOf = () => document.getElementById("cov-size").value;   // клас дрона: радар ловить малий дрон лише ближче
const treesOn = () => document.getElementById("cov-trees").checked;
const coverageUrl = () => {
  const q = [floorOn() && "floor=true", accOn() && "accuracy=true", treesOn() && "trees=true", sizeOf() !== "micro" && "target=" + sizeOf()].filter(Boolean).join("&");
  return "/api/coverage" + (q ? "?" + q : "");
};
let covSig = "", covPending = "", covTimer = null, covSeq = 0;   // covSig: намальоване, covPending: те, що зараз летить
const covSignature = () => JSON.stringify([floorOn(), accOn(), treesOn(), sizeOf(), S.cfg.sensors.map(s => [s.id, s.type, s.pos, s.heading_deg, s.height, s.tilt_deg])]);

function clearCoverage() {
  if (S.map && S.map.getSource("coverage")) S.map.getSource("coverage").setData(fc([]));
  document.getElementById("cov-stats").innerHTML = ""; covSig = "";
  clearTimeout(covTimer); covTimer = null;   // і запит, що ще чекає в черзі: інакше він намалює вимкнене
  covSeq++; covPending = "";   // відповідь, що ще летить, належить старому режиму: не малюємо її
}

export function scheduleCoverage() {
  // у редакторі покриття видно завжди: розставляти датчики наосліп не можна
  if (!(document.getElementById("cov-on").checked || S.editing) || !S.cfg || S.replay) return;
  const sig = covSignature();
  // sig === covPending: такий самий запит уже летить. Без цього кожен кадр стану слав новий, і відповідь, повільніша за паузу
  // між кадрами, щоразу ставала застарілою
  if (sig === covSig || sig === covPending || covTimer) return;   // розстановка та сама, або запит уже заплановано (піде з найновішою)
  covTimer = setTimeout(runCoverage, 120);
}

async function runCoverage() {
  covTimer = null;
  const my = ++covSeq, sig = covSignature(), url = coverageUrl(), withTrees = treesOn();
  const body = layoutBody();
  covPending = sig;
  try {
    const r = S.editing   // у редакторі рахуємо розстановку, що ще тягнеться; поза ним беремо поточні датчики рушія (працює й у бойовому режимі)
      ? await fetch(url, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
      : await fetch(url, { credentials: "same-origin" });
    if (r.status === 401) { location.replace("/login"); return; }
    if (my !== covSeq) return;   // застаріла відповідь: з'явилась новіша розстановка
    if (!r.ok) { clearCoverage(); covSig = sig; document.getElementById("cov-stats").textContent = t("cov.unavailable"); return; }
    const data = await r.json();
    if (my !== covSeq) return;   // поки читали відповідь, покриття вимкнули або змінили
    if (drawCoverage(data, withTrees)) covSig = sig;
  } catch (err) { /* сервіс тимчасово недоступний: підсвітка просто лишається попередньою */ }
  finally { if (my === covSeq) covPending = ""; }
}

function drawCoverage(c, askedTrees) {
  if (!S.map || !S.map.getSource("coverage")) return false;   // карта ще не готова: спробуємо з наступним оновленням
  const s = c.cell;
  S.map.getSource("coverage").setData(fc(c.cells.map(([ix, iy, k], i) => feat({ type: "Polygon", coordinates: [[
    toLL(ix * s, iy * s), toLL((ix + 1) * s, iy * s), toLL((ix + 1) * s, (iy + 1) * s), toLL(ix * s, (iy + 1) * s), toLL(ix * s, iy * s)]] },
    { color: c.accuracy ? accColor(c.accuracy.h[i]) : c.floor ? floorColor(c.floor[i]) : COVERAGE[k].color }))));
  const counted = [c.terrain && t("cov.terrain_word"), c.buildings && t("cov.buildings_word")].filter(Boolean).join(t("cov.and"));
  const grounded = c.terrain || c.buildings;   // справжні дані; самі лише дерева їх не замінюють
  // Дерева: або чесно «гірший випадок з припущеною висотою», або чесно «не враховано», хоч галочка стоїть
  const treeNote = !askedTrees ? "" : `<div class="sub t-warn">${esc(c.trees ? t("cov.trees_worst", { h: c.tree_height_m }) : t("cov.trees_missing"))}</div>`;
  const missed = c.trees ? t("cov.missed_wires") : t("cov.missed_all");
  if (c.accuracy) {
    const a = c.accuracy;
    document.getElementById("cov-stats").innerHTML = ACC.map((f, i) =>
      `<div><i data-bg="${f.color}"></i>${esc(f.label)}<b>${a.stats[i]} %</b></div>`).join("") +
      `<div class="sub">${esc(t("cov.acc_median", { m: a.median_h_m === null ? "-" : a.median_h_m, alt: c.target_alt_m }))}</div>` +
      treeNote + `<div class="sub">${esc(t("cov.acc_limits"))}</div>`;
    paint(document.getElementById("cov-stats"));
    return true;
  }
  if (c.floor) {
    document.getElementById("cov-stats").innerHTML = FLOOR.map((f, i) =>
      `<div><i data-bg="${f.color}"></i>${esc(f.label)}<b>${c.floor_stats[i]} %</b></div>`).join("") +
      `<div class="sub">${esc(grounded ? t("cov.floor_grounded", { what: counted, missed }) : t("cov.floor_flat"))}</div>` + treeNote +
      `<div class="sub">${esc(t("cov.floor_limits"))}</div>`;
    paint(document.getElementById("cov-stats"));
    return true;
  }
  document.getElementById("cov-stats").innerHTML = COVERAGE.slice().reverse().map(k =>
    `<div><i data-bg="${k.color}"></i>${esc(k.label)}<b>${c.stats[k.name]} %</b></div>`).join("") +
    `<div class="sub"><span>${t("cov.ident", { pct: Number(c.stats.ident) })}</span></div>` +   // розмітка лише зі словника, число з сервера
    `<div class="sub">${esc(grounded ? t("cov.grounded", { what: counted, alt: c.target_alt_m }) : t("cov.flat"))}</div>` + treeNote;
  paint(document.getElementById("cov-stats"));
  return true;
}

const param = key => ({ max_range: t("param.max_range"), fov: t("param.fov"), sigma: t("param.sigma"), sigma_range: t("param.sigma_range"),
  pd: t("param.pd"), clutter: t("param.clutter") })[key] || key;

// Реальна модель: що підтвердив виробник, що ми лише припустили, і де це написано
export function realInfoHtml(type) {
  const r = type.real; if (!r) return "";
  const safe = u => /^https:\/\//.test(u);
  const links = r.sources.filter(safe).map((u, i) => `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer">${esc(t("real.source", { n: i + 1 }))}</a>`).join(", ");
  return `<div class="real-info"><b>${esc(r.vendor)} · ${esc(serverText(r.model))}</b><br>` +
    `${esc(t("real.known", { list: Object.values(r.known).map(serverText).join("; ") }))}<br>` +
    `<span class="assumed">${esc(t("real.assumed", { list: r.assumed.map(param).join(", ") }))}</span><br>` +
    `${esc(serverText(r.note))}<br>${esc(t("real.extra", { list: r.extra.map(serverText).join("; ") }))}<br>${links}` +
    (r.files && r.files.length ? esc(t("real.files", { list: r.files.join(", ") })) : "") + `</div>`;
}

function renderPalette() {
  const btn = type => `<button type="button" data-tool="${esc(type.id)}" class="${S.tool === type.id ? "on" : ""}${type.real ? " real" : ""}" title="${esc(sensorSpec(type))}">${esc(serverText(type.name))}</button>`;
  const generic = S.cfg.sensor_types.filter(x => !x.real), real = S.cfg.sensor_types.filter(x => x.real);
  document.getElementById("palette").innerHTML = `<button type="button" data-tool="" class="${S.tool ? "" : "on"}">${esc(t("editor.cursor"))}</button>` + generic.map(btn).join("") +
    (real.length ? `<div class="grp">${esc(t("catalog.real"))}</div>` + real.map(btn).join("") : "");
  const info = S.tool && typeInfo(S.tool);
  document.getElementById("palette-hint").innerHTML = info ? esc(sensorSpec(info) + t("editor.place_hint")) + realInfoHtml(info) : esc(t("editor.hint"));
  if (S.map) S.map.getCanvas().style.cursor = S.editing && S.tool ? "crosshair" : "";
}

function setEditing(on) {
  S.editing = on; S.tool = null; S.drag = null;
  document.getElementById("editor").hidden = !on;
  const btn = document.getElementById("edit-sensors");
  btn.classList.toggle("on", on); btn.textContent = on ? t("editor.done") : t("editor.place");
  if (on) renderPalette(); else if (S.map) S.map.getCanvas().style.cursor = "";
  renderSensors(S.state ? S.state.sensors || [] : []);
  clearCoverage(); scheduleCoverage();   // редактор і перегляд беруть покриття з різних джерел
  pushSensors();   // ручки повороту секторних датчиків показуються лише в редакторі
}

// Зони виводяться з радарів (те саме правило, що в layout.derive_zones на сервері): навколо кожного радара буферна й критична.
// Тут це лише миттєвий перегляд, щоб зони їхали разом із радаром ще до відповіді сервера; остаточні зони приходять від нього.
// Без радарів зони залежать від центра датчиків: тоді чекаємо сервер.
function previewZones() {
  const radars = S.cfg.sensors.filter(s => s.label === "radar"), r = S.cfg.zone_rule;
  if (!radars.length || !r) return;
  S.cfg.zones = radars.flatMap(s => [
    { name: serverZoneName("WARNING", s.id), level: "WARNING", radius: round1(s.max_range * r.buffer), center: s.pos.slice() },
    { name: serverZoneName("CRITICAL", s.id), level: "CRITICAL", radius: round1(s.max_range * r.critical), center: s.pos.slice() }]);
  pushZones();
}

function applyConfig(nc, version) {
  if (version !== layoutVersion || S.drag) return;
  S.cfg.sensors = nc.sensors; S.cfg.zones = nc.zones; S.cfg.layout_rev = nc.layout_rev;
  trails.clear(); S.selected = null;   // рушій почав новий сеанс: старі треки й виділення більше нічого не означають
  if (S.popup) { const p = S.popup; S.popup = null; stopViewer(); p.remove(); }
  pushData();
}

export async function reloadConfig() {
  if (pendingLayouts || S.drag) return;
  await restoreConfig(layoutVersion);
}

async function restoreConfig(version) {
  const fresh = await api("/api/config");
  if (version !== layoutVersion || S.drag) return;
  Object.assign(S.cfg, fresh);
  trails.clear(); pushData();
  if (S.editing) renderPalette();
}

// Тіло PUT /api/layout і POST /api/coverage: висота йде разом з рештою, інакше збереження скинуло б її в нуль
function layoutBody() {
  return { sensors: S.cfg.sensors.map(s => ({ id: s.id, type: s.type, x: round1(s.pos[0]), y: round1(s.pos[1]),
                                              heading: (s.heading_deg || 0) % 360, height: s.height || 0, tilt: s.tilt_deg || 0 })) };
}

export function setSensorHeight(id, value) {
  const s = S.cfg.sensors.find(x => x.id === id); if (!s) return;
  const h = Math.min(300, Math.max(0, Number.isFinite(value) ? round1(value) : 0));
  if (h === (s.height || 0)) return;
  s.height = h;
  scheduleCoverage(); commitLayout();
}

export function setSensorTilt(id, value) {
  const s = S.cfg.sensors.find(x => x.id === id); if (!s) return;
  const v = Math.min(90, Math.max(-45, Number.isFinite(value) ? round1(value) : 0));
  if (v === (s.tilt_deg || 0)) return;
  s.tilt_deg = v;
  scheduleCoverage(); commitLayout();
}

function commitLayout() {
  const body = layoutBody();
  queueLayout(async version => {
    try {
      const r = await fetch("/api/layout", { method: "PUT", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (r.status === 401) { location.replace("/login"); return; }
      if (!r.ok) {
        const d = await r.json().catch(() => ({}));
        const reason = ((d.detail && d.detail[0] && d.detail[0].msg) || t("editor.error_code", { status: r.status })).replace(/^Value error, /, "");
        notice(typeof d.detail === "string" ? serverText(d.detail) : t("editor.rejected", { reason: serverText(reason) }));
        if (version === layoutVersion) await restoreConfig(version);   // повертаємо те, що справді діє на сервері
        return;
      }
      applyConfig(await r.json(), version);
    } catch (err) { notice(t("editor.save_unreachable")); }
  });
}

export function addSensor(lngLat) {
  const info = typeInfo(S.tool); if (!info) return;
  const [x, y] = fromLL(lngLat.lng, lngLat.lat).map(round1);
  if (S.cfg.sensors.length >= S.cfg.max_sensors) return notice(t("editor.too_many", { n: S.cfg.max_sensors }));
  if (Math.abs(x) > S.cfg.layout_limit_m || Math.abs(y) > S.cfg.layout_limit_m) return notice(t("editor.too_far", { n: S.cfg.layout_limit_m }));
  const prefix = info.label === "radar" ? "R" : info.label === "rf" ? "RF" : "AC";
  let n = 1; while (S.cfg.sensors.some(s => s.id === prefix + n)) n++;
  // секторний датчик одразу дивиться на центр охоронюваної ділянки (середина зон; без зон: на початок координат)
  const cz = S.cfg.zones.length ? [S.cfg.zones.reduce((a, z) => a + z.center[0], 0) / S.cfg.zones.length, S.cfg.zones.reduce((a, z) => a + z.center[1], 0) / S.cfg.zones.length] : [0, 0];
  const heading = Math.hypot(cz[0] - x, cz[1] - y) < 10 ? 0 : round1((Math.atan2(cz[0] - x, cz[1] - y) * 180 / Math.PI + 360) % 360);
  S.cfg.sensors.push({ id: prefix + n, type: info.id, kind: info.label === "radar" ? "radar" : "bearing", label: info.label, pos: [x, y],
                     max_range: info.max_range, fov_deg: info.fov_deg, heading_deg: heading, height: 0, vfov_deg: info.vfov_deg ?? 180, tilt_deg: 0,
                     sigma: info.sigma, pd: info.pd });
  pushSensors(); previewZones(); commitLayout();
}

export function setupSensorEditing() {
  S.map.on("mousedown", "sensors-dot", e => {
    if (!S.editing || S.tool || (S.map.rotateOn && S.map.rotateOn()) || e.originalEvent.button !== 0) return;
    e.preventDefault();
    S.drag = { sid: e.features[0].properties.sid, moved: false };
    S.map.dragPan.disable(); S.map.getCanvas().style.cursor = "grabbing";
  });
  S.map.on("mousedown", "handles-dot", e => {   // ручка повороту: тягнеш, і сектор повертається в бік курсора
    if (!S.editing || (S.map.rotateOn && S.map.rotateOn()) || e.originalEvent.button !== 0) return;
    e.preventDefault();
    S.drag = { sid: e.features[0].properties.sid, moved: false, turn: true };
    S.map.dragPan.disable(); S.map.getCanvas().style.cursor = "grabbing";
  });
  S.map.on("mouseenter", "handles-dot", () => { if (S.editing && !S.drag) S.map.getCanvas().style.cursor = "grab"; });
  S.map.on("mouseleave", "handles-dot", () => { if (!S.drag) S.map.getCanvas().style.cursor = S.editing && S.tool ? "crosshair" : ""; });
  S.map.on("mousemove", e => {
    if (!S.drag) return;
    const s = S.cfg.sensors.find(x => x.id === S.drag.sid); if (!s) return;
    if (S.drag.turn) {
      const [x, y] = fromLL(e.lngLat.lng, e.lngLat.lat);
      s.heading_deg = round1((Math.atan2(x - s.pos[0], y - s.pos[1]) * 180 / Math.PI + 360) % 360);
      S.drag.moved = true; pushSensors(); return;
    }
    const lim = S.cfg.layout_limit_m, [x, y] = fromLL(e.lngLat.lng, e.lngLat.lat);
    s.pos = [round1(Math.max(-lim, Math.min(lim, x))), round1(Math.max(-lim, Math.min(lim, y)))];
    S.drag.moved = true; pushSensors(); previewZones();
  });
  addEventListener("mouseup", () => {
    if (!S.drag) return;
    const d = S.drag; S.drag = null;
    if (!(S.map.rotateOn && S.map.rotateOn())) S.map.dragPan.enable();
    S.map.getCanvas().style.cursor = S.editing && !S.tool ? "grab" : "";
    if (d.moved) {
      S.suppressClick = true; setTimeout(() => { S.suppressClick = false; }, 0);   // клік після відпускання приходить одразу; якщо його не буде, прапорець не має «з'їсти» наступний
      commitLayout();
    }
  });
  S.map.on("mouseenter", "sensors-dot", () => { if (S.editing && !S.tool && !S.drag) S.map.getCanvas().style.cursor = "grab"; });
  S.map.on("mouseleave", "sensors-dot", () => { if (!S.drag) S.map.getCanvas().style.cursor = S.editing && S.tool ? "crosshair" : ""; });
}

document.getElementById("edit-sensors").addEventListener("click", () => setEditing(!S.editing));
// Перетягування типу з каталогу (або з палітри) прямо на карту: ставить датчик у місці скидання
document.getElementById("catalog-body").addEventListener("dragstart", e => {
  const d = e.target.closest && e.target.closest("[data-type]"); if (!d || !S.cfg.editable) return;
  e.dataTransfer.setData("text/plain", "sensor:" + d.dataset.type); e.dataTransfer.effectAllowed = "copy";
});
{
  const mapEl = document.getElementById("map");
  mapEl.addEventListener("dragover", e => { if (S.cfg && S.cfg.editable) { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; } });
  mapEl.addEventListener("drop", e => {
    const m = /^sensor:(.+)$/.exec(e.dataTransfer.getData("text/plain") || "");
    if (!m || !S.cfg || !S.cfg.editable || !S.map) return;
    e.preventDefault();
    const r = mapEl.getBoundingClientRect();
    if (!S.editing) setEditing(true);
    S.tool = m[1]; addSensor(S.map.unproject([e.clientX - r.left, e.clientY - r.top])); S.tool = null; renderPalette();
  });
}
(() => {   // легенда закриває лише потрібну частину мапи: за замовчуванням згорнута, вибір памʼятається
  const box = document.getElementById("legend"), btn = document.getElementById("legend-toggle");
  const set = collapsed => { box.classList.toggle("collapsed", collapsed); btn.setAttribute("aria-expanded", String(!collapsed)); };
  try { if (localStorage.getItem("legend-open") === "1") set(false); } catch { /* сховище недоступне: лишаємо згорнутою */ }
  btn.addEventListener("click", () => {
    const collapsed = !box.classList.contains("collapsed"); set(collapsed);
    try { localStorage.setItem("legend-open", collapsed ? "0" : "1"); } catch { /* не критично */ }
  });
})();
// Покриття за замовчуванням вимкнене: спокійна карта. Вибір оператора памʼятається
function setCoverage(on) {
  document.getElementById("cov-on").checked = on;
  document.getElementById("cov-toggle").setAttribute("aria-pressed", String(on));
  try { localStorage.setItem("dw-coverage", on ? "on" : "off"); } catch { /* не критично */ }
  clearCoverage(); scheduleCoverage();
}
try { if (localStorage.getItem("dw-coverage") === "on") setCoverage(true); } catch { /* сховище недоступне: лишаємо вимкненим */ }
document.getElementById("cov-toggle").addEventListener("click", () => setCoverage(!document.getElementById("cov-on").checked));
document.getElementById("cov-on").addEventListener("change", e => setCoverage(e.target.checked));
document.getElementById("cov-size").addEventListener("change", () => setCoverage(true));
for (const id of ["cov-floor", "cov-acc", "cov-trees"]) document.getElementById(id).addEventListener("change", e => {
  // висоти й точність показують різне в тих самих клітинках: одночасно лише одне
  if (e.target.checked && id === "cov-floor") document.getElementById("cov-acc").checked = false;
  if (e.target.checked && id === "cov-acc") document.getElementById("cov-floor").checked = false;
  if (e.target.checked) setCoverage(true);   // галочки міняють той самий шар підсвітки
  else { clearCoverage(); scheduleCoverage(); }
});
document.getElementById("palette").addEventListener("click", e => {
  const b = e.target.closest("button[data-tool]"); if (!b) return;
  S.tool = b.dataset.tool || null; renderPalette();
});
document.getElementById("sensors").addEventListener("click", e => {
  if (e.target.closest("a") || e.target.closest(".sensor-h")) return;   // посилання в описі й поле висоти не згортають опис
  const row = e.target.closest(".sensor");
  if (row && !e.target.closest("button[data-del]")) {   // клік по датчику розгортає його опис
    const id = row.querySelector("span").firstChild.textContent.trim();
    if (openSensors.has(id)) openSensors.delete(id); else openSensors.add(id);
    renderSensors(S.state ? S.state.sensors || [] : []);
    return;
  }
  const b = e.target.closest("button[data-del]"); if (!b || !S.editing) return;
  S.cfg.sensors = S.cfg.sensors.filter(s => s.id !== b.dataset.del);
  pushSensors(); previewZones(); commitLayout();
});
document.getElementById("sensors").addEventListener("change", e => {
  const inp = e.target.closest("input[data-h], input[data-tilt]"); if (!inp || !S.editing) return;
  if (inp.dataset.tilt) setSensorTilt(inp.dataset.tilt, inp.valueAsNumber);
  else setSensorHeight(inp.dataset.h, inp.valueAsNumber);
  inp.blur();   // після blur renderSensors знову малює список, уже з прийнятим (обрізаним до 0..300) значенням
  renderSensors(S.state ? S.state.sensors || [] : []);
});
document.getElementById("layout-reset").addEventListener("click", () => {
  queueLayout(async version => {
    try {
      const r = await fetch("/api/layout", { method: "DELETE", credentials: "same-origin" });
      if (r.status === 401) { location.replace("/login"); return; }
      if (r.ok) applyConfig(await r.json(), version); else notice(t("editor.reset_failed"));
    } catch (err) { notice(t("editor.reset_unreachable")); }
  });
});
addEventListener("keydown", e => { if (e.key === "Escape" && S.editing && S.tool) { S.tool = null; renderPalette(); } });
