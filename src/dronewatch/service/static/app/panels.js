// ---------- кадр стану з сервера: шапка, таблиця треків, тривоги, список датчиків ----------
import { LOCALE, serverText, t } from "./i18n.js";
import { KIND_TEXT, LEVEL_TEXT, LOST_TEXT, PANEL, S, SENSOR_TEXT, SIDE, altText, altWarning, can, esc, evidenceText, paint, pressed, radarHint, trails } from "./core.js";
import { select, toast, updateDossier } from "./dossier.js";
import { realInfoHtml, reloadConfig, sensorSpec, typeInfo } from "./editor.js";
import { isSector, pushData, shortName, toLL } from "./map.js";
import { sendToMain } from "./layout.js";
import { soundCheck } from "./sound.js";
import { startReplay } from "./replay.js";
import { stopViewer } from "./viewer3d.js";

const OVERLOAD_MS = 10000;
const recent = { events: 0, tracks: 0, bearings: 0 };

// Кожен приріст лічильників бачимо десять секунд, навіть якщо нових кадрів немає.
function updateLosses(events, tracks, bearings) {
  recent.events += events;
  recent.tracks += tracks;
  recent.bearings += bearings;
  const cuts = [];
  if (recent.events) cuts.push(t("head.overload_events", { n: recent.events }));
  if (recent.tracks) cuts.push(t("head.overload_tracks", { n: recent.tracks }));
  if (recent.bearings) cuts.push(t("head.overload_bearings", { n: recent.bearings }));
  const ov = document.getElementById("overload");
  ov.hidden = !cuts.length;
  ov.textContent = cuts.length ? t("head.overload", { cuts: cuts.join(", ") }) : "";
}

export function render(msg) {
  const previous = S.liveMsg;
  S.liveMsg = msg;
  if (!S.replay) S.state = msg;   // під час відтворення карта показує запис, а тривоги, тости й звук лишаються живими
  document.getElementById("s-tracks").textContent = msg.tracks.filter(trk => !trk.coasting).length;
  document.getElementById("s-tent").textContent = msg.tentative;
  document.getElementById("s-enemy").textContent = msg.tracks.filter(trk => trk.side === "enemy" && !trk.coasting).length;
  document.getElementById("s-ev").textContent = msg.stats.events_in;
  document.getElementById("s-t").textContent = msg.t.toFixed(0);
  const cal = document.getElementById("calib");
  cal.textContent = msg.calibration.done ? t("calib.done", { note: serverText(msg.calibration.note) }) : t("calib.none");
  cal.className = "chip " + (msg.calibration.done ? "live" : "off");

  const mq = document.getElementById("mqtt");
  mq.hidden = !msg.mqtt;
  if (msg.mqtt) {
    const idle = msg.mqtt.connected && msg.mqtt.idle_s > 10;   // зʼєднання є, а подій немає: типовий симптом хибної ACL брокера
    mq.textContent = "MQTT " + msg.mqtt.host + (msg.mqtt.tls ? " · TLS" : t("mqtt.plain")) + (!msg.mqtt.connected ? t("mqtt.down") : idle ? t("mqtt.idle", { n: Math.round(msg.mqtt.idle_s) }) : "");
    mq.className = "chip " + (msg.mqtt.connected && !idle ? "live" : "off");
  }

  if (!S.replay && S.cfg && msg.layout_rev !== undefined && msg.layout_rev !== S.cfg.layout_rev && !S.drag && !S.reloading) {   // розстановку змінили деінде (інша вкладка)
    S.reloading = true;
    reloadConfig().finally(() => { S.reloading = false; });
  }
  renderSensors(msg.sensors || []);
  if (msg.terrain_error !== undefined) {   // кадри відтворення цього поля не мають: банер лишається за живим станом
    const tw = document.getElementById("terrain-warn");
    tw.hidden = !msg.terrain_error;
    tw.textContent = msg.terrain_error ? t("terrain.banner", { reason: serverText(msg.terrain_error) }) : "";
  }
  const st = msg.stats;
  const dn = document.getElementById("denied");
  dn.hidden = !st.events_unauthorized;   // події без ключа: або хибно налаштований датчик, або чужий намагається підкинути дані
  if (st.events_unauthorized) dn.textContent = t("head.denied", { n: st.events_unauthorized });
  if (previous !== msg) {   // повторне малювання після перегляду запису не є новим кадром
    const before = previous?.stats ?? st;
    const events = Math.max(0, st.events_dropped - before.events_dropped);
    const tracks = Math.max(0, st.tracks_capped - before.tracks_capped);
    const bearings = Math.max(0, st.bearings_truncated - before.bearings_truncated);
    if (events || tracks || bearings) {
      updateLosses(events, tracks, bearings);
      setTimeout(() => updateLosses(-events, -tracks, -bearings), OVERLOAD_MS);
    }
  }

  const ids = new Set(msg.tracks.map(trk => trk.id));
  if (!S.replay) msg.tracks.forEach(trk => {
    const tr = trails.get(trk.id) || []; tr.push([trk.x, trk.y]); if (tr.length > 60) tr.shift(); trails.set(trk.id, tr);
  });
  if (!S.replay) [...trails.keys()].forEach(id => { if (!ids.has(id)) trails.delete(id); });

  const rows = msg.tracks.filter(trk => !trk.coasting).sort((a, b) => ({ CRITICAL: 2, WARNING: 1, NONE: 0 }[b.level] - { CRITICAL: 2, WARNING: 1, NONE: 0 }[a.level]) || a.id - b.id);
  const tbodyHtml = rows.map(tr =>
    `<tr data-id="${tr.id}" class="${tr.id === S.selected ? "sel" : ""}"><td>#${tr.id}</td>` +
    `<td class="l"><i class="sd" data-bg="${(SIDE[tr.side] || SIDE.unknown).color}"></i>${esc(tr.model_name ? shortName(tr) : "—")}${tr.diving ? ' <b class="t-crit">⬇</b>' : ""}</td>` +
    `<td class="${tr.level}${tr.side === "friend" ? " dim" : ""}"${tr.side === "friend" ? ` title="${esc(t("track.friend_tip"))}"` : ""}>${LEVEL_TEXT[tr.level]}</td><td>${tr.speed}</td><td${tr.alt_known === false ? ` title="${esc(t("track.alt_tip"))}"` : altWarning(tr) ? ` title="${esc(altWarning(tr))}"` : ""}>${altText(tr)}</td></tr>`).join("");
  const body = document.getElementById("tbody");
  if (!S.replay && tbodyHtml !== lastTbody && !pressed(body)) { lastTbody = tbodyHtml; body.innerHTML = tbodyHtml; paint(body); }   // не чіпаємо DOM, коли нічого не змінилось

  const box = document.getElementById("alerts");
  const counter = document.getElementById("alerts-new");
  const unreviewed = msg.alerts.filter(a => a.status === "new").length;
  counter.hidden = !unreviewed; counter.textContent = unreviewed ? t("alerts.unreviewed", { n: unreviewed }) + (msg.alerts_hidden ? " " + t("alerts.hidden", { n: msg.alerts_hidden }) : "") : "";
  if (msg.alerts.length) {
    const live = new Map(msg.tracks.map(track => [track.id, track]));
    const states = new Map(msg.alerts.map(a => [a, friendState(a, live)]));
    const rank = a => a.status === "new" && states.get(a) === "last" ? 2 : urgency(a);
    const ordered = msg.alerts.map((a, i) => [a, i]).sort((x, y) => rank(x[0]) - rank(y[0]) || x[1] - y[1]).map(x => x[0]);
    const ours = ordered.filter(a => states.get(a) === "sure"), others = ordered.filter(a => states.get(a) !== "sure");
    for (const id of doubted) if (!msg.alerts.some(a => a.id === id)) doubted.delete(id);
    const undecided = ours.filter(a => a.status === "new").length;
    const alertsHtml = others.map(a => cardHtml(msg, a, live)).join("") + (ours.length
      ? `<button type="button" class="friends" title="${esc(t("alerts.friends_tip"))}">${esc(t("alerts.friends", { n: ours.length }))}${undecided ? ` <b>${esc(t("alerts.unreviewed", { n: undecided }))}</b>` : ""}</button>` +
        `<div class="friends-list">${ours.map(a => cardHtml(msg, a, live)).join("")}</div>` : "");
    if (alertsHtml !== lastAlerts && !pressed(box)) { lastAlerts = alertsHtml; rebuildAlerts(box, alertsHtml); }   // чернетка коментаря не входить у HTML: набір тексту не перебудовує список
    const current = new Set();
    [...msg.alerts].reverse().forEach(a => {   // від старих до нових: у згрупованому вікні лишається найновіша
      const k = a.ts + ":" + a.track_id + ":" + a.level; current.add(k);
      if (!seenAlerts.has(k) && !firstMsg && !a.restored && !a.quiet) toast(a);
    });
    seenAlerts = current;   // памʼятаємо лише тривоги, що ще в списку: множина не росте безмежно
  } else if (lastAlerts !== "" && !pressed(box)) { lastAlerts = ""; seenAlerts = new Set(); box.innerHTML = `<div class="empty">${esc(t("alerts.empty"))}</div>`; }
  renderLost(msg);
  if (!PANEL) soundCheck(msg, firstMsg);   // звук лише в головному вікні, інакше сигнал лунав би двічі
  firstMsg = false;
  document.getElementById("truth-row").hidden = !(S.cfg && S.cfg.demo && msg.truth);
  if (S.replay || PANEL) return;
  pushData();
  updateDossier();
}

// Втрачені цілі: рядок у вкладці «Треки» (клік наводить карту на зону пошуку) і тост про нову втрату (не про «своїх»)
let seenLost = new Set(), lostHtml = "";
function renderLost(msg) {
  const list = msg.lost || [], box = document.getElementById("lost-box");
  const rowsBox = document.getElementById("lost-list");
  if (!pressed(rowsBox)) box.hidden = !list.length;
  const html = list.map(r => `<div class="lost-row" data-id="${r.id}" title="${esc(t("lost.row_tip"))}"><span><b>#${r.id}</b> ${esc(serverText(r.model_name) || t("lost.target"))} · ${esc(t("lost.ago", { n: Math.round(r.age) }))}</span>` +
    `<span class="why">${esc(LOST_TEXT[r.reason] || t("lost.generic"))}</span></div>`).join("");
  if (html !== lostHtml && !pressed(rowsBox)) { lostHtml = html; rowsBox.innerHTML = html; }
  const now = new Set(list.map(r => r.id));
  if (!firstMsg && !PANEL) list.forEach(r => { if (!seenLost.has(r.id) && r.side !== "friend") toast({ level: "WARNING", text: t("toast.lost", { id: r.id, why: LOST_TEXT[r.reason] || "" }) }); });
  seenLost = now;
}
document.getElementById("lost-list").addEventListener("click", e => {
  const row = e.target.closest(".lost-row"); if (!row || PANEL || !S.map) return;
  const r = ((S.state && S.state.lost) || []).find(x => x.id === +row.dataset.id);
  if (r) S.map.easeTo({ center: toLL(r.search.fx, r.search.fy), duration: 600 });
});

// Після відтворення таблиця цілей має перемалюватись, навіть якщо живий кадр не змінився
export function invalidateTable() { lastTbody = null; }

// Картка: два рядки тексту й рядок рішення. Коментар, докази й повтор відкриває «⋯» або клік по картці.
// Докази лише одного типу датчика видно завжди: рішення за одним радаром ризиковане, це треба знати до кліку.
function cardHtml(msg, a, live) {
  const hint = a.restored ? null : radarHint(live.get(a.track_id));
  const weak = new Set(a.sensors).size < 2;
  return `<div class="alert ${a.level}${a.side === "friend" ? " friend" : ""}${a.status !== "new" ? " reviewed" : ""}" data-track="${a.track_id}"${a.restored ? " data-old" : ""} title="${esc(t("alert.show"))}">` +
    `<span class="top"><span class="lvl">${esc(a.level === "CRITICAL" ? t("alert.critical") : t("alert.warning"))}</span> <span class="id">#${a.track_id}</span>${alertTag(msg, a)}</span>` +
    `<span class="meta line"><span>${esc(serverText(a.zone))} · ${a.speed} ${t("unit.ms")}</span><span>${whenText(a.ts)}</span></span>` +
    (hint ? `<span class="meta">${esc(t("radar_hint.label"))} · ${esc(hint)}</span>` : "") +
    `<span class="meta evidence${weak ? " weak" : ""}">${esc(evidenceText(a.sensors, a.model))}</span>` +
    reviewHtml(a) + (a.id ? `<button type="button" class="rpbtn" data-replay="${a.id}" title="${esc(t("alert.replay_tip"))}">${esc(t("alert.replay"))}</button>` : "") + `</div>`;
}
// Згортаємо лише тих, кого жива ціль ПРОСТО ЗАРАЗ підтверджує «своїми». Накопичені голоси RF (side) і журнал змін (rf_change)
// відстають, тож потрібна ще й свіжа згода (rf_current). Зник трек, застарів RF чи картка з минулого сеансу: підтвердження нема, картку видно.
const againstFriend = (a, track) => track.side !== "friend" || !!track.identity_conflict || track.model !== a.model ||
  !!(track.rf_change && track.rf_change.current !== track.model) || (track.rf_current != null && track.rf_current !== track.model);
const doubted = new Set();   // тривоги «своїх», яким жива ціль хоч раз суперечила: після зникнення треку вони лишаються серед загроз
function friendState(a, live) {   // "sure": можна згорнути; "last": востаннє був «своїм», підтвердження нема; "": звичайна тривога
  if (a.side !== "friend") return "";
  const track = a.restored ? null : live.get(a.track_id);
  if (track && againstFriend(a, track)) doubted.add(a.id);
  if (doubted.has(a.id)) return "";
  return a.status !== "new" || (track && track.rf_stale === false && track.rf_current === track.model) ? "sure" : "last";
}
let openCard = null, friendsOpen = false;   // що розгорнуто: не входить у HTML, тож переживає перебудову списку
function applyOpen(box) {
  for (const card of box.querySelectorAll(".alert")) {
    const more = card.querySelector("[data-more]"), open = !!more && +more.dataset.more === openCard;
    card.classList.toggle("open", open);
    if (more) more.setAttribute("aria-expanded", String(open));
  }
  const fold = box.querySelector(".friends");
  if (fold) { fold.setAttribute("aria-expanded", String(friendsOpen)); fold.nextElementSibling.hidden = !friendsOpen; }
}

// Рішення оператора по тривозі. Усе від користувача (автор, коментар) іде через esc.
let seenAlerts = new Set(), firstMsg = true, lastTbody = null, lastAlerts = null;
const urgency = a => a.status !== "new" ? 3 : a.level === "CRITICAL" ? 0 : 1;   // нерозглянута загроза завжди зверху
function whenText(ts) {   // нерозглянута тривога може бути вчорашня: тоді самого часу мало
  const at = new Date(ts * 1000), day = at.toLocaleDateString(LOCALE);
  return (day === new Date().toLocaleDateString(LOCALE) ? "" : day + " ") + at.toLocaleTimeString(LOCALE);
}
const REVIEW_TEXT = { confirmed: t("review.confirmed"), dismissed: t("review.dismissed") };
const noteDraft = {};   // id тривоги -> незавершений коментар (переживає перебудову DOM між сканами)
function reviewHtml(a) {
  const done = a.status !== "new";
  const tip = done ? `${REVIEW_TEXT[a.status]} · ${esc(a.reviewed_by || "")} · ${new Date(a.reviewed_at * 1000).toLocaleString(LOCALE)}${a.review_note ? " · " + esc(a.review_note) : ""}` : "";
  const state = done ? `<span class="st" title="${tip}">${a.status === "confirmed" ? "✓" : "✕"} ${REVIEW_TEXT[a.status]}</span>` : "";
  const more = a.id ? `<button type="button" class="more" data-more="${a.id}" title="${esc(t("alert.more"))}" aria-label="${esc(t("alert.more"))}">⋯</button>` : "";
  if (!can("operator")) return `<span class="rv" data-id="${a.id}">${state}${more}</span>`;
  return `<span class="rv" data-id="${a.id}">` + state +
    `<button type="button" data-review="confirmed" class="${a.status === "confirmed" ? "on" : ""}">${esc(t("alert.confirm"))}</button>` +
    `<button type="button" data-review="dismissed" class="${a.status === "dismissed" ? "on" : ""}">${esc(t("alert.dismiss"))}</button>` + more +
    `<input type="text" maxlength="500" placeholder="${esc(t("alert.note"))}" data-note></span>`;
}
// Перебудова списку не повинна красти фокус у оператора, який пише коментар: зберігаємо поле й виділення, потім повертаємо
function rebuildAlerts(box, html) {
  const act = document.activeElement;
  const keep = act && act.matches && act.matches("input[data-note]") && box.contains(act)
    ? { id: act.closest(".rv").dataset.id, s: act.selectionStart, e: act.selectionEnd } : null;
  box.innerHTML = html;
  paint(box);
  applyOpen(box);
  box.querySelectorAll("input[data-note]").forEach(i => { const v = noteDraft[i.closest(".rv").dataset.id]; if (v) i.value = v; });
  if (keep) {
    const i = box.querySelector(`.rv[data-id="${keep.id}"] input[data-note]`);
    if (i) { i.focus(); i.setSelectionRange(keep.s, keep.e); }
  }
}
async function sendReview(id, status, note = noteDraft[id] || null) {   // true: сервер записав
  try {
    const r = await fetch(`/api/incidents/${id}/review`, { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ status, note }) });
    if (r.status === 403) { toast({ level: "WARNING", text: t("alert.forbidden") }); return false; }
    if (!r.ok) throw new Error("HTTP " + r.status);
    delete noteDraft[id];   // новий стан прийде з наступним скан-повідомленням
    if (document.activeElement && document.activeElement.matches("input[data-note]")) document.activeElement.blur();   // інакше картка не перебудується
    return true;
  } catch (err) { toast({ level: "WARNING", text: t("alert.save_failed", { reason: err.message }) }); return false; }
}

// «Скасувати»: рішення вже на сервері, скасування записує поверх нього попереднє (обидва лишаються в історії й журналі дій).
const UNDO_MS = 10000;
let undo = null, undoTimer = 0, offers = 0;
function offerUndo(next) {
  clearTimeout(undoTimer);
  undo = next;
  const bar = document.getElementById("undo");
  bar.hidden = !undo;
  bar.dataset.offer = ++offers;   // натиск належить тій пропозиції, на якій почався (pressKey у core.js)
  bar.querySelector("button").blur();   // пробіл спрацьовує на відпусканні: без фокуса він не скасує вже іншу тривогу
  if (!undo) return;
  bar.querySelector("span").textContent = t("review.done", { id: undo.track, what: REVIEW_TEXT[undo.status] });
  undoTimer = setTimeout(() => offerUndo(null), UNDO_MS);
}
async function decide(id, status) {
  const before = S.liveMsg && S.liveMsg.alerts.find(a => a.id === id), draft = noteDraft[id];
  if (!await sendReview(id, status) || !before) return;
  offerUndo({ id, status, track: before.track_id, was: before.status, wasNote: before.review_note || null, draft });
}
document.querySelector("#undo button").addEventListener("click", async () => {
  const last = undo; if (!last) return;
  if (!await sendReview(last.id, last.was, last.wasNote)) return;   // не записалось: кнопка лишається
  if (last.draft) {   // набраний коментар повертаємо в поле
    noteDraft[last.id] = last.draft;
    const field = document.querySelector(`#alerts .rv[data-id="${last.id}"] input[data-note]`); if (field) field.value = last.draft;
  }
  if (undo === last) offerUndo(null);
});
document.getElementById("alerts").addEventListener("input", e => {
  const inp = e.target.closest("input[data-note]"); if (inp) noteDraft[inp.closest(".rv").dataset.id] = inp.value;
});
document.getElementById("alerts").addEventListener("click", e => {
  if (e.target.closest(".friends")) { friendsOpen = !friendsOpen; applyOpen(e.currentTarget); return; }
  const more = e.target.closest("button[data-more]");
  if (more) { openCard = openCard === +more.dataset.more ? null : +more.dataset.more; applyOpen(e.currentTarget); return; }
  const btn = e.target.closest("button[data-review]");
  if (btn) {
    if (e.detail > 1) return;   // подвійний клік: після першого під курсором уже наступна тривога
    decide(+btn.closest(".rv").dataset.id, btn.dataset.review);
    return;
  }
  const card = e.target.closest(".alert"), own = card && card.querySelector("[data-more]");
  if (own && !e.target.closest(".rv, .rpbtn")) { openCard = +own.dataset.more; applyOpen(e.currentTarget); }
});

// Тип цілі в тривозі: беремо з поточного треку (тривога зберігає лише швидкість і зону)
function alertTag(msg, a) {
  const track = a.model_name ? a : a.restored ? null : msg.tracks.find(tt => tt.id === a.track_id);
  if (!track || !track.model_name) return "";
  const side = SIDE[track.side] || SIDE.unknown;
  return ` <span class="tag" data-fg="${side.color}">${esc(shortName(track))} · ${esc(side.label)}</span>`;
}

// Датчик із вузьким вертикальним променем (менше 180°): для нього є сенс задавати нахил
function beamOf(id) {
  const c = S.cfg && S.cfg.sensors.find(x => x.id === id);
  return c && c.vfov_deg != null && c.vfov_deg < 180 ? c : null;
}

function specOf(s) {   // «· 1500 м · сектор 120°»: що датчик бачить
  const c = S.cfg && S.cfg.sensors.find(x => x.id === s.id);
  return c ? " · " + c.max_range + " " + t("unit.m") + (isSector(c) ? t("sensor.sector", { n: c.fov_deg }) : "") : "";
}

const accuracyText = (kind, sg) => (kind === "radar" ? t("spec.accuracy_radar", { r: sg[0], a: sg[1], e: sg[2] }) : t("spec.accuracy_bearing", { a: sg[0] }));
export const openSensors = new Set();   // датчики, чий опис розгорнуто в списку

// Що це за датчик і що він вміє: з його власних даних (працює і в бойовому режимі), плюс реальна модель, якщо це вона
function ownSpecHtml(c) {
  const type = typeInfo(c.type);
  const view = (isSector(c) ? t("spec.sector_heading", { fov: c.fov_deg, deg: Math.round(c.heading_deg) }) : t("spec.all_round")) +
    (c.vfov_deg != null && c.vfov_deg < 180 ? t("spec.vbeam", { v: c.vfov_deg, tilt: c.tilt_deg || 0 }) : "");
  const gives = c.kind === "radar" ? t("spec.gives_radar_target") : t("spec.gives_bearing_target");
  return esc(t("spec.own", { range: c.max_range, view, pd: Math.round((c.pd || 0) * 100), acc: accuracyText(c.kind, c.sigma || []), gives })) +
    (type && type.real ? realInfoHtml(type) : "");
}

export function renderCatalog() {
  const item = type => `<details${S.cfg.editable ? ` draggable="true" data-type="${esc(type.id)}" title="${esc(t("catalog.drag"))}"` : ""}><summary>${esc(serverText(type.name))}<span>${type.max_range} ${t("unit.m")}${type.fov_deg < 360 ? " · " + type.fov_deg + "°" : ""}</span></summary>` +
    `<div class="sp">${esc(sensorSpec(type))}</div>${realInfoHtml(type)}</details>`;
  const types = S.cfg.sensor_types || [], generic = types.filter(x => !x.real), real = types.filter(x => x.real);
  document.getElementById("catalog-body").innerHTML =
    (S.cfg.editable ? "" : `<div class="sp">${esc(S.cfg.demo ? t("catalog.need_admin") : t("catalog.locked"))}</div>`) +   // у демо причина інша: бракує ролі
    `<div class="grp">${esc(t("catalog.generic"))}</div>` + generic.map(item).join("") +
    (real.length ? `<div class="grp">${esc(t("catalog.real"))}</div>` + real.map(item).join("") : "");
}

export function renderSensors(list) {
  if (document.activeElement && document.activeElement.matches && document.activeElement.matches("input[data-h], input[data-tilt]")) return;   // не перемальовуємо, поки вводять висоту
  const kindName = s => { const c = S.cfg && S.cfg.sensors.find(x => x.id === s.id), type = c && typeInfo(c.type); return type ? serverText(type.name) : (KIND_TEXT[s.label] || s.label); };
  const sensorBox = document.getElementById("sensors");
  if (!pressed(sensorBox)) sensorBox.innerHTML = list.map(s =>
    `<div class="sensor ${s.state}" data-id="${esc(s.id)}"><i></i><span>${esc(s.id)} <span class="st">${esc(kindName(s))}${esc(specOf(s))}</span></span>` +
    `<span class="st">${SENSOR_TEXT[s.state]}${s.state === "LOST" && s.age_s != null ? " · " + Math.round(s.age_s) + " " + t("unit.s") : ""}</span>` +
    (S.editing ? `<label class="sensor-h" title="${esc(t("sensor.height_tip"))}">↑<input type="number" min="0" max="300" step="1" data-h="${esc(s.id)}" value="${esc(String(((S.cfg && S.cfg.sensors.find(x => x.id === s.id)) || {}).height || 0))}" aria-label="${esc(t("sensor.height_aria", { id: s.id }))}"> ${t("unit.m")}</label>` : "") +
    (S.editing && beamOf(s.id) ? `<label class="sensor-h" title="${esc(t("sensor.tilt_tip", { v: beamOf(s.id).vfov_deg }))}">∠<input type="number" min="-45" max="90" step="1" data-tilt="${esc(s.id)}" value="${esc(String(beamOf(s.id).tilt_deg || 0))}" aria-label="${esc(t("sensor.tilt_aria", { id: s.id }))}">°</label>` : "") +
    (S.editing ? `<button class="del" type="button" data-del="${esc(s.id)}" title="${esc(t("sensor.remove"))}" aria-label="${esc(t("sensor.remove_aria", { id: s.id }))}">×</button>` : "") + `</div>` +
    (openSensors.has(s.id) ? `<div class="sensor-spec">${(() => { const c = S.cfg && S.cfg.sensors.find(x => x.id === s.id); return c ? ownSpecHtml(c) : ""; })()}</div>` : "")).join("");
  const lost = list.filter(s => s.state === "LOST"), ok = list.filter(s => s.state === "OK").length;
  document.getElementById("tab-sensors").classList.toggle("warn", lost.length > 0);   // втрачений датчик видно, навіть коли відкрита інша вкладка
  const badge = document.getElementById("sens");
  badge.textContent = t("head.sensors", { ok, all: list.length });
  badge.className = "chip " + (lost.length ? "off" : ok === list.length ? "live" : "");
  // радара нема взагалі (не відмовив, а не стоїть): попередження постійне. Про відмову радара каже банер нижче
  document.getElementById("noradar").hidden = !list.length || list.some(s => s.label === "radar");
  const banner = document.getElementById("degraded");
  banner.hidden = !lost.length;
  if (lost.length) {
    const radarLost = lost.some(s => s.label === "radar");
    banner.textContent = t("degraded.text", { ids: lost.map(s => s.id).join(", ") }) + (radarLost ? t("degraded.radar") : ".");
  }
}

document.getElementById("tbody").addEventListener("click", e => {
  const tr = e.target.closest("tr"); if (!tr) return;
  const id = +tr.dataset.id;
  S.selected = S.selected === id ? null : id;   // повторний клік знімає виділення
  if (PANEL) { sendToMain({ select: S.selected }); invalidateTable(); return; }   // карти тут немає: наводить головне вікно
  const track = S.state && S.state.tracks.find(tt => tt.id === S.selected);
  if (track && S.map) S.map.easeTo({ center: toLL(track.x, track.y), duration: 600 });
  select();
});
document.getElementById("truth").addEventListener("change", pushData);

// Клік по тривозі наводить карту на ціль і відкриває її досьє
document.getElementById("alerts").addEventListener("click", e => {
  if (e.target.closest(".rv, .friends")) return;   // кнопки й коментар рішення не наводять карту на ціль
  const rp = e.target.closest("button[data-replay]");
  if (rp) { if (PANEL) sendToMain({ replay: +rp.dataset.replay }); else startReplay(+rp.dataset.replay); return; }
  if (PANEL) { const c = e.target.closest(".alert[data-track]"); if (c && !("old" in c.dataset)) sendToMain({ select: +c.dataset.track }); return; }
  const card = e.target.closest(".alert[data-track]"); if (!card || !S.map) return;
  const id = +card.dataset.track;
  if ("old" in card.dataset || !S.state || !S.state.tracks.some(tr => tr.id === id)) { toast({ level: "WARNING", track_id: id, zone: t("alert.gone") }); return; }
  if (S.popup) { const p = S.popup; S.popup = null; stopViewer(); p.remove(); }   // нове досьє відкриється біля цілі й карта зсунеться до неї
  S.selected = id;
  select();
});
