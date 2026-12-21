"use strict";
const tg = window.Telegram?.WebApp;
const aid = new URLSearchParams(location.search).get("account");
const field = document.getElementById("secret");
const account = document.getElementById("account");
const statusLine = document.getElementById("status");
const save = document.getElementById("save");
const restart = document.getElementById("restart");
const closeButton = document.getElementById("close");
let nonce = "";
let busy = false;
let closed = false;
const allowed = !!tg?.initData && /^[a-f0-9-]{36}$/i.test(aid || "");
async function call(body) {
  const res = await fetch("./api/accounts/" + encodeURIComponent(aid) + "/paind-connect", {
    method: "POST", cache: "no-store", credentials: "omit", redirect: "error",
    headers: {"Content-Type":"application/json", Authorization:"tma " + tg.initData},
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Форма недоступна.");
  return data;
}
function show(message, canRestart = false) {
  statusLine.textContent = message;
  restart.hidden = !canRestart;
}
async function begin() {
  if (closed || busy || !allowed) return;
  busy = true;
  restart.hidden = true;
  field.disabled = save.disabled = true;
  try {
    const data = await call({action:"begin"});
    if (closed) {
      await call({action:"cancel",nonce:data.nonce}).catch(() => undefined);
      return;
    }
    nonce = data.nonce;
    account.textContent = "Аккаунт Playerok: " + data.account;
    show(data.configured ? "Подключение уже настроено. Новый токен заменит прежний только после проверки." : "Токен ещё не настроен.");
    field.disabled = save.disabled = false;
  } catch (error) {
    if (!closed) show(error.message, true);
  } finally { busy = false; }
}
document.getElementById("connect").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!nonce || busy || closed) return;
  const token = field.value.trim();
  field.value = "";
  if (!/^[!-~]{8,512}$/.test(token)) {
    show("Вставьте только токен, без пробелов или подписи.");
    return;
  }
  busy = true;
  field.disabled = save.disabled = true;
  show("Проверяем токен…");
  try {
    const result = await call({action:"save",nonce,token});
    if (!result.ok) throw new Error("Сохранение не подтверждено.");
    nonce = "";
    if (!closed) show("Токен проверен и сохранён. Можно закрыть форму.");
  } catch (error) {
    if (!closed) show(error.message, true);
  } finally { busy = false; }
});
restart.addEventListener("click", begin);
closeButton.addEventListener("click", async () => {
  closed = true;
  field.value = "";
  field.disabled = save.disabled = closeButton.disabled = true;
  if (nonce && allowed) await call({action:"cancel",nonce}).catch(() => undefined);
  if (typeof tg?.close === "function") tg.close();
  else show("Форма закрыта.");
});
window.addEventListener("pagehide", () => { field.value = ""; });
if (allowed) { tg.ready(); begin(); }
else { account.textContent = "Вход не подтверждён"; show("Откройте форму кнопкой в личном чате с ботом Telegram."); }
