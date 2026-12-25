// ---------- звук тривог ----------
// Браузер не дає грати звук, доки людина не клікнула по сторінці, тому AudioContext створюється при першому жесті.
import { t } from "./i18n.js";

let soundOn = true, audio = null, lastAlarm = 0;
try { soundOn = localStorage.getItem("dw-sound") !== "off"; } catch (err) { /* без сховища звук просто увімкнено */ }
function ensureAudio() {
  if (!audio) {
    try { audio = new (window.AudioContext || window.webkitAudioContext)(); } catch (err) { return null; }
    audio.onstatechange = updateSoundBtn;   // після кліку звук часто дозволено одразу, без resume(): кнопка має це показати
    updateSoundBtn();
  }
  if (audio.state === "suspended") audio.resume().then(updateSoundBtn).catch(() => {});
  return audio;
}
function updateSoundBtn() {
  const b = document.getElementById("sound"), locked = soundOn && !(audio && audio.state === "running");
  b.textContent = t("sound.label", { state: !soundOn ? t("sound.off") : locked ? t("sound.locked") : t("sound.on") });
  b.style.color = soundOn && !locked ? "var(--ok)" : "";
}
function tone(freq, at, dur, gain = 0.08, type = "square") {
  const o = audio.createOscillator(), g = audio.createGain();
  o.type = type; o.frequency.setValueAtTime(freq, audio.currentTime + at);
  g.gain.setValueAtTime(0.0001, audio.currentTime + at);
  g.gain.exponentialRampToValueAtTime(gain, audio.currentTime + at + 0.01);
  g.gain.exponentialRampToValueAtTime(0.0001, audio.currentTime + at + dur);
  o.connect(g).connect(audio.destination); o.start(audio.currentTime + at); o.stop(audio.currentTime + at + dur + 0.02);
}
// Три сигнали, що відрізняються на слух: пікірування (швидкі спадні), загроза (дві ноти двічі), увага (одна м'яка)
const ALARMS = {
  dive: () => [1400, 1150, 950, 780].forEach((f, i) => tone(f, i * 0.13, 0.11, 0.1)),
  critical: () => [880, 660, 880, 660].forEach((f, i) => tone(f, i * 0.2, 0.17, 0.09)),
  warning: () => tone(620, 0, 0.25, 0.06, "triangle"),
};
const louder = (a, b) => (RANK[b] || 0) > (RANK[a] || 0) ? b : a;
const RANK = { warning: 1, critical: 2, dive: 3 };
let waiting = null;   // сигнал, що припав на секунду після попереднього: звучить, щойно вона мине, навіть якщо кадрів більше нема
let timer = 0;
function alarm(kind) {
  if (!soundOn || !ensureAudio() || audio.state !== "running") { waiting = null; return; }
  kind = louder(kind, waiting);   // слабший сигнал не витісняє відкладеного
  const left = 1000 - (performance.now() - lastAlarm);
  if (left > 0) {
    waiting = kind;
    timer = timer || setTimeout(() => { timer = 0; if (waiting) alarm(waiting); }, left);
    return;
  }
  lastAlarm = performance.now(); waiting = null;
  ALARMS[kind]();
}
export function soundStale() { alarm("warning"); }   // дані з сервера застигли: оператор може не дивитись на екран

// Звучить кожна нова тривога сервера, крім «своїх»: повторна CRITICAL (ціль вийшла й повернулась) теж нова. Невідома ціль
// звучить лише в критичній зоні й у піке: у буферній це здебільшого птахи, там досить картки й тоста.
// Ворог звучить ще до тривоги, щойно трек у зоні. Тоді перша тривога того ж рівня вже озвучена: sounded[рівень] це
// id треку -> чи врахована його тривога.
const heard = new Set(), diving = new Set(), sounded = { critical: new Map(), warning: new Map() };
const kindOf = level => level === "CRITICAL" ? "critical" : level === "WARNING" ? "warning" : null;
function newAlarms(msg) {
  const sides = new Map(msg.tracks.map(trk => [trk.id, trk.side])), current = new Set();
  let loudest = null;
  for (const a of msg.alerts || []) {
    const key = a.ts + ":" + a.track_id + ":" + a.level, kind = kindOf(a.level), side = sides.get(a.track_id) || a.side;
    current.add(key);
    if (heard.has(key) || side === "friend") continue;   // «свій» лишається неврахованим: якщо мітка зміниться, тривога прозвучить
    heard.add(key);
    if (a.restored || a.quiet) continue;   // стара тривога повернулась у список: це не нова подія
    if (!kind || (side !== "enemy" && kind === "warning")) continue;
    if (sounded[kind].get(a.track_id) !== false) loudest = louder(loudest, kind);
    sounded[kind].set(a.track_id, true);
  }
  for (const key of heard) if (!current.has(key)) heard.delete(key);
  return loudest;
}
export function soundCheck(msg, silent) {
  const ids = new Set(msg.tracks.map(trk => trk.id));
  let loudest = newAlarms(msg);   // за один кадр звучить лише найважливіше: пікірування > загроза > увага
  for (const trk of msg.tracks) {
    if (trk.coasting || trk.side === "friend" || !trk.diving) diving.delete(trk.id);
    else if (!diving.has(trk.id)) { diving.add(trk.id); loudest = "dive"; }
    const kind = kindOf(trk.level);
    if (trk.coasting || trk.side !== "enemy" || !kind || sounded[kind].has(trk.id)) continue;
    sounded[kind].set(trk.id, false);
    if (kind === "warning") sounded.critical.delete(trk.id);
    loudest = louder(loudest, kind);
  }
  for (const known of [diving, sounded.critical, sounded.warning]) for (const id of known.keys()) if (!ids.has(id)) known.delete(id);
  if (loudest && !silent) alarm(loudest);   // при першому кадрі після відкриття сторінки мовчимо: лише оновлюємо, що вже відоме
}
document.getElementById("sound").addEventListener("click", () => {
  soundOn = !soundOn;
  try { localStorage.setItem("dw-sound", soundOn ? "on" : "off"); } catch (err) { /* не критично */ }
  if (soundOn) { ensureAudio(); setTimeout(() => { lastAlarm = 0; alarm("warning"); updateSoundBtn(); }, 50); }   // пробний сигнал
  updateSoundBtn();
});
addEventListener("pointerdown", ensureAudio, { once: true });
addEventListener("keydown", ensureAudio, { once: true });
updateSoundBtn();
