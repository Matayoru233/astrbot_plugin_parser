import { action, bridge, byId, makeElement, t, translate } from "./ui.js";

const dialog = byId("platforms-dialog");
const list = byId("platform-list");
const note = byId("platform-login-note");
const loginDialog = byId("login-dialog");
const loginBrand = byId("login-brand");
const stage = byId("login-stage");
const placeholder = byId("login-placeholder");
const qr = byId("qr");
const status = byId("login-status");
const retry = byId("retry-login");
const activeStatuses = ["starting", "qr_ready", "scanned"];
let platforms;
let platform;
let loginStatus = "starting";
let subscription;
let attempt = 0;
let loadAttempt = 0;

function updateLogin() {
  if (!platform) return;
  byId("login-title").textContent = `${platform.display_name} · ${t("login")}`;
  status.textContent = t(`loginStates.${loginStatus}`);
  status.dataset.state = loginStatus;
  const active = activeStatuses.includes(loginStatus);
  stage.hidden = !active;
  if (!active) {
    qr.hidden = true;
    qr.removeAttribute("src");
  }
  placeholder.hidden = !qr.hidden;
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
  qr.removeAttribute("src");
  loginStatus = "starting";
  updateLogin();
  try {
    const id = await bridge.subscribeSSE("login", {
      onMessage(event) {
        if (attempt !== current) return;
        const data = event.parsed || {};
        loginStatus = data.status || "failed";
        if (loginStatus === "success") platform.credential_status = "valid";
        if (data.qr && loginStatus === "qr_ready") {
          qr.src = `data:image/png;base64,${data.qr}`;
          qr.hidden = false;
        }
        updateLogin();
      },
      onClose() {
        if (attempt !== current) return;
        if (activeStatuses.includes(loginStatus)) {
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
  for (const item of platforms || []) {
    const card = makeElement("li", "login-card");
    const identity = makeElement("div", "login-card-identity");
    const brand = makeElement("span", "login-brand");
    const initials = makeElement("span", "login-brand-initials", item.display_name.slice(0, 2));
    brand.setAttribute("aria-hidden", "true");
    brand.dataset.platform = item.name;
    const logo = makeElement("img");
    logo.alt = "";
    logo.decoding = "async";
    logo.hidden = true;
    logo.addEventListener("load", () => {
      initials.hidden = true;
      logo.hidden = false;
    }, { once: true });
    logo.src = `./logos/${encodeURIComponent(item.name)}.png`;
    brand.append(initials, logo);
    const label = makeElement("h3", "login-card-name", item.display_name);
    label.id = `platform-login-name-${item.name}`;
    label.title = item.display_name;
    identity.append(brand, label);
    const footer = makeElement("div", "login-card-footer");
    const actions = makeElement("div", "login-card-actions");
    const credentialState = item.enabled === false ? "disabled" : item.credential_status || "enabled";
    const credential = makeElement("p", "login-credential");
    const stateLabel = makeElement("span", "login-credential-label");
    stateLabel.dataset.i18n = `credentialStates.${credentialState}`;
    credential.dataset.label = credentialState === "unavailable"
      ? "credentialUnavailable"
      : stateLabel.dataset.i18n;
    credential.dataset.state = credentialState;
    credential.setAttribute("role", "status");
    credential.append(stateLabel);
    footer.append(credential);
    if (item.can_check_login && item.credential_status && item.credential_status !== "missing") {
      const check = action("checkLogin", "shield-check", async () => {
        check.disabled = true;
        try {
          const result = await bridge.apiPost("login/check", { platform: item.name });
          item.credential_status = result.status;
        } catch {
          item.credential_status = "unavailable";
        }
        stateLabel.dataset.i18n = `credentialStates.${item.credential_status}`;
        credential.dataset.label = item.credential_status === "unavailable"
          ? "credentialUnavailable"
          : stateLabel.dataset.i18n;
        credential.dataset.state = item.credential_status;
        check.hidden = item.credential_status === "missing";
        check.disabled = false;
        translate(footer);
      });
      check.classList.add("login-check");
      check.setAttribute("aria-describedby", label.id);
      actions.append(check);
    }
    if (item.can_login) {
      const button = action("login", "qr-code", () => {
        platform = item;
        loginBrand.replaceChildren(brand);
        dialog.close();
        loginDialog.showModal();
        void startLogin();
      });
      button.id = `start-login-${item.name}`;
      button.setAttribute("aria-describedby", label.id);
      button.setAttribute("aria-haspopup", "dialog");
      actions.append(button);
    }
    footer.append(actions);
    card.append(identity, footer);
    list.append(card);
  }
  list.hidden = !list.childElementCount;
  note.hidden = !list.hidden;
  note.dataset.i18n = platforms === false ? "requestFailed" : platforms ? "noPlatforms" : "loading";
  note.dataset.error = String(platforms === false);
  note.textContent = t(note.dataset.i18n);
  translate(list);
}

export function localizeLogin() {
  if (loginDialog.open) updateLogin();
}

byId("platforms-button").addEventListener("click", async () => {
  const current = ++loadAttempt;
  platforms = undefined;
  renderPlatforms();
  dialog.showModal();
  try {
    const items = await bridge.apiGet("platforms", { include_disabled: "1" });
    if (current !== loadAttempt) return;
    platforms = Array.isArray(items) ? items : false;
  } catch {
    if (current !== loadAttempt) return;
    platforms = false;
  }
  if (dialog.open) renderPlatforms();
});
retry.addEventListener("click", startLogin);
loginDialog.addEventListener("close", () => {
  stopLogin();
  renderPlatforms();
  dialog.showModal();
  byId(`start-login-${platform?.name}`)?.focus();
});
window.addEventListener("pagehide", stopLogin);
