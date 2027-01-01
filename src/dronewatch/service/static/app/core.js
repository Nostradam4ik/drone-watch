// Спільне для всіх файлів дашборда: підписи, глобальний стан сторінки, екранування, запити до API.
// Файли — ES-модулі: залежності між ними явні (import/export), точка входу main.js.
import { t } from "./i18n.js";

export const COLORS = { NONE: "#33e6c2", WARNING: "#ffb020", CRITICAL: "#ff3b63" };
// Колір цілі = чия вона (приналежність), а зона загрози показана кільцем навколо: так два різні питання не зливаються в один колір.
export const SIDE = {
  enemy:   { color: "#ff3b63", label: t("side.enemy") },
  friend:  { color: "#33e6c2", label: t("side.friend") },
  unknown: { color: "#b9c6cf", label: t("side.unknown") },
};
export const LEVEL_TEXT = { NONE: "—", WARNING: t("level.warning"), CRITICAL: t("level.critical") };
export const KIND_TEXT = { radar: t("kind.radar"), rf: t("kind.rf"), acoustic: t("kind.acoustic") };

const radarClasses = {
  bird: t("radar_hint.bird"), drone: t("radar_hint.drone"), aircraft: t("radar_hint.aircraft"),
  vehicle: t("radar_hint.vehicle"), other: t("radar_hint.other"),
};

export function radarHint(track, details = false) {
  const hint = track?.radar_hint;
  if (!hint) return "";
  const classes = details ? hint.sources.map(s => s.sensor_id + " · " + radarClasses[s.class])
    : [...new Set(hint.sources.map(s => radarClasses[s.class]))];
  return classes.join(" / ") + (hint.conflict ? " · " + t("radar_hint.conflict") : "");
}

// Дві станції одного типу не є підтвердженням іншим типом датчика.
export function evidenceText(kinds, model) {
  const types = [...new Set(kinds)];
  const names = types.map(k => KIND_TEXT[k] || k).join(", ");
  if (types.length >= 2) return names + " · " + t("evidence.multiple");
  if (types[0] === "radar" && !model) return t("evidence.radar_only");
  return names || "—";
}
// Чому ціль могла зникнути (код від сервера): повний текст для списку й тосту, короткий для підпису на карті.
// Це припущення за останнім станом, а не знання: у тексті «імовірно», «можливо».
const byCode = (prefix, codes) => Object.fromEntries(codes.map(code => [code, t(`${prefix}.${code.toLowerCase()}`)]));
const LOSS_CODES = ["dive", "radar_silent", "sensor_down", "low", "edge", "unknown"];
export const LOST_TEXT = byCode("lost", LOSS_CODES);
export const LOST_SHORT = byCode("lost_short", LOSS_CODES);
export const SENSOR_TEXT = byCode("sensor_state", ["OK", "WAITING", "LOST"]);
export const sensorState = id => ((S.state && S.state.sensors || []).find(s => s.id === id) || {}).state;
// Спільний змінний стан сторінки. Модуль не може переприсвоїти чужу змінну, тож усе, що міняють з різних файлів, лежить тут:
// cfg (/api/config), state (останній кадр з сервера), selected (id цілі), map і popup (MapLibre), me (/api/me), а також
// стан редактора розстановки: editing, tool, drag, suppressClick, reloading.
// Відкріплене вікно (/panel/alerts, /panel/tracks): яка панель у ньому, або null в головному вікні
export const PANEL = /^\/panel\/(alerts|tracks)\/?$/.exec(location.pathname)?.[1] ?? null;
export const S = { cfg: null, state: null, selected: null, map: null, popup: null, me: null,
  editing: false, tool: null, drag: null, suppressClick: false, reloading: false,
  replay: null, liveMsg: null };   // replay: відтворення інциденту (replay.js); liveMsg: останній живий кадр, поки воно йде
export const trails = new Map();   // id цілі -> останні точки шлейфу
// Поки на елементі натиснуто, його вміст не перемальовуємо: вузол під курсором зник би разом із кліком, а на дотику клік
// шукає ціль уже після відпускання і влучив би в сусідню картку (підтвердив би чужу тривогу).
const HOLD_MS = 1000;   // стеля: затиснута кнопка не заморожує список
const CLICK_MS = 300;   // на дотику click приходить пізніше за pointerup
let pressedAt = null, pressedUntil = 0, releasedKey;
const downKeys = new Map();   // pointerId -> що було під цим вказівником, коли його головну кнопку натиснули
// Що саме під пальцем у живому списку: список, запис і кнопка. Таймер лише відкладає перемальовування, а клік миші чи
// пальця доходить тільки тоді, коли він влучив у те саме, на чому почався. Інакше (стеля минула, верстка зсунулась) гине.
function pressKey(el) {
  const list = el.closest && el.closest("#alerts, #tbody, #lost-list, #sensors, #undo");
  if (!list) return null;
  const row = el.closest(".alert, tr, .lost-row, .sensor, #undo"), button = el.closest("button, input");
  const id = row && [row.dataset.track, row.dataset.id, row.querySelector(".rv")?.dataset.id, row.dataset.offer];
  return JSON.stringify([list.id, id, button && [{ ...button.dataset }, button.classList.contains("friends")]]);
}
addEventListener("pointerdown", e => {
  pressedAt = e.target; pressedUntil = performance.now() + HOLD_MS;
  if (e.button === 0) downKeys.set(e.pointerId, pressKey(e.target)); else downKeys.delete(e.pointerId);
}, true);
addEventListener("pointerup", e => {
  pressedUntil = Math.min(pressedUntil, performance.now() + CLICK_MS);
  if (e.button === 0) { releasedKey = downKeys.get(e.pointerId); downKeys.delete(e.pointerId); }   // click іде одразу за цим pointerup
}, true);
addEventListener("pointercancel", e => { pressedUntil = 0; downKeys.delete(e.pointerId); }, true);   // почалась прокрутка: кліку не буде
addEventListener("click", e => {   // раніше за обробники: вони самі перемальовують після кліку
  pressedUntil = 0;
  const key = e.detail ? pressKey(e.target) : null;   // detail 0: клавіатура, там фокус уже на самій кнопці
  if (key !== null && key !== releasedKey) { e.stopPropagation(); e.preventDefault(); }
  if (e.detail) releasedKey = undefined;   // один натиск, один клік
}, true);
export const pressed = el => performance.now() < pressedUntil && el.contains(pressedAt);

// CSP (style-src 'self') забороняє атрибут style у розмітці. Колір, відомий лише з даних, кладемо в data-bg чи data-fg і
// фарбуємо через CSSOM одразу після вставки: paint(елемент, у який щойно поклали розмітку).
export function paint(root) {
  for (const el of root.querySelectorAll("[data-bg]")) el.style.background = el.dataset.bg;
  for (const el of root.querySelectorAll("[data-fg]")) el.style.color = el.dataset.fg;
}
// Роль користувача з /api/me. Лише для показу: сервер усе одно відхиляє заборонені запити (403), UI ховає недоступне.
export const ROLE_TEXT = { viewer: t("role.viewer"), operator: t("role.operator"), admin: t("role.admin") };
const ROLE_RANK = { viewer: 0, operator: 1, admin: 2 };
export const can = role => (ROLE_RANK[S.me && S.me.role] ?? -1) >= ROLE_RANK[role];

export function esc(s) { return String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }

// Відповідь AI — звичайний текст з markdown-розміткою (**жирний**, переноси рядків), а не HTML. Усе спершу
// екранується через esc(), і лише тоді controlled-регексом додаються свої ж безпечні теги — вхід моделі
// ніколи не потрапляє в розмітку як є.
// Висоту міряє лише радар: трек із самих пеленгів має умовні 60 м трекера, а не виміряні (alt_known від сервера)
const GROUND_TOLERANCE_M = 0.5;   // половина кроку індикації, менша за типовий шум радара
export const altWarning = trk => trk.alt_known !== false && trk.z < -GROUND_TOLERANCE_M
  ? t("track.alt_invalid", { n: -trk.z }) : "";
export const altText = trk => trk.alt_known === false ? "—" : altWarning(trk) ? "?" : String(Math.round(trk.z));
export function mdLite(s) { return esc(s).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/\n/g, "<br>"); }


// Усі запити до API йдуть сюди: 401 означає, що входу немає або сесія скінчилась, тож ведемо на форму входу
export class LoginRequired extends Error {}
export async function api(path) {
  const response = await fetch(path, { credentials: "same-origin" });
  if (response.status === 401) { location.replace("/login"); throw new LoginRequired(); }
  return response.json();
}

export async function apiPost(path, body) {
  const response = await fetch(path, { method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (response.status === 401) { location.replace("/login"); throw new LoginRequired(); }
  return response;
}
