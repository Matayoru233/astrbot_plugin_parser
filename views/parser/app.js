import { setIcon } from "./icons.js";
import { localizeLogin } from "./login.js";
import { setupSamples } from "./samples.js";
import { action, bridge, byId, makeElement, safeUrl, t, translate } from "./ui.js";

const input = byId("source");
const status = byId("status");
const results = byId("results");
const resultContent = byId("result-content");
const imageDialog = byId("image-dialog");
const expandedImage = byId("expanded-image");
const toast = byId("toast");
const modeSwitch = byId("mode-switch");
const runTest = byId("run-test");
const MODE_KEY = "parser-test-mode";
let toastTimer;
let statusKey;
let locale;
let currentJob;
let busy = false;
let inputText = "";
let resultData;
let resultCard;
let resultForceMerge = false;
let forwardThreshold = 4;
let media = [];
let testMode = "plain";
let resultMode = "plain";
const mediaUpdates = [];

try {
  testMode = localStorage.getItem(MODE_KEY) === "card" ? "card" : "plain";
} catch {
  testMode = "plain";
}

function applyMode(mode, persist = true) {
  testMode = mode === "card" ? "card" : "plain";
  for (const button of modeSwitch.querySelectorAll("[data-mode]")) {
    button.setAttribute("aria-pressed", String(button.dataset.mode === testMode));
  }
  if (persist) {
    try {
      localStorage.setItem(MODE_KEY, testMode);
    } catch {
      // 隐私模式下 localStorage 不可用，保持本次会话有效即可
    }
  }
}

applyMode(testMode, false);

function updateStatus(key, error = false) {
  statusKey = key;
  status.hidden = !key;
  status.dataset.error = String(error);
  status.textContent = key ? t(key) : "";
}

function notify(key) {
  toast.dataset.i18n = key;
  toast.textContent = t(key);
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 2500);
}

async function copy(text) {
  try {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const field = makeElement("textarea", "clipboard");
      const focused = document.activeElement;
      field.value = text;
      document.body.append(field);
      field.select();
      const copied = document.execCommand("copy");
      field.remove();
      focused?.focus();
      if (!copied) throw new Error("Clipboard unavailable");
    }
    notify("copied");
  } catch {
    notify("copyFailed");
  }
}

function mediaUrl(item) {
  return item?.status === "ready" && /^\/api\/v1\/files\/tokens\/[a-f0-9-]+$/i.test(item.url || "")
    ? item.url : "";
}

function localText(key, className) {
  const node = makeElement("p", className);
  node.dataset.i18n = key;
  return node;
}

function renderMedia(index, parent, showCaption = true) {
  const container = makeElement("div", "item");
  parent.append(container);
  const item = media[index];
  if (showCaption && item.text) container.append(makeElement("p", "copy", item.text));
  if (item.kind === "text") return;

  const body = makeElement("figure", "media");
  container.append(body);
  let previousStatus;
  let previousPoster;
  let player;
  let preview;
  mediaUpdates.push(() => {
    const current = media[index];
    const url = mediaUrl(current);
    const cover = media[current.cover];
    const poster = item.kind === "video" ? mediaUrl(cover) : "";
    if (previousStatus !== current.status ||
        (current.status !== "ready" && previousPoster !== poster)) {
      previousStatus = current.status;
      previousPoster = poster;
      player = null;
      body.replaceChildren();
      if (current.status !== "ready") {
        if (poster) {
          const image = makeElement("img");
          image.src = poster;
          image.alt = cover.alt || "";
          body.append(image);
        }
        body.append(localText(current.error || "loadingMedia", "status"));
        translate(body);
        return;
      }

      preview = localText("previewFailed", "status");
      preview.hidden = Boolean(url) || item.kind === "file";
      if (url && item.kind === "image") {
        const expand = makeElement("button", "image-preview");
        expand.type = "button";
        expand.dataset.label = "preview";
        const image = makeElement("img");
        image.src = url;
        if (item.alt) image.alt = item.alt;
        else image.dataset.label = "image";
        expand.append(image);
        expand.addEventListener("click", () => {
          expandedImage.src = url;
          expandedImage.alt = image.alt;
          imageDialog.showModal();
        });
        image.addEventListener("error", () => { preview.hidden = false; expand.hidden = true; });
        body.append(expand);
      } else if (url && (item.kind === "video" || item.kind === "audio")) {
        player = makeElement(item.kind);
        player.controls = true;
        player.preload = "metadata";
        player.src = url;
        player.addEventListener("error", () => { preview.hidden = false; });
        body.append(player);
      }
      body.append(preview);

      const toolbar = makeElement("figcaption", "media-toolbar");
      const job = currentJob;
      const download = action("download", "download", async () => {
        download.disabled = true;
        try {
          await bridge.download("media/download", { id: job, item: index }, current.name);
        } catch {
          notify("downloadFailed");
        } finally {
          download.disabled = false;
        }
      });
      const label = makeElement("span", "", current.name);
      toolbar.append(download, label);
      body.append(toolbar);
      translate(body);
    }
    if (player?.tagName === "VIDEO") {
      if (poster && player.getAttribute("poster") !== poster) player.poster = poster;
    }
  });
}

function renderCard(index) {
  const figure = makeElement("figure", "card-preview");
  const url = mediaUrl(media[index]);
  if (!url) {
    figure.append(localText("renderingCard", "status"));
    return figure;
  }
  const expand = makeElement("button", "image-preview card-image");
  expand.type = "button";
  expand.dataset.label = "cardPreview";
  const image = makeElement("img");
  image.src = url;
  image.dataset.label = "cardPreview";
  expand.append(image);
  expand.addEventListener("click", () => {
    expandedImage.src = url;
    expandedImage.alt = image.alt;
    imageDialog.showModal();
  });
  figure.append(expand);
  return figure;
}

function renderMediaSection(indexes, grouped, flow = false, showCaptions = true) {
  const items = makeElement("div", "items");
  const hasText = indexes.some((index) => media[index]?.kind === "text");
  // 文章类内容按纵向流排布：文字整行、图片原顺序插入，不用九宫格
  if (flow || hasText) items.classList.add("flow");
  for (const index of indexes) renderMedia(index, items, showCaptions);
  if (!grouped) return items;

  // 与真实发送保持一致：长文截断时后端会强制合并；
  // 其余情况按「卡片 + 媒体数 >= 转发阈值」判断。
  const count = indexes.length;
  if (!resultForceMerge && count + 1 < forwardThreshold) return items;

  const area = makeElement("section", "forward-area");
  const hint = makeElement("p", "forward-hint");
  hint.dataset.i18n = "forwardHint";
  const box = makeElement("details", "forward-box");
  const summary = makeElement("summary", "forward-summary");
  const icon = makeElement("span", "forward-icon");
  icon.dataset.icon = "messages";
  const label = makeElement("span", "forward-label");
  const title = makeElement("strong");
  title.dataset.i18n = "forwardTitle";
  const meta = makeElement(
    "small",
    "",
    t("forwardCount", "共 {count} 条内容").replace("{count}", String(count)),
  );
  label.append(title, meta);
  const chevron = makeElement("span", "forward-chevron");
  chevron.dataset.icon = "chevron-down";
  summary.append(icon, label, chevron);
  for (const node of [icon, chevron]) setIcon(node, node.dataset.icon);
  box.append(summary, items);
  area.append(hint, box);
  translate(area);
  return area;
}

function renderResult(data, fallbackUrl = "", cardIndex = undefined) {
  const panel = makeElement("article", "result");
  const header = makeElement("div", "result-header");
  const heading = makeElement("div", "result-heading");
  if (data.title) heading.append(makeElement("h2", "", data.title));
  const byline = makeElement("div", "byline");
  if (data.author?.avatar !== null && data.author?.avatar !== undefined) {
    const avatar = makeElement("img", "avatar");
    avatar.alt = "";
    avatar.hidden = true;
    mediaUpdates.push(() => {
      const url = mediaUrl(media[data.author.avatar]);
      if (url && avatar.getAttribute("src") !== url) {
        avatar.src = url;
        avatar.hidden = false;
      }
    });
    byline.append(avatar);
  }
  if (data.author?.name) byline.append(makeElement("span", "", data.author.name));
  if (typeof data.timestamp === "number") {
    const date = new Date(data.timestamp * 1000);
    if (!Number.isNaN(date.getTime())) byline.append(makeElement("time", "", date.toLocaleString(locale)));
  }
  if (byline.childNodes.length) heading.append(byline);

  const actions = makeElement("div", "result-actions");
  const original = safeUrl(data.url) || safeUrl(fallbackUrl.match(/https?:\/\/[^\s<>"'，。]+/)?.[0]);
  if (original) {
    heading.append(makeElement("p", "source-url", original));
  }
  const body = (data.items.some((index) => media[index].kind === "text")
    ? data.items.map((index) => media[index].text)
    : [...data.items.map((index) => media[index].text), data.text]
  ).filter(Boolean).join("\n\n");
  if (body) actions.append(action("copyText", "copy", () => copy(body)));

  header.append(heading, actions);
  panel.append(header);
  const showCard = resultMode === "card" && typeof cardIndex === "number";
  if (showCard) panel.append(renderCard(cardIndex));
  if (!showCard && data.text && !data.items.some((index) => media[index].text === data.text)) {
    panel.append(makeElement("p", "copy", data.text));
  }
  // 卡片模式：截断时卡片只是预览，完整图文按顺序进合并转发；
  // 未截断时正文已全在卡片里，只补发原图，不再重复文字。
  const truncated = showCard && Boolean(data.card_truncated);
  const indexes = showCard
    ? data.items.filter(
        (index) => index !== cardIndex && (truncated || media[index]?.kind !== "text"),
      )
    : data.items;
  if (indexes.length) panel.append(renderMediaSection(indexes, showCard, truncated, !showCard || truncated));
  if (data.repost) {
    const repost = makeElement("section", "repost");
    const title = makeElement("h3");
    title.dataset.i18n = "repost";
    repost.append(title, renderResult(data.repost));
    panel.append(repost);
  }
  return panel;
}

function showResult() {
  mediaUpdates.length = 0;
  resultContent.replaceChildren(renderResult(resultData, inputText, resultCard));
  translate(results);
}

async function parseInput(text, platform) {
  if (busy || !text.trim()) return;
  busy = true;
  resultMode = testMode;
  samples.setBusy(true);
  runTest.disabled = true;
  for (const button of modeSwitch.querySelectorAll("[data-mode]")) button.disabled = true;
  inputText = text.trim();
  resultContent.replaceChildren();
  resultData = undefined;
  resultCard = undefined;
  resultForceMerge = false;
  mediaUpdates.length = 0;
  updateStatus("parsing");
  try {
    const payload = { text: inputText, mode: resultMode };
    if (platform) payload.platform = platform;
    const { id } = await bridge.apiPost("parse", payload);
    currentJob = id;
    while (true) {
      const state = await bridge.apiGet("result", { id });
      media = state.media;
      resultCard = state.card;
      if (typeof state.forward_threshold === "number") {
        forwardThreshold = state.forward_threshold;
      }
      if (state.result && !resultData) {
        resultData = state.result;
        resultForceMerge = Boolean(state.result.force_merge);
        showResult();
      }
      for (const update of mediaUpdates) update();
      if (state.status === "failed" || state.status === "done") {
        updateStatus(state.error, Boolean(state.error));
        break;
      }
      updateStatus(state.status === "media" ? "loadingMedia" : "parsing");
      await new Promise((resolve) => setTimeout(resolve, 400));
    }
  } catch (error) {
    const key = ["invalidInput", "expiredResult", "busy", "unsupported"].includes(error?.message)
      ? error.message : "requestFailed";
    updateStatus(key, true);
  } finally {
    busy = false;
    samples.setBusy(false);
    runTest.disabled = !samples.platform;
    for (const button of modeSwitch.querySelectorAll("[data-mode]")) button.disabled = false;
  }
}

byId("parse-form").addEventListener("submit", (event) => {
  event.preventDefault();
  parseInput(input.value);
});

input.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  parseInput(input.value);
});

const samples = setupSamples((text, platform) => {
  input.value = text;
  return parseInput(text, platform);
});

modeSwitch.addEventListener("click", (event) => {
  const button = event.target.closest("[data-mode]");
  if (!button || busy) return;
  applyMode(button.dataset.mode);
});

runTest.addEventListener("click", () => {
  if (busy) return;
  if (!input.value.trim()) samples.fillSample();
  parseInput(input.value, samples.platform);
});

for (const node of document.querySelectorAll("[data-icon]")) setIcon(node, node.dataset.icon);
for (const node of document.querySelectorAll("[data-close]")) {
  node.addEventListener("click", () => byId(node.dataset.close).close());
}
imageDialog.addEventListener("close", () => expandedImage.removeAttribute("src"));

await bridge.ready();
bridge.onContext((context) => {
  const nextLocale = context?.locale || "zh-CN";
  if (locale === nextLocale) return;
  locale = nextLocale;
  document.documentElement.lang = locale;
  document.title = t("title");
  translate();
  if (statusKey) status.textContent = t(statusKey);
  if (resultData) {
    showResult();
    for (const update of mediaUpdates) update();
  }
  localizeLogin();
  samples.localize();
});
updateStatus("loading");
try {
  await samples.load();
  runTest.disabled = !samples.platform;
  updateStatus(samples.platform ? null : "noPlatforms");
} catch {
  updateStatus("requestFailed", true);
}
