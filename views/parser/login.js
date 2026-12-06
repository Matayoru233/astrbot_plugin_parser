import { bridge, byId, makeElement, t, translate } from "./ui.js";

const dialog = byId("platforms-dialog");
const list = byId("platform-list");
const loginDialog = byId("login-dialog");
const qr = byId("qr");
const status = byId("login-status");
const retry = byId("retry-login");
let platforms;
let platform;
let loginStatus = "starting";
let subscription;
let attempt = 0;

function updateLogin() {
  if (!platform) return;
  byId("login-title").textContent = `${platform.display_name} · ${t("login")}`;
  status.textContent = t(`loginStates.${loginStatus}`);
  const active = ["starting", "qr_ready", "scanned"].includes(loginStatus);
  if (!active) {
    qr.hidden = true;
    qr.removeAttribute("src");
  }
  retry.hidden = active || loginStatus === "success";
}

function stopLogin() {
  attempt++;
  if (subscription) {
    bridge.unsubscribeSSE(subscription).catch(() => {});
    subscription = undefined;
  }
}

async function startLogin() {
  stopLogin();
  const current = attempt;
  qr.hidden = true;
  loginStatus = "starting";
  updateLogin();
  try {
    const id = await bridge.subscribeSSE("login", {
      onMessage(event) {
        if (attempt !== current) return;
        const data = event.parsed;
        loginStatus = data.status || "failed";
        if (data.qr) {
          qr.src = `data:image/png;base64,${data.qr}`;
          qr.hidden = false;
        }
        updateLogin();
      },
      onClose() {
        if (attempt !== current) return;
        if (["starting", "qr_ready", "scanned"].includes(loginStatus)) {
          loginStatus = "failed";
          updateLogin();
        }
      },
      onError() {
        if (attempt !== current) return;
        loginStatus = "failed";
        updateLogin();
      },
    }, { platform: platform.name });
    if (attempt === current) subscription = id;
    else await bridge.unsubscribeSSE(id);
  } catch {
    if (attempt !== current) return;
    loginStatus = "failed";
    updateLogin();
  }
}

function renderPlatforms() {
  list.replaceChildren();
  if (!Array.isArray(platforms) || !platforms.length) {
    const key = platforms === false ? "requestFailed" : platforms ? "noPlatforms" : "loading";
    list.append(makeElement("p", "status platform-note", t(key)));
    return;
  }
  for (const item of platforms) {
    const row = makeElement("div", "platform-row");
    row.append(makeElement("span", "", item.display_name));
    if (item.can_login) {
      const button = makeElement("button", "button secondary");
      button.type = "button";
      button.dataset.i18n = "login";
      button.addEventListener("click", () => {
        platform = item;
        dialog.close();
        loginDialog.showModal();
        startLogin();
      });
      row.append(button);
    }
    list.append(row);
  }
  translate(list);
}

export function localizeLogin() {
  if (dialog.open) renderPlatforms();
  if (loginDialog.open) updateLogin();
}

byId("platforms-button").addEventListener("click", async () => {
  platforms = undefined;
  renderPlatforms();
  dialog.showModal();
  try {
    platforms = await bridge.apiGet("platforms");
  } catch {
    platforms = false;
  }
  if (dialog.open) renderPlatforms();
});
retry.addEventListener("click", startLogin);
loginDialog.addEventListener("close", stopLogin);
window.addEventListener("pagehide", stopLogin);
