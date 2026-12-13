import { action, bridge, byId, makeElement, t, translate } from "./ui.js";

const activeLoginStatuses = ["starting", "qr_ready", "scanned"];

export function setupPlatformManagement(onPlatformsChanged) {
  const dialog = byId("platform-management-dialog");
  const list = byId("platform-management-list");
  const note = byId("platform-management-note");
  const cookieDialog = byId("cookie-dialog");
  const cookieForm = byId("cookie-form");
  const cookieInput = byId("platform-cookie");
  const cookieError = byId("cookie-error");
  const saveCookie = byId("save-cookie");
  const closeCookie = byId("close-cookie");
  const loginDialog = byId("login-dialog");
  const stage = byId("login-stage");
  const placeholder = byId("login-placeholder");
  const qr = byId("qr");
  const loginMessage = byId("login-status");
  const retry = byId("retry-login");
  let loadAttempt = 0;
  let cookiePlatform;
  let loginPlatform;
  let loginStatus = "starting";
  let subscription;
  let loginAttempt = 0;

  function showNote(key, error = false) {
    note.hidden = !key;
    note.dataset.error = String(error);
    note.dataset.i18n = key || "";
    note.textContent = key ? t(key) : "";
  }

  function showCookieError(key) {
    cookieError.hidden = !key;
    cookieError.dataset.i18n = key || "";
    cookieError.textContent = key ? t(key) : "";
  }

  function updateLogin() {
    byId("login-title").textContent = `${loginPlatform.display_name} · ${t("login")}`;
    loginMessage.textContent = t(`loginStates.${loginStatus}`);
    loginMessage.dataset.state = loginStatus;
    const active = activeLoginStatuses.includes(loginStatus);
    stage.hidden = !active;
    if (!active) {
      qr.hidden = true;
      qr.removeAttribute("src");
    }
    placeholder.hidden = !qr.hidden;
    retry.hidden = active || loginStatus === "success";
  }

  function stopLogin() {
    loginAttempt++;
    if (subscription) {
      bridge.unsubscribeSSE(subscription).catch(() => {});
      subscription = undefined;
    }
  }

  async function startLogin() {
    stopLogin();
    const current = loginAttempt;
    qr.hidden = true;
    qr.removeAttribute("src");
    loginStatus = "starting";
    updateLogin();
    try {
      const id = await bridge.subscribeSSE("login", {
        onMessage(event) {
          if (loginAttempt !== current) return;
          const data = event.parsed || {};
          loginStatus = data.status || "failed";
          if (data.qr && loginStatus === "qr_ready") {
            qr.src = `data:image/png;base64,${data.qr}`;
            qr.hidden = false;
          }
          updateLogin();
        },
        onClose() {
          if (loginAttempt === current && activeLoginStatuses.includes(loginStatus)) {
            loginStatus = "failed";
            updateLogin();
          }
        },
        onError() {
          if (loginAttempt !== current) return;
          loginStatus = "failed";
          updateLogin();
        },
      }, { platform: loginPlatform.name });
      if (loginAttempt === current) subscription = id;
      else await bridge.unsubscribeSSE(id);
    } catch {
      if (loginAttempt !== current) return;
      loginStatus = "failed";
      updateLogin();
    }
  }

  function openLogin(item) {
    loginPlatform = item;
    const brand = byId(`platform-card-${item.name}`).querySelector(".platform-brand");
    byId("login-brand").replaceChildren(brand.cloneNode(true));
    loginDialog.showModal();
    void startLogin();
  }

  function openCookie(item) {
    cookiePlatform = item;
    cookieForm.reset();
    showCookieError();
    byId("cookie-title").textContent = `${item.display_name} · ${t("configureCookie")}`;
    cookieDialog.showModal();
  }

  function replaceCard(item, focusId) {
    const card = renderCard(item);
    byId(card.id)?.replaceWith(card);
    translate(card);
    if (dialog.open && focusId) byId(focusId)?.focus();
  }

  function renderCard(item) {
    const card = makeElement("li", "platform-card");
    card.id = `platform-card-${item.name}`;
    card.dataset.enabled = String(item.enabled);
    const heading = makeElement("div", "platform-card-heading");
    const brand = makeElement("span", "platform-brand");
    const initials = makeElement("span", "platform-brand-initials", item.display_name.slice(0, 2));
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
    const label = makeElement("h3", "platform-card-name", item.display_name);
    label.id = `platform-name-${item.name}`;
    label.title = item.display_name;
    const toggle = makeElement("button", "platform-switch");
    toggle.id = `toggle-platform-${item.name}`;
    toggle.type = "button";
    toggle.disabled = !item.can_configure;
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-checked", String(item.enabled));
    toggle.setAttribute("aria-labelledby", label.id);
    toggle.dataset.label = item.can_configure
      ? (item.enabled ? "disablePlatform" : "enablePlatform")
      : "addParserFirst";
    heading.append(brand, label, toggle);
    card.append(heading);

    const footer = makeElement("div", "platform-card-footer");
    if (!item.enabled) {
      const stateLabel = makeElement("p", "platform-card-status");
      stateLabel.dataset.i18n = "platformDisabled";
      footer.append(stateLabel);
    } else if (item.credential_status) {
      const credential = makeElement("p", "platform-credential");
      const stateLabel = makeElement("span", "platform-credential-label");
      stateLabel.dataset.i18n = `credentialStates.${item.credential_status}`;
      credential.dataset.label = item.credential_status === "unavailable"
        ? "credentialUnavailable" : stateLabel.dataset.i18n;
      credential.dataset.state = item.credential_status;
      credential.setAttribute("role", "status");
      credential.append(stateLabel);
      footer.append(credential);
    }
    const actions = makeElement("div", "platform-card-actions");
    if (item.can_configure_cookies) {
      const configure = action("configureCookie", "key", () => openCookie(item));
      configure.id = `configure-cookie-${item.name}`;
      configure.setAttribute("aria-describedby", label.id);
      configure.setAttribute("aria-haspopup", "dialog");
      actions.append(configure);
    }
    if (item.can_login) {
      const login = action("login", "qr-code", () => openLogin(item));
      login.id = `start-login-${item.name}`;
      login.setAttribute("aria-describedby", label.id);
      login.setAttribute("aria-haspopup", "dialog");
      actions.append(login);
    }
    if (item.can_check_login && item.credential_status && item.credential_status !== "missing") {
      const check = action("checkLogin", "shield-check", async () => {
        check.disabled = true;
        let credentialStatus;
        try {
          const result = await bridge.apiPost("login/check", { platform: item.name });
          credentialStatus = result.status;
        } catch {
          credentialStatus = "unavailable";
        }
        if (card.isConnected && !toggle.disabled && !cookieDialog.open && !loginDialog.open) {
          replaceCard({ ...item, credential_status: credentialStatus }, check.id);
        } else {
          check.disabled = false;
        }
      });
      check.id = `check-login-${item.name}`;
      check.setAttribute("aria-describedby", label.id);
      actions.append(check);
    }
    footer.append(actions);
    card.append(footer);

    toggle.addEventListener("click", async () => {
      const controls = card.querySelectorAll("button:not(:disabled)");
      for (const control of controls) control.disabled = true;
      showNote();
      try {
        const updated = await bridge.apiPost("platforms/config", {
          platform: item.name,
          enabled: !item.enabled,
        });
        if (card.isConnected) replaceCard(updated, toggle.id);
      } catch {
        for (const control of controls) control.disabled = false;
        if (dialog.open && card.isConnected) {
          showNote("platformSaveFailed", true);
          toggle.focus();
        }
        return;
      }
      try {
        await onPlatformsChanged();
      } catch {
        if (dialog.open) showNote("platformRefreshFailed", true);
      }
    });
    return card;
  }

  byId("platform-management-button").addEventListener("click", async () => {
    const current = ++loadAttempt;
    list.replaceChildren();
    list.hidden = true;
    showNote("loading");
    dialog.showModal();
    try {
      const items = await bridge.apiGet("platforms", { include_disabled: "1" });
      if (current !== loadAttempt || !dialog.open) return;
      list.replaceChildren(...items.map(renderCard));
      list.hidden = !items.length;
      translate(list);
      showNote(items.length ? null : "noPlatforms");
    } catch {
      if (current === loadAttempt && dialog.open) showNote("requestFailed", true);
    }
  });

  cookieForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const item = cookiePlatform;
    if (!item || saveCookie.disabled) return;
    const cookies = cookieInput.value.trim();
    if (!cookies) {
      showCookieError("invalidCookie");
      return;
    }
    showCookieError();
    saveCookie.disabled = closeCookie.disabled = cookieInput.readOnly = true;
    try {
      const updated = await bridge.apiPost("platforms/config", { platform: item.name, cookies });
      cookieDialog.close();
      replaceCard(updated, `configure-cookie-${item.name}`);
    } catch (error) {
      showCookieError(error?.message === "invalidCookie" ? "invalidCookie" : "platformSaveFailed");
    } finally {
      saveCookie.disabled = closeCookie.disabled = cookieInput.readOnly = false;
    }
  });
  cookieDialog.addEventListener("cancel", (event) => {
    if (saveCookie.disabled) event.preventDefault();
  });
  cookieDialog.addEventListener("close", () => {
    cookieForm.reset();
    cookiePlatform = undefined;
    showCookieError();
  });
  retry.addEventListener("click", startLogin);
  loginDialog.addEventListener("close", () => {
    stopLogin();
    if (loginStatus === "success") {
      replaceCard(
        { ...loginPlatform, credential_status: "valid" },
        `start-login-${loginPlatform.name}`,
      );
    }
  });
  window.addEventListener("pagehide", () => {
    stopLogin();
    cookieForm.reset();
  });

  return () => {
    if (cookieDialog.open) {
      byId("cookie-title").textContent = `${cookiePlatform.display_name} · ${t("configureCookie")}`;
    }
    if (loginDialog.open) updateLogin();
  };
}
