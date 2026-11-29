// ---------- мова дашборда: EN, FR, UK. Переклад лише в браузері: сервер один на всіх, а мови в людей різні ----------
// Порядок вибору: збережений перемикачем вибір, далі мова браузера, інакше англійська. Зміна мови перезавантажує сторінку,
// тож напівперекладених шматків не буває, а підписи можна обчислювати один раз при завантаженні модулів.
import { EN } from "./lang_en.js";
import { FR } from "./lang_fr.js";
import { UK } from "./lang_uk.js";

const DICT = { en: EN, fr: FR, uk: UK };
const KEY = "dw-lang";

function detect() {
  try { const saved = localStorage.getItem(KEY); if (saved in DICT) return saved; } catch (err) { /* без сховища: мова браузера */ }
  for (const tag of navigator.languages || [navigator.language || ""]) {
    const code = String(tag).slice(0, 2).toLowerCase();
    if (Object.hasOwn(DICT, code)) return code;
  }
  return "en";
}

export const LANG = detect();
export const LOCALE = { en: "en-GB", fr: "fr-FR", uk: "uk-UA" }[LANG];   // дати й час

export function t(key, params) {
  const text = DICT[LANG].ui[key] ?? EN.ui[key] ?? key;
  return params ? text.replace(/\{(\w+)\}/g, (hole, name) => (name in params ? String(params[name]) : hole)) : text;
}

// Тексти, які присилає сервер, він формує українською (і так записує в базу). Тут вони перекладаються лише для показу:
// спершу за точним оригіналом (каталоги датчиків і дронів), далі за шаблоном (назви зон, помилки зі змінною частиною).
// Незнайомий текст (наприклад, власна назва зони з конфігу) лишається як є.
const SERVER_PATTERN = (re, key) => [re, key];
const PATTERNS = [
  SERVER_PATTERN(/^Буферна зона(?<rest>(?: .*)?)$/, "zone.buffer"),
  SERVER_PATTERN(/^Критична зона(?<rest>(?: .*)?)$/, "zone.critical"),
  SERVER_PATTERN(/^точка \(0, 0\) поза файлом рельєфу$/, "terrain.origin_outside"),
  SERVER_PATTERN(/^датчик (?<id>.+) поза файлом рельєфу$/, "terrain.sensor_outside"),
  SERVER_PATTERN(/^розстановка датчиків доступна лише в демо-режимі.*$/, "layout.demo_only"),
  SERVER_PATTERN(/^невідомий тип датчика: оберіть із (?<list>.+)$/, "layout.unknown_type"),
  SERVER_PATTERN(/^id датчиків мають бути унікальними$/, "layout.unique_ids"),
  SERVER_PATTERN(/^потрібен щонайменше один радар або два пеленгові датчики.*$/, "layout.need_radar"),
];

export function serverText(text) {
  if (LANG === "uk" || typeof text !== "string" || !text) return text;
  if (Object.hasOwn(DICT[LANG].server, text)) return DICT[LANG].server[text];
  for (const [re, key] of PATTERNS) {
    const found = re.exec(text);
    if (found) return t(key, found.groups);
  }
  return text;
}

// Миттєвий перегляд зон у редакторі називає їх так само, як сервер: далі вони перекладаються тим самим serverText
export const serverZoneName = (level, id) => SERVER_PATTERN((level === "WARNING" ? "Буферна зона " : "Критична зона ") + id)[0];

const ATTRIBUTES = { "data-i18n-title": "title", "data-i18n-aria": "aria-label", "data-i18n-placeholder": "placeholder" };
function applyStatic(root) {
  root.querySelectorAll("[data-i18n]").forEach(el => { el.textContent = t(el.dataset.i18n); });
  for (const [data, attribute] of Object.entries(ATTRIBUTES)) {
    root.querySelectorAll(`[${data}]`).forEach(el => el.setAttribute(attribute, t(el.getAttribute(data))));
  }
}

function initSwitch() {
  const select = document.getElementById("lang");
  if (!select) return;
  select.value = LANG;
  select.addEventListener("change", () => {
    try { localStorage.setItem(KEY, select.value); } catch (err) { /* без сховища вибір не запамʼятається */ }
    location.reload();
  });
  // мову змінили в іншому вікні (наприклад, у головному, а це відкріплена панель): переходимо на неї теж
  addEventListener("storage", e => { if (e.key === KEY && e.newValue !== LANG) location.reload(); });
}

document.documentElement.lang = LANG;
applyStatic(document);
initSwitch();
