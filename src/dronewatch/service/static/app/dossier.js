// ---------- досьє цілі ----------
// Радар міряє лише положення й рух. Тип і приналежність дає RF-ідентифікація (протокол дрона), а без неї лишається
// явно позначена оцінка за швидкістю й висотою, а не вигадана класифікація.
import { serverText, t } from "./i18n.js";
import { altText, altWarning, LEVEL_TEXT, S, SIDE, esc, evidenceText, mdLite, paint, pressed, radarHint } from "./core.js";
import { pushData, toLL } from "./map.js";
import { ensureViewer, setDroneModel, startViewer, stopViewer } from "./viewer3d.js";

function guessClass(track) {
  if (track.speed >= 22) return t("dossier.fast");
  if (track.speed <= 6) return t("dossier.slow");
  return t("dossier.typical");
}
const COMPASS = [t("compass.n"), t("compass.ne"), t("compass.e"), t("compass.se"), t("compass.s"), t("compass.sw"), t("compass.w"), t("compass.nw")];
function heading(track) {
  if (track.speed < 1) return "—";
  const deg = (Math.round(Math.atan2(track.vx, track.vy) * 180 / Math.PI) + 360) % 360;
  return deg + "° " + COMPASS[Math.round(deg / 45) % 8];
}

let detailsOpen = false;   // чи розгорнуто «докладніше»: памʼятаємо між оновленнями (вікно перемальовується щоскану)
// Куди впаде ціль, що пікірує. Назву зони присилає сервер: вона може бути довільною з конфігу, тому лише через esc
function impactLine(track) {
  const hit = track.diving && track.impact;
  if (!hit) return "";
  const where = hit.zone ? serverText(hit.zone) : t("dossier.impact_outside");
  const edge = hit.near_edge ? " · " + t("dossier.impact_edge") : "";
  return `<div class="impact">${esc(t("dossier.impact_zone", { zone: where, r: Math.round(hit.r) }) + edge)}</div>`;
}

function dossierParts(track) {
  const side = SIDE[track.side] || SIDE.unknown, ll = toLL(track.x, track.y);
  const ident = track.identity_conflict
    ? `<div class="hint">${esc(t("dossier.conflict"))}</div>`
    : track.identified_by
    ? `<div class="hint">${esc(t("dossier.identified", { demo: S.cfg.demo ? t("dossier.demo_note") : "" }))}</div>`
    : `<div class="hint">${esc(t("dossier.estimate", { guess: guessClass(track) }))}</div>`;
  const dive = track.diving ? `<div class="dive">${esc(t("dossier.dive", { detail: track.ttg ? t("dossier.dive_known", { n: track.ttg }) : t("dossier.dive_unknown") }))}${impactLine(track)}</div>` : "";
  const head = `<div class="ttl"><span>${esc(t("dossier.target", { id: track.id }))}</span><b data-fg="${side.color}">${esc(side.label)}</b></div>` + dive +
    `<div class="model">${esc(serverText(track.model_name) || (track.identity_conflict ? t("dossier.rf_conflict") : t("dossier.no_type")))}</div>` +
    (track.drone_kind ? `<div class="sub">${esc(serverText(track.drone_kind))} · ${esc(serverText(track.country))}</div>` : "");
  const row = (key, value, cls = "") => `<dt>${esc(t(key))}</dt><dd${cls ? ` class="${cls}"` : ""}>${value}</dd>`;
  const change = track.rf_change;
  const rfName = (key, name) => key === "conflict" ? t("dossier.rf_disagreement") : serverText(name) || "—";
  const rf = (change ? row("dossier.rf_change", esc(rfName(change.previous, change.previous_name) + " → " + rfName(change.current, change.current_name))) : "") +
    (track.rf_stale ? `<dt>RF</dt><dd>${esc(t("dossier.rf_stale"))}</dd>` : "");
  const body = "<dl>" + row("dossier.speed", `<b>${track.speed} ${t("unit.ms")}</b> · ${Math.round(track.speed * 3.6)} ${t("unit.kmh")}`) +
    row("dossier.altitude", track.alt_known === false ? esc(t("dossier.alt_unknown")) : esc(altWarning(track)) || altText(track) + " " + t("unit.m")) +
    (track.alt_known === false ? "" : row("dossier.vspeed", `${track.vz > 0 ? "+" : ""}${track.vz} ${t("unit.ms")}${track.diving && track.ttg ? esc(t("dossier.to_ground", { n: track.ttg })) : ""}`, track.diving ? "CRITICAL" : "")) +
    row("dossier.course", heading(track)) +
    row("dossier.level", LEVEL_TEXT[track.level], track.level) +
    row("dossier.confirmed_by", esc(evidenceText(track.kinds, track.model || track.identity_conflict))) + rf +
    (track.radar_hint ? row("radar_hint.label", esc(radarHint(track, true))) : "") + "</dl>" +
    `<details${detailsOpen ? " open" : ""}><summary>${esc(t("dossier.more"))}</summary><dl>` +
    row("dossier.coords", `${ll[1].toFixed(5)}, ${ll[0].toFixed(5)}`) +
    row("dossier.error", `±${track.err} ${t("unit.m")}`) +
    row("dossier.score", String(track.score)) + "</dl></details>" + ident;
  return { head, body };
}

// Досьє — спливаюче вікно, привʼязане до цілі: летить разом із нею. Його каркас будується один раз (інакше щоразу
// знищувався б canvas із 3D-моделлю), оновлюються лише текстові частини.
function fillDossier(p, track) {
  const parts = dossierParts(track);
  p._head.innerHTML = parts.head;
  paint(p._head);
  if (!pressed(p._body)) {
    p._body.innerHTML = parts.body;
    const det = p._body.querySelector("details");
    if (det) det.addEventListener("toggle", () => { detailsOpen = det.open; });
  }
  const side = SIDE[track.side] || SIDE.unknown, ghost = !track.shape;
  const v = ensureViewer(p._view);
  p._view.hidden = !v;
  if (v) {
    setDroneModel(v, track.shape || "quad", side.color, ghost);
    p._cap.textContent = ghost ? t("viewer.unknown_model") : t("viewer.class_shape");
    startViewer();
  }
}

// Досьє стоїть збоку від цілі, щоб її не закривати. Бік міняється лише коли на поточному картка вже не вміщується.
// На вузькій карті (телефон) збоку місця нема: там, як і раніше, над ціллю.
const SIDE_GAP = 36, ABOVE_GAP = 20;
const cardWidth = p => p.getElement().querySelector(".maplibregl-popup-content").offsetWidth;
function placeCard(p, track) {
  const W = S.map.getContainer().clientWidth, w = cardWidth(p), x = S.map.project(toLL(track.x, track.y)).x, now = p.options.anchor;
  let anchor = "bottom";
  if (W >= 2 * (w + SIDE_GAP)) anchor = now === "left" && x + SIDE_GAP + w <= W ? "left" : now === "right" && x - SIDE_GAP - w >= 0 ? "right" : x < W / 2 ? "left" : "right";
  p.options.anchor = anchor; p.options.offset = anchor === "bottom" ? ABOVE_GAP : SIDE_GAP;
  p.setLngLat(toLL(track.x, track.y));
}

// Досьє високе (3D-модель + дані): якщо ціль надто близько до краю, зсуваємо карту, щоб вікно не обрізалось краєм екрана.
function ensureFits(p, track) {
  if (S.popup !== p) return;
  const el = p.getElement(), box = S.map.getContainer();
  const W = box.clientWidth, H = box.clientHeight, side = p.options.anchor !== "bottom", w = cardWidth(p);
  const h = el.offsetHeight + (side ? 16 : 34), half = el.offsetWidth / 2 + 12;
  if (h + (side ? 0 : 20) > H) return;   // карта замала для такого вікна: нічого не вдієш
  const pt = S.map.project(toLL(track.x, track.y)), clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const dx = !side ? clamp(pt.x, half, W - half) : p.options.anchor === "left" ? clamp(pt.x, 8, W - SIDE_GAP - w - 8) : clamp(pt.x, SIDE_GAP + w + 8, W - 8);
  const dy = side ? clamp(pt.y, h / 2, H - h / 2) : clamp(pt.y, h + 20, H - 40);
  if (Math.abs(dx - pt.x) < 2 && Math.abs(dy - pt.y) < 2) return;
  S.map.easeTo({ center: toLL(track.x, track.y), offset: [dx - W / 2, dy - H / 2], duration: 450 });
}

export function updateDossier() {
  if (S.replay) {   // у записі досьє немає: бракує живих даних (тип, похибка), а вигадувати їх не будемо
    if (S.popup) { const p = S.popup; S.popup = null; stopViewer(); p.remove(); }
    return;
  }
  const track = S.state && S.state.tracks.find(tt => tt.id === S.selected);
  if (!track || !S.map) {
    if (S.popup) { const p = S.popup; S.popup = null; stopViewer(); p.remove(); }
    return;
  }
  if (!S.popup) {
    const el = document.createElement("div");
    el.innerHTML = '<div class="dhead"></div><div class="viewer"><div class="vcap"></div></div><div class="dbody"></div>';
    const p = new maplibregl.Popup({ closeButton: true, closeOnClick: false, anchor: "bottom", offset: 20, maxWidth: "300px", className: "dossier" });
    p._head = el.querySelector(".dhead"); p._view = el.querySelector(".viewer"); p._cap = el.querySelector(".vcap"); p._body = el.querySelector(".dbody");
    p.on("close", () => {
      S.map.off("move", placeToasts);
      if (S.popup === p) { S.popup = null; stopViewer(); S.selected = null; refreshSelection(); }
      placeToasts();
    });
    S.popup = p;
    p.setLngLat(toLL(track.x, track.y)).setDOMContent(el).addTo(S.map);
    fillDossier(p, track);
    placeCard(p, track);
    S.map.on("move", placeToasts);   // після addTo: спершу MapLibre пересуває картку, потім ми обходимо її
    placeToasts();
    requestAnimationFrame(() => ensureFits(p, track));
    return;
  }
  fillDossier(S.popup, track);
  placeCard(S.popup, track);
  placeToasts();
}

// Спливні тривоги не мають закривати досьє. Картка їде за ціллю будь-куди, тому сталого «вільного» кута нема:
// якщо у звичному (праворуч угорі) вони зачіпають картку, переходять туди, де збоку від неї більше місця, і вужчають.
const TOAST_GAP = 12, TOAST_MIN = 160;
function placeToasts() {
  const box = document.getElementById("toast"), card = S.popup && S.popup.getElement()?.querySelector(".maplibregl-popup-content");
  box.style.left = box.style.right = box.style.maxWidth = "";
  if (!card || !box.childElementCount) return;
  const c = card.getBoundingClientRect(), b = box.getBoundingClientRect();
  if (b.right <= c.left || b.left >= c.right || b.bottom <= c.top || b.top >= c.bottom) return;
  const area = box.parentElement.getBoundingClientRect(), left = c.left - area.left, right = area.right - c.right;
  if (left > right) { box.style.left = TOAST_GAP + "px"; box.style.right = "auto"; }
  box.style.maxWidth = Math.max(TOAST_MIN, Math.max(left, right) - 2 * TOAST_GAP) + "px";
}

function refreshSelection() {
  pushData();
  document.querySelectorAll("#tbody tr").forEach(tr => tr.classList.toggle("sel", +tr.dataset.id === S.selected));
}
export function select() { refreshSelection(); updateDossier(); }

// Слово за словом — читається як «AI зараз думає», а не як статичний блок тексту, що просто зʼявився.
export async function revealAnswer(el, text) {
  const words = text.split(" ");
  let acc = "";
  for (const w of words) {
    acc += (acc ? " " : "") + w;
    el.innerHTML = mdLite(acc) + '<span class="caret"></span>';
    document.getElementById("ai-log").scrollTop = 1e9;
    await new Promise(r => setTimeout(r, 16));
  }
  el.innerHTML = mdLite(text);
}

// Тривоги одного рівня не стовпчиком, а одним рядком: остання ціль і скільки ще. Звук і список тривог від цього не залежать
const MAX_TOASTS = 3;
export function toast(a) {
  const box = document.getElementById("toast"), alarm = !a.text && a.ts !== undefined;   // справжня тривога сервера, не повідомлення про помилку
  let el = alarm ? box.querySelector(`.toast.${a.level}[data-alarm]`) : null;
  const count = el ? Number(el.dataset.alarm) + 1 : 1;
  if (el) clearTimeout(Number(el.dataset.timer));
  else { el = document.createElement("div"); el.className = "toast " + a.level; box.appendChild(el); }
  if (alarm) el.dataset.alarm = String(count);
  el.textContent = (a.text || (a.level === "CRITICAL" ? t("toast.critical", { id: a.track_id, zone: serverText(a.zone) }) : t("toast.warning", { id: a.track_id, zone: serverText(a.zone) })))
    + (count > 1 ? " " + t("toast.more", { n: count - 1 }) : "");
  while (box.childElementCount > MAX_TOASTS) (box.querySelector(".toast:not([data-alarm])") || box.firstElementChild).remove();   // тривоги витісняються останніми
  placeToasts();
  el.dataset.timer = String(setTimeout(() => el.remove(), 6000));
}
