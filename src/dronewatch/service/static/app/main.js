// ---------- старт сторінки, вихід, AI-асистент, WebSocket. Підключається останнім: start() кличе все інше ----------
import { LANG, LOCALE, t } from "./i18n.js";
import { initAudit } from "./audit.js";
import { LoginRequired, PANEL, ROLE_TEXT, S, api, apiPost, can, esc, mdLite } from "./core.js";
import { revealAnswer, select } from "./dossier.js";
import { initLayout, initTabs, listenPanels } from "./layout.js";
import { initMap, toLL } from "./map.js";
import { render, renderCatalog } from "./panels.js";
import { startReplay } from "./replay.js";

// ---------- історія AI-чату: переживає перезавантаження (зміну мови, F5) до закриття вкладки ----------
// Лежить у sessionStorage з імʼям користувача: чужу не показуємо, а вихід і сторінка входу (туди веде й прострочена сесія)
// її стирають. Відновлюється тільки текстом: запитання через textContent, відповідь через mdLite (спершу все екранує).
const CHAT_KEY = "dw-ai-chat", CHAT_LIMIT = 30;
function storedChat() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(CHAT_KEY));
    if (saved && saved.user === S.me.user && Array.isArray(saved.items)) {
      return saved.items.filter(i => i && typeof i.q === "string" && typeof i.a === "string" && Array.isArray(i.tools));
    }
  } catch (err) { /* немає сховища чи зіпсований запис: історія просто порожня */ }
  return [];
}
function rememberChat(item) {
  try { sessionStorage.setItem(CHAT_KEY, JSON.stringify({ user: S.me.user, items: [...storedChat(), item].slice(-CHAT_LIMIT) })); }
  catch (err) { /* сховище повне чи недоступне: чат лишиться тільки на екрані */ }
}
function forgetChat() {
  try { sessionStorage.removeItem(CHAT_KEY); } catch (err) { /* нема що стирати */ }
}
function chatBubbles(question) {
  const log = document.getElementById("ai-log");
  const empty = log.querySelector(".empty"); if (empty) empty.remove();
  const qEl = document.createElement("div"); qEl.className = "ai-msg ai-q"; qEl.textContent = question;
  const aEl = document.createElement("div"); aEl.className = "ai-msg ai-a";
  log.append(qEl, aEl);
  return aEl;
}
// Під відповіддю: які інструменти викликано і на який час ці дані (інакше стара відповідь виглядає як свіжа). Час беремо
// в мить запитання: сервер читає стан пізніше, тож підпис ніколи не робить дані свіжішими, ніж вони є.
function addTrace(aEl, tools, at) {
  const timed = Number.isFinite(at);
  if (!tools.length && !timed) return;
  const trace = document.createElement("div"); trace.className = "tool-trace";
  trace.innerHTML = tools.map(name => `<span class="tool-chip">${esc(name)}</span>`).join("") +
    (timed ? `<span class="ai-time">${esc(t("ai.as_of", { time: new Date(at).toLocaleTimeString(LOCALE) }))}</span>` : "");
  aEl.appendChild(trace);
}
function restoreChat() {
  if (!can("operator")) return;
  for (const item of storedChat()) {
    const aEl = chatBubbles(item.q);
    aEl.innerHTML = mdLite(item.a);
    addTrace(aEl, item.tools.map(String), item.at);
  }
}

async function start() {
  S.cfg = await api("/api/config");
  const mode = document.getElementById("mode");
  mode.textContent = S.cfg.demo ? t("mode.demo") : t("mode.live"); mode.className = "chip " + (S.cfg.demo ? "" : "live");
  S.me = await api("/api/me");
  if (S.me.auth) {   // без автентифікації (демо) ні імені, ні кнопки виходу
    document.getElementById("who-name").textContent = S.me.user + " (" + (ROLE_TEXT[S.me.role] || S.me.role) + ")";
    document.getElementById("who").hidden = document.getElementById("logout").hidden = false;
  }
  initLayout();
  if (PANEL) { connect(); return; }   // відкріплена панель: ні карти, ні каталогу, ні редактора, лише кадри стану
  S.cfg.editable = S.cfg.editable && can("admin");   // розстановку датчиків робить лише admin (і лише в демо)
  renderCatalog();
  document.getElementById("edit-sensors").hidden = !S.cfg.editable;
  document.getElementById("ai-box").hidden = !can("operator");
  restoreChat();
  initAudit();
  initTabs();
  initMap();
  connect();
}

// Запити від відкріплених вікон: виділити ціль (або зняти виділення) і відтворити інцидент. Лише цілі числа, нічого іншого не береться
listenPanels(d => {
  if (PANEL) return;
  if ("select" in d && (d.select === null || Number.isInteger(d.select))) {
    S.selected = d.select;
    const trk = S.state && S.state.tracks.find(tt => tt.id === S.selected);
    if (trk && S.map) S.map.easeTo({ center: toLL(trk.x, trk.y), duration: 600 });
    select();
  } else if (Number.isInteger(d.replay) && d.replay > 0) startReplay(d.replay);
});

document.getElementById("logout").addEventListener("click", async () => {
  forgetChat();
  await fetch("/api/logout", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: "{}" });
  location.replace("/login");
});

document.getElementById("ai-form").addEventListener("submit", async e => {
  e.preventDefault();
  const input = document.getElementById("ai-q-input"), btn = e.target.querySelector("button");
  const question = input.value.trim();
  if (!question) return;
  input.value = ""; btn.disabled = true;
  const log = document.getElementById("ai-log");
  const aEl = chatBubbles(question);
  aEl.textContent = "…";
  const at = Date.now();
  log.scrollTop = log.scrollHeight;
  try {
    const r = await apiPost("/api/ai/ask", { question, lang: LANG });
    if (!r.ok) { aEl.textContent = t("ai.unavailable"); return; }
    const body = await r.json();
    const answer = body.answer || t("ai.no_answer"), tools = (body.tool_calls || []).map(c => String(c.name));
    rememberChat({ q: question, a: answer, tools, at });   // одразу: перезавантаження під час анімації відповіді її не загубить
    await revealAnswer(aEl, answer);
    addTrace(aEl, tools, at);
  } catch (err) {
    if (err instanceof LoginRequired) return;
    aEl.textContent = t("ai.unavailable");
  } finally {
    btn.disabled = false;
    log.scrollTop = log.scrollHeight;
  }
});

function connect() {
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  const conn = document.getElementById("conn");
  ws.onopen = () => { conn.textContent = t("conn.on"); conn.className = "chip live"; ws.send("hi"); };
  ws.onmessage = e => render(JSON.parse(e.data));
  ws.onclose = async () => {
    conn.textContent = t("conn.off"); conn.className = "chip off";
    // Сервер закриває WebSocket і коли сесія скінчилась: тоді перепідключатись марно, потрібно знову увійти
    try { await api("/api/me"); } catch (e) { if (e instanceof LoginRequired) return; }   // мережева помилка: пробуємо знову
    setTimeout(connect, 2000);
  };
}
start();
