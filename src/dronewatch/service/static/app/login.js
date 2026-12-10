// Сторінка входу. Окремим файлом, бо CSP (script-src 'self') не дозволяє вбудованого коду.
import { t } from "./i18n.js";
// сюди потрапляють після виходу й коли сесія скінчилась: історію AI-чату попередньої сесії не лишаємо
try { sessionStorage.removeItem("dw-ai-chat"); } catch { /* нема сховища */ }
const form = document.getElementById("form"), err = document.getElementById("err"), submit = document.getElementById("submit");

const MESSAGES = { 401: t("login.bad"), 415: t("login.bad_request"), 403: t("login.refused") };

form.addEventListener("submit", async event => {
  event.preventDefault();
  err.textContent = "";
  submit.disabled = true;
  const data = new FormData(form);
  try {
    const response = await fetch("/api/login", {
      method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: data.get("username"), password: data.get("password") }),
    });
    if (response.ok) { location.replace("/"); return; }
    err.textContent = response.status === 429
      ? t("login.locked", { n: response.headers.get("Retry-After") || t("login.few") })
      : MESSAGES[response.status] || t("login.server_error", { status: response.status });
    form.elements.password.select();
  } catch {
    err.textContent = t("login.unreachable");
  } finally {
    submit.disabled = false;
  }
});
