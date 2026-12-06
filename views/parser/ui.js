import { setIcon } from "./icons.js";

export const bridge = window.AstrBotPluginView;
export const t = (key, fallback = key) => bridge.t(`views.parser.${key}`, fallback);
export const byId = (id) => document.getElementById(id);

export function translate(root = document) {
  for (const node of root.querySelectorAll("[data-i18n]")) {
    node.textContent = t(node.dataset.i18n);
  }
  for (const input of root.querySelectorAll("[data-placeholder]")) {
    input.placeholder = t(input.dataset.placeholder);
  }
  for (const node of root.querySelectorAll("[data-label]")) {
    const label = t(node.dataset.label);
    node.setAttribute("aria-label", label);
    if (node.tagName === "IMG") node.alt = label;
    node.title = label;
  }
}

export function makeElement(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

export function action(key, icon, handler) {
  const button = makeElement("button", "icon-button");
  button.type = "button";
  button.dataset.label = key;
  setIcon(button, icon);
  button.addEventListener("click", handler);
  return button;
}

export function safeUrl(value) {
  try {
    const url = new URL(value);
    return ["https:", "http:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}
