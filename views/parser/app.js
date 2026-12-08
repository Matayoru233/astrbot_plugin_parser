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
const parseButton = byId("parse-button");
const platformSearchButton = byId("platform-search-button");
const modeSwitch = byId("mode-switch");
const actionHint = byId("action-hint");
const platformSearchResults = byId("platform-search-results");
const homeButton = byId("home-button");
let toastTimer;
let statusKey;
let locale;
let currentJob;
let busy = false;
let isComposing = false;
let inputText = "";
let resultData;
let media = [];
let cardIndex = null;
let outputMode = "plain";
let forwardThreshold = 4;
const mediaUpdates = [];
let selectedPlatform;
let currentPlatform;
let searchKeyword = "";
let showingSearchCandidates = false;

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

function renderMedia(index, parent, showCaptions = true) {
  const container = makeElement("div", "item");
  parent.append(container);
  const item = media[index];
  if (showCaptions && item.text) container.append(makeElement("p", "copy", item.text));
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

function renderQualityPicker(quality) {
  // 第一趟解析只拉了歌曲信息，这里让用户先定音质，选完再真正下载。
  // 注意：文案节点不能包住 select —— translate() 会把 data-i18n 的
  // textContent 整体替换掉，子元素会被清空。
  const section = makeElement("section", "quality-picker");
  const caption = makeElement("span", "quality-label", "");
  caption.dataset.i18n = "chooseQuality";
  const select = makeElement("select", "quality-select");
  for (const option of quality.options) {
    const item = makeElement("option", "", option.label);
    item.value = option.value;
    if (option.value === quality.default) item.selected = true;
    select.append(item);
  }
  const start = makeElement("button", "button secondary", "");
  start.type = "button";
  start.dataset.i18n = "startParse";
  start.addEventListener("click", () => {
    if (busy) return;
    parseInput(inputText, currentPlatform, select.value);
  });
  section.append(caption, select, start);
  return section;
}

function renderResult(data, fallbackUrl = "") {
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
  if (data.quality?.options?.length) {
    panel.append(renderQualityPicker(data.quality));
  }
  const showCard = outputMode === "card" && cardIndex !== null && media[cardIndex]?.url;
  if (showCard) {
    const figure = makeElement("figure", "card-preview");
    const img = document.createElement("img");
    img.src = media[cardIndex].url;
    img.alt = "卡片预览";
    img.addEventListener("click", () => {
      expandedImage.src = img.src;
      imageDialog.showModal();
    });
    figure.append(img);
    panel.append(figure);
  }
  if (!showCard && data.text && !data.items.some((index) => media[index].text === data.text)) {
    panel.append(makeElement("p", "copy", data.text));
  }
  // 卡片模式：截断时卡片只是预览，完整图文按顺序进合并转发；
  // 未截断时正文已全在卡片里，只补发原图，不再重复文字。
  const truncated = showCard && Boolean(data.card_truncated);
  const visibleIndexes = showCard
    ? data.items.filter(
        (index) => index !== cardIndex && (truncated || media[index]?.kind !== "text"),
      )
    : data.items;
  const showCaptions = !showCard || truncated;
  const items = makeElement("div", "items");
  for (const index of visibleIndexes) renderMedia(index, items, showCaptions);
  if (visibleIndexes.length) {
    const count = visibleIndexes.length;
    if (data.force_merge || count + 1 >= forwardThreshold) {
      const area = makeElement("section", "forward-area");
      const hint = makeElement("p", "forward-hint", "此消息将通过合并转发发送，点击展开预览");
      const box = makeElement("details", "forward-box");
      const summary = makeElement("summary", "forward-summary");
      const icon = makeElement("span", "forward-icon");
      setIcon(icon, "messages");
      const label = makeElement("span", "forward-label");
      const title = makeElement("strong", "", "合并转发内容");
      const meta = makeElement("small", "", `共 ${count} 条内容`);
      label.append(title, meta);
      const chevron = makeElement("span", "forward-chevron");
      setIcon(chevron, "chevron-down");
      summary.append(icon, label, chevron);
      box.append(summary, items);
      area.append(hint, box);
      panel.append(area);
    } else {
      panel.append(items);
    }
  }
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
  if (showingSearchCandidates) return;
  mediaUpdates.length = 0;
  resultContent.replaceChildren(renderResult(resultData, inputText));
  translate(results);
}

function inferInputAction(text = input.value) {
  const value = text.trim();
  if (!value) return "none";
  if (
    /(?:https?:\/\/|www\.)\S+/i.test(value)
    || /(?:^|\s)[\w.-]+\.[a-z]{2,}(?:\/\S*)?/i.test(value)
    || /\b(?:BV[0-9a-z]{10}|av\d+|ac\d+|pid\d+|pixivid\d+)\b/i.test(value)
  ) {
    return "parse";
  }
  return selectedPlatform?.supports_search ? "search" : "none";
}

function updateInputActions() {
  const hasText = Boolean(input.value.trim());
  const defaultAction = inferInputAction();
  const supportsSearch = Boolean(selectedPlatform?.supports_search);
  parseButton.disabled = busy || !hasText;
  platformSearchButton.classList.toggle("is-unavailable", !supportsSearch);
  platformSearchButton.disabled = busy || !hasText || !supportsSearch;
  parseButton.classList.toggle("is-default", defaultAction === "parse");
  platformSearchButton.classList.toggle("is-default", defaultAction === "search");
  input.enterKeyHint = defaultAction === "search" ? "search" : "go";
  input.placeholder = defaultAction === "search" ? t("searchPlaceholder") : t("placeholder");
  actionHint.textContent = !hasText
    ? t("inputHint")
    : defaultAction === "search"
      ? `${t("enterSearchHint")} ${selectedPlatform.display_name}`
      : defaultAction === "parse"
        ? t("enterParseHint")
        : t("noAutomaticAction");
}

function runDefaultAction() {
  const action = inferInputAction();
  if (action === "search") return searchInput();
  if (action === "parse") return parseInput(input.value);
}

async function parseInput(text, platform, quality) {
  if (busy || !text.trim()) return;
  busy = true;
  samples.setBusy(true);
  updateInputActions();
  inputText = text.trim();
  currentPlatform = platform;
  platformSearchResults.hidden = true;
  resultContent.replaceChildren();
  resultData = undefined;
  cardIndex = null;
  mediaUpdates.length = 0;
  updateStatus("parsing");
  try {
    const payload = { text: inputText, mode: outputMode };
    if (platform) payload.platform = platform;
    if (quality) payload.quality = quality;
    const { id } = await bridge.apiPost("parse", payload);
    currentJob = id;
    while (true) {
      const state = await bridge.apiGet("result", { id });
      media = state.media;
      cardIndex = state.card ?? null;
      if (typeof state.forward_threshold === "number") {
        forwardThreshold = state.forward_threshold;
      }
      if (state.result && !resultData) {
        resultData = state.result;
        showResult();
      }
      for (const update of mediaUpdates) update();
      if (state.status === "failed" || state.status === "done") {
        updateStatus(state.error, Boolean(state.error));
        break;
      }
      updateStatus(state.status === "media" ? null : "parsing");
      await new Promise((resolve) => setTimeout(resolve, 400));
    }
  } catch (error) {
    const key = ["invalidInput", "expiredResult", "busy", "unsupported"].includes(error?.message)
      ? error.message : "requestFailed";
    updateStatus(key, true);
  } finally {
    busy = false;
    samples.setBusy(false);
    updateInputActions();
  }
}

async function searchInput() {
  const keyword = input.value.trim();
  if (busy || !keyword || !selectedPlatform?.supports_search) return;
  busy = true;
  samples.setBusy(true);
  updateInputActions();
  searchKeyword = "";
  showingSearchCandidates = true;
  platformSearchResults.hidden = false;
  resultContent.replaceChildren();
  platformSearchResults.replaceChildren(makeElement("p", "status", t("searching")));
  try {
    const items = await bridge.apiPost("search", {
      platform: selectedPlatform.name,
      keyword,
    });
    searchKeyword = keyword;
    resultContent.replaceChildren();
    platformSearchResults.replaceChildren();
    if (!items.length) {
      platformSearchResults.append(makeElement("p", "status", t("noSearchResults")));
      return;
    }
    for (const item of items) {
      const button = makeElement("button", "search-result");
      button.type = "button";
      if (item.thumbnail) {
        const image = makeElement("img", "search-thumbnail");
        image.src = item.thumbnail;
        image.alt = "";
        image.loading = "lazy";
        button.append(image);
      }
      const details = makeElement("span", "search-result-details");
      details.append(makeElement("span", "search-result-title", item.title));
      if (item.subtitle) details.append(makeElement("span", "search-result-subtitle", item.subtitle));
      button.append(details);
      button.addEventListener("click", () => {
        if (busy) return;
        platformSearchResults.hidden = true;
        input.value = item.url;
        showingSearchCandidates = false;
        homeButton.title = t("backToCandidates", locale?.startsWith("zh") ? "返回候选列表" : "Back to search results");
        homeButton.setAttribute("aria-label", homeButton.title);
        updateInputActions();
        parseInput(item.url, selectedPlatform.name);
      });
      platformSearchResults.append(button);
    }
  } catch (error) {
    platformSearchResults.replaceChildren(
      makeElement("p", "status", t(error?.message === "unsupported" ? "unsupported" : "searchFailed")),
    );
  } finally {
    busy = false;
    samples.setBusy(false);
    updateInputActions();
  }
}

homeButton.addEventListener("click", () => {
  if (searchKeyword) {
    showingSearchCandidates = true;
    platformSearchResults.hidden = false;
    resultContent.replaceChildren();
    input.value = searchKeyword;
    homeButton.title = t("home", locale?.startsWith("zh") ? "主页" : "Home");
    homeButton.setAttribute("aria-label", homeButton.title);
  } else if (!busy) {
    showingSearchCandidates = false;
    platformSearchResults.hidden = true;
    resultContent.replaceChildren();
    resultData = undefined;
    currentJob = undefined;
    mediaUpdates.length = 0;
    input.value = "";
    updateStatus(null);
  }
  updateInputActions();
  input.focus();
});

byId("parse-form").addEventListener("submit", (event) => {
  event.preventDefault();
  runDefaultAction();
});

parseButton.addEventListener("click", () => parseInput(input.value));
modeSwitch?.addEventListener("click", (event) => {
  const button = event.target.closest(".mode-option");
  if (!button || busy) return;
  outputMode = button.dataset.mode === "card" ? "card" : "plain";
  for (const option of modeSwitch.querySelectorAll(".mode-option")) {
    option.setAttribute("aria-pressed", String(option === button));
  }
});
platformSearchButton.addEventListener("click", searchInput);

input.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  runDefaultAction();
});

const samples = setupSamples((text, platform) => {
  input.value = text;
  updateInputActions();
  return parseInput(text, platform);
}, (platform) => {
  selectedPlatform = platform;
  platformSearchResults.hidden = true;
  updateInputActions();
});

input.addEventListener("compositionstart", () => { isComposing = true; });
input.addEventListener("compositionend", () => {
  isComposing = false;
  updateInputActions();
});
input.addEventListener("input", (event) => {
  if (isComposing || event.isComposing) return;
  updateInputActions();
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
  homeButton.title = searchKeyword && !showingSearchCandidates
    ? t("backToCandidates", locale.startsWith("zh") ? "返回候选列表" : "Back to search results")
    : t("home", locale.startsWith("zh") ? "主页" : "Home");
  homeButton.setAttribute("aria-label", homeButton.title);
  if (resultData) {
    showResult();
    for (const update of mediaUpdates) update();
  }
  localizeLogin();
  samples.localize();
  updateInputActions();
});
updateStatus("loading");
try {
  await samples.load();
  updateInputActions();
  updateStatus(samples.platform ? null : "noPlatforms");
} catch {
  updateStatus("requestFailed", true);
}
