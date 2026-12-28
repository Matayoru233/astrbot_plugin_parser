import { downloadMedia, getComments, getResult, getSearchThumbnail, searchMedia, startParse, translateContent } from "./api.js";
import { renderGallery } from "./gallery.js";
import { setIcon } from "./icons.js";
import { setupPlatformManagement } from "./platforms.js";
import { setupSamples } from "./samples.js";
import { action, bridge, byId, makeElement, mediaUrl, safeUrl, t, translate } from "./ui.js";

const input = byId("source");
const status = byId("status");
const results = byId("results");
const resultContent = byId("result-content");
const imageDialog = byId("image-dialog");
const imageDownloadAction = byId("image-download-action");
const imageDownloadStatus = byId("image-download-status");
const imagePreviewStatus = byId("image-preview-status");
let expandedImage = byId("expanded-image");
const expandedVideo = byId("expanded-video");
const videoFullscreen = byId("video-fullscreen");
const galleryNavigation = byId("gallery-navigation");
const galleryPrevious = byId("gallery-previous");
const galleryNext = byId("gallery-next");
const galleryPosition = byId("gallery-position");
const toast = byId("toast");
const parseButton = byId("parse-button");
const platformSearchButton = byId("platform-search-button");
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
let onDemandTranslation = false;
const translationCache = new Map();
const translatedViews = new WeakSet();
const TRANSLATION_BATCH_SIZE = 64;
const mediaUpdates = [];
let previewItems = [];
let previewPosition = 0;
let previewAlt;
let pendingPreviewImage;
let failedPreviewImageUrl;
let inlinePreviewPlayer;
let pauseGallery;
let selectedPlatform;
let activeSearch;
let showingSearchCandidates = false;
const pendingComments = new WeakSet();
const pageLoads = new WeakMap();
const pageObserver = new IntersectionObserver((entries) => {
  for (const { isIntersecting, target } of entries) {
    if (!isIntersecting || !target.isConnected || !target.classList.contains("awaiting-page")) continue;
    const load = pageLoads.get(target);
    pageObserver.unobserve(target);
    pageLoads.delete(target);
    target.classList.remove("awaiting-page");
    load?.();
  }
});
const searchImageObserver = new IntersectionObserver((entries, observer) => {
  for (const { isIntersecting, target } of entries) {
    if (!isIntersecting) continue;
    observer.unobserve(target);
    getSearchThumbnail(target.dataset.candidateId, target.dataset.kind)
      .then((preview) => {
        const url = mediaUrl(preview);
        if (url) target.src = url;
        else target.remove();
      })
      .catch(() => target.remove());
  }
});
const searchCoverPreviewObserver = new ResizeObserver((entries) => {
  for (const { target, contentRect } of entries) {
    const text = target.firstElementChild;
    const lineHeight = Number.parseFloat(getComputedStyle(text).lineHeight);
    const lines = Math.max(1, Math.floor(contentRect.height / lineHeight));
    text.style.setProperty("--preview-lines", String(lines));
  }
});

function observeNextPage(footer, load) {
  footer.classList.add("awaiting-page");
  pageLoads.set(footer, load);
  pageObserver.observe(footer);
}

function clearPagination(container) {
  for (const footer of container.querySelectorAll(".awaiting-page")) {
    pageObserver.unobserve(footer);
    pageLoads.delete(footer);
    footer.classList.remove("awaiting-page");
  }
}

function setPaginationStatus(feedback, key) {
  if (key) feedback.dataset.i18n = key;
  else delete feedback.dataset.i18n;
  feedback.textContent = key ? t(key) : "";
}

function showPageRetry(footer, load) {
  const button = makeElement("button", "pagination-retry", t("retry"));
  button.type = "button";
  button.dataset.i18n = "retry";
  button.addEventListener("click", () => {
    button.remove();
    load();
  }, { once: true });
  footer.append(button);
}

function updateStatus(key, error = false) {
  statusKey = key;
  status.hidden = !key;
  status.dataset.error = String(error);
  status.textContent = key ? t(key) : "";
}

function formatCompactCount(count) {
  if (!Number.isInteger(count) || count < 10_000) return null;
  const tenths = Math.round(count / 1_000);
  return `${Math.floor(tenths / 10)}.${tenths % 10}w`;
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
    return true;
  } catch {
    return false;
  }
}

function localText(key, className) {
  const node = makeElement("p", className);
  node.dataset.i18n = key;
  return node;
}

function renderArticle(html) {
  const article = makeElement("div", "article-markdown");
  // The server renders Markdown with raw HTML disabled.
  article.innerHTML = html;
  for (const link of article.querySelectorAll("a[href]")) {
    if (safeUrl(link.getAttribute("href"))) {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
  }
  return article;
}

function translationBlock(translation, { markdown = false, className = "" } = {}) {
  const block = makeElement("div", className ? `translation ${className}` : "translation");
  if (markdown && translation.html) {
    block.append(renderArticle(translation.html));
  } else {
    block.append(makeElement("div", "copy", translation.text));
  }
  return block;
}

async function loadTranslations(keys, comments = false) {
  const missing = [...new Set(keys)].filter((key) => key && !translationCache.has(key));
  if (missing.length) {
    const job = currentJob;
    if (!job) throw new Error("expiredResult");
    const batchSize = comments ? missing.length : TRANSLATION_BATCH_SIZE;
    for (let start = 0; start < missing.length; start += batchSize) {
      const chunk = missing.slice(start, start + batchSize);
      try {
        const response = await translateContent(job, chunk, comments);
        if (currentJob !== job) throw new Error("expiredResult");
        for (const [key, value] of Object.entries(response?.translations || {})) {
          translationCache.set(key, value);
        }
        if (response?.too_large) return true;
      } catch (error) {
        if (currentJob !== job || error?.message === "expiredResult") throw error;
        // Keep completed chunks available when a later request fails.
        break;
      }
    }
  }
  return false;
}

function createTranslationButton(view, entries, onToggle) {
  const button = makeElement("button", "translation-toggle");
  button.type = "button";
  const keys = entries.map((entry) => entry.key);
  const setView = (translated) => {
    for (const entry of entries) {
      const translation = translationCache.get(entry.key);
      if (translation) entry.render(translated ? translation : null);
    }
    if (translated) translatedViews.add(view);
    else translatedViews.delete(view);
    button.textContent = t(translated
      ? "showOriginal"
      : keys.some((key) => translationCache.has(key)) ? "showTranslation" : "translate");
  };
  setView(translatedViews.has(view));
  button.addEventListener("click", async () => {
    if (button.disabled) return;
    if (translatedViews.has(view)) {
      setView(false);
      onToggle?.();
      return;
    }
    if (keys.every((key) => translationCache.has(key))) {
      setView(true);
      onToggle?.();
      return;
    }
    const job = currentJob;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    button.setAttribute("aria-label", t("translating"));
    try {
      await loadTranslations(keys);
      if (currentJob !== job) return;
      setView(keys.some((key) => translationCache.has(key)));
      onToggle?.();
      if (keys.some((key) => !translationCache.has(key))) notify("translationFailed");
    } catch (error) {
      if (currentJob === job) {
        if (error?.message === "expiredResult") updateStatus("expiredResult", true);
        else notify("translationFailed");
      }
    } finally {
      button.removeAttribute("aria-busy");
      button.removeAttribute("aria-label");
      button.disabled = false;
    }
  });
  return { button, setView };
}

function createCommentTranslationGroup() {
  const button = makeElement("button", "translation-toggle");
  button.type = "button";
  const entries = [];
  let processedCount = 0;

  function update() {
    button.hidden = !entries.length;
    const showOriginal = entries.some(({ comment }) => translatedViews.has(comment))
      && entries.every(({ comment, key }, index) => translatedViews.has(comment)
        || (index < processedCount && !translationCache.has(key)));
    const cached = entries.every(({ key }) => translationCache.has(key));
    button.textContent = t(showOriginal ? "showOriginal" : cached ? "showTranslation" : "translate");
    return showOriginal;
  }

  button.addEventListener("click", async () => {
    if (button.disabled) return;
    if (update()) {
      for (const entry of entries) entry.setView(false);
      update();
      return;
    }
    const job = currentJob;
    const requested = entries.slice();
    const keys = requested.map(({ key }) => key);
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    button.setAttribute("aria-label", t("translating"));
    try {
      const tooLarge = await loadTranslations(keys, true);
      if (currentJob !== job || !button.isConnected) return;
      if (!tooLarge) processedCount = requested.length;
      for (const { key, setView } of requested) setView(translationCache.has(key));
      if (tooLarge) notify("translationBatchTooLarge");
      else if (keys.some((key) => !translationCache.has(key))) notify("translationFailed");
    } catch (error) {
      if (currentJob === job && button.isConnected) {
        if (error?.message === "expiredResult") updateStatus("expiredResult", true);
        else notify("translationFailed");
      }
    } finally {
      button.removeAttribute("aria-busy");
      button.removeAttribute("aria-label");
      button.disabled = false;
      update();
    }
  });
  return { button, entries, update };
}

function mediaDownloadAction(index) {
  const job = currentJob;
  const name = media[index].name;
  const download = action("download", "download", async () => {
    download.disabled = true;
    imageDownloadStatus.hidden = true;
    try {
      await downloadMedia(job, index, name);
    } catch {
      if (imageDialog.open && imageDownloadAction.contains(download)) {
        imageDownloadStatus.hidden = false;
      } else {
        notify("downloadFailed");
      }
    } finally {
      download.disabled = false;
    }
  });
  return download;
}

function setVideoPageFullscreen(fullscreen) {
  imageDialog.classList.toggle("video-dialog-expanded", fullscreen);
  videoFullscreen.dataset.label = fullscreen ? "exitVideoFullscreen" : "videoFullscreen";
  setIcon(videoFullscreen, fullscreen ? "minimize" : "maximize");
  translate(imageDialog);
}

function updateMediaPreview() {
  const index = previewItems[previewPosition];
  const item = media[index];
  if (!item) return;
  const url = mediaUrl(item);
  const video = item.kind === "video";
  const poster = video ? mediaUrl(media[item.cover]) : "";
  const imageUrl = video ? (url ? "" : poster) : url;
  const videoUrl = video ? url : "";
  videoFullscreen.hidden = !videoUrl;
  const imageReady = imageUrl && expandedImage.getAttribute("src") === imageUrl;
  const imageFailed = imageUrl && failedPreviewImageUrl === imageUrl;
  const loadingImage = imageUrl && !imageReady && !imageFailed;
  const waitingForMedia = item.status === "pending";
  if (loadingImage) {
    if (pendingPreviewImage?.getAttribute("src") !== imageUrl) {
      // Keep the displayed media in place until its replacement can be painted.
      const image = new Image();
      image.src = imageUrl;
      pendingPreviewImage = image;
      image.decode().then(() => {
        if (pendingPreviewImage !== image || !imageDialog.open) return;
        image.id = expandedImage.id;
        expandedImage.replaceWith(image);
        expandedImage = image;
        updateMediaPreview();
      }, () => {
        if (pendingPreviewImage !== image || !imageDialog.open) return;
        failedPreviewImageUrl = imageUrl;
        updateMediaPreview();
      });
    }
  } else {
    pendingPreviewImage = undefined;
  }
  if (!loadingImage && (!waitingForMedia || imageUrl)) {
    if (poster && videoUrl) expandedVideo.poster = poster;
    else expandedVideo.removeAttribute("poster");
    if (expandedVideo.getAttribute("src") !== (videoUrl || null)) {
      expandedVideo.pause();
      if (videoUrl) expandedVideo.src = videoUrl;
      else {
        expandedVideo.removeAttribute("src");
        expandedVideo.load();
      }
    }
    if (imageReady) expandedImage.alt = previewAlt ?? (item.alt || t("image"));
    else expandedImage.removeAttribute("src");
    expandedImage.hidden = !imageReady;
    expandedVideo.hidden = !videoUrl;
  }
  const waiting = waitingForMedia || (loadingImage && expandedImage.hidden && expandedVideo.hidden);
  const unavailable = !url || imageFailed || (videoUrl && expandedVideo.error);
  imagePreviewStatus.hidden = !waiting && !unavailable;
  imagePreviewStatus.textContent = t(waiting ? "loadingMedia" : "previewFailed");
  if (item.status !== "ready") imageDownloadAction.replaceChildren();
  else if (imageDownloadAction.dataset.item !== String(index) || !imageDownloadAction.firstChild) {
    imageDownloadAction.replaceChildren(mediaDownloadAction(index));
    imageDownloadAction.dataset.item = String(index);
    translate(imageDownloadAction);
  }
}

function selectPreview(position) {
  expandedVideo.pause();
  const nextVideo = media[previewItems[position]];
  if (nextVideo?.kind !== "video" && imageDialog.classList.contains("video-dialog-expanded")) {
    setVideoPageFullscreen(false);
  }
  if (nextVideo?.kind === "video" && expandedVideo.getAttribute("src") === mediaUrl(nextVideo)
      && expandedVideo.readyState >= 1) {
    expandedVideo.currentTime = 0;
  }
  previewPosition = position;
  failedPreviewImageUrl = undefined;
  galleryPrevious.disabled = position === 0;
  galleryNext.disabled = position === previewItems.length - 1;
  galleryPosition.textContent = `${position + 1} / ${previewItems.length}`;
  imageDownloadStatus.hidden = true;
  updateMediaPreview();
}

function openMediaPreview(indexes, position = 0, { alt, sourceVideo } = {}) {
  pauseGallery?.();
  previewItems = indexes;
  previewAlt = alt;
  pendingPreviewImage = undefined;
  inlinePreviewPlayer = sourceVideo;
  sourceVideo?.pause();
  expandedImage.hidden = true;
  expandedVideo.hidden = true;
  expandedVideo.volume = sourceVideo?.volume ?? 1;
  expandedVideo.muted = sourceVideo?.muted ?? false;
  expandedVideo.defaultPlaybackRate = sourceVideo?.playbackRate ?? 1;
  const isGallery = indexes.length > 1;
  galleryNavigation.hidden = !isGallery;
  imageDialog.classList.toggle("image-gallery-dialog", isGallery);
  selectPreview(position);
  imageDialog.showModal();
  if (sourceVideo) {
    expandedVideo.currentTime = sourceVideo.ended ? 0 : sourceVideo.currentTime;
    expandedVideo.playbackRate = sourceVideo.playbackRate;
    expandedVideo.play().catch(() => {});
  }
}

function renderMedia(index, parent, stickerText = null) {
  const container = makeElement("div", stickerText === null ? "item" : "item comment-sticker-block");
  container.dataset.mediaIndex = String(index);
  parent.append(container);
  const item = media[index];
  if (item.kind === "gallery") {
    mediaUpdates.push(renderGallery(item, container, (entry) => media[entry], openMediaPreview, (pause) => {
      if (pauseGallery !== pause) pauseGallery?.();
      pauseGallery = pause;
    }));
    return;
  }
  if (item.kind === "post_reference") {
    const section = makeElement("section", "repost");
    if (item.relation !== "quote") {
      const title = makeElement("h3");
      title.dataset.i18n = item.relation;
      section.append(title);
    }
    section.append(renderResult(item.post));
    container.append(section);
    return;
  }
  if (item.kind === "live_room") {
    container.append(makeElement("p", "copy", t({
      live: "roomLive", offline: "roomOffline", ended: "roomEnded"
    }[item.live_status] ?? "roomUnknown")));
    const viewers = item.viewer_count?.toLocaleString(locale) ?? item.viewer_label;
    for (const [label, value] of [
      ["roomViewers", viewers],
      ["roomCategories", item.categories.join(" / ")],
      ["roomTags", item.tags.join(" · ")]
    ]) {
      if (value) container.append(makeElement("p", "copy", t(label) + " " + value));
    }
    for (const preview of [item.cover, item.keyframe]) {
      if (Number.isInteger(preview)) renderMedia(preview, container);
    }
    return;
  }
  if (item.kind === "link") {
    if (Number.isInteger(item.cover)) renderMedia(item.cover, container);
    const url = safeUrl(item.link_url);
    const label = item.title || item.link_url;
    const heading = makeElement("p", "copy");
    if (url) {
      const link = makeElement("a", "", label);
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      heading.append(link);
    } else {
      heading.textContent = label;
    }
    container.append(heading);
    if (item.description) container.append(makeElement("p", "copy", item.description));
    return;
  }
  if (item.kind === "markdown") {
    container.append(renderArticle(item.html));
    return;
  }
  if (item.text) container.append(makeElement("p", "copy", item.text));
  if (item.kind === "text") return;

  const fallback = stickerText === null ? null : makeElement("span", "", stickerText);
  const body = makeElement("figure", "media");
  if (fallback) {
    body.hidden = true;
    container.append(fallback);
  }
  container.append(body);
  if (item.description_html) {
    container.append(renderArticle(item.description_html));
  } else if (item.description) {
    container.append(makeElement(
      "p", item.kind === "image" ? "copy image-description" : "copy", item.description
    ));
  }
  if (item.ai_summary) {
    const section = makeElement("section");
    section.append(makeElement("h3", "", t("videoAiSummary")));
    section.append(makeElement("p", "copy", item.ai_summary));
    container.append(section);
  }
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
      if (fallback) {
        fallback.hidden = false;
        body.hidden = true;
        if (!url) return;
      }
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

      const download = mediaDownloadAction(index);
      if (url && item.kind === "image") {
        const expand = makeElement("button", "image-preview");
        expand.type = "button";
        expand.dataset.label = "preview";
        const image = makeElement("img");
        if (fallback) image.alt = stickerText;
        else if (item.alt) image.alt = item.alt;
        else image.dataset.label = "image";
        expand.append(image);
        expand.addEventListener("click", () => openMediaPreview([index], 0, { alt: fallback ? stickerText : undefined }));
        image.addEventListener("error", () => {
          if (fallback) {
            fallback.hidden = false;
            body.hidden = true;
            return;
          }
          preview.hidden = false;
          expand.hidden = true;
          body.append(download);
          translate(body);
        });
        if (fallback) {
          image.addEventListener("load", () => {
            fallback.hidden = true;
            body.hidden = false;
          });
        }
        image.src = url;
        body.append(expand);
      } else if (url && (item.kind === "video" || item.kind === "audio")) {
        player = makeElement(item.kind);
        player.controls = true;
        player.setAttribute("controlslist", "nodownload");
        if (item.kind === "video") player.playsInline = true;
        player.preload = "metadata";
        player.src = url;
        player.addEventListener("play", () => pauseGallery?.());
        player.addEventListener("error", () => { preview.hidden = false; });
        const controls = makeElement("div", item.kind === "video" ? "media-controls video-controls" : "media-controls");
        controls.append(player);
        if (item.kind === "video") {
          const actions = makeElement("div", "video-actions");
          const expand = action("openVideoPlayer", "external-link", () => openMediaPreview([index], 0, { sourceVideo: player }));
          expand.setAttribute("aria-haspopup", "dialog");
          expand.setAttribute("aria-controls", imageDialog.id);
          actions.append(expand, download);
          controls.append(actions);
        } else {
          controls.append(download);
        }
        body.append(controls);
      }
      body.append(preview);
      if (!url || item.kind === "file") body.append(download);
      translate(body);
    }
    if (player?.tagName === "VIDEO") {
      if (poster && player.getAttribute("poster") !== poster) player.poster = poster;
    }
  });
}

function appendAvatar(parent, index) {
  if (Number.isInteger(index)) {
    const avatar = makeElement("img", "avatar");
    avatar.alt = "";
    avatar.hidden = true;
    mediaUpdates.push(() => {
      const url = mediaUrl(media[index]);
      if (url && avatar.getAttribute("src") !== url) {
        avatar.src = url;
        avatar.hidden = false;
      }
    });
    avatar.addEventListener("error", () => { avatar.hidden = true; });
    parent.append(avatar);
  }
}

function renderComment(comment, translationGroup, parent = null) {
  const row = makeElement("li", "comment");
  const avatar = makeElement("span", "comment-avatar");
  avatar.setAttribute("aria-hidden", "true");
  setIcon(avatar, "user-round");
  appendAvatar(avatar, comment.avatar);
  const content = makeElement("div", "comment-content");
  row.append(avatar, content);
  if (comment.author) content.append(makeElement("strong", "comment-author", comment.author));
  const bodyStart = content.children.length;

  const details = makeElement("div", "comment-details");
  if (comment.pinned) {
    const pin = makeElement("span", "comment-detail");
    setIcon(pin, "pin");
    pin.append(t("commentPinned"));
    details.append(pin);
  }
  if (comment.timestamp_display) {
    const date = new Date(comment.timestamp * 1000);
    let label = comment.timestamp_display;
    if (Array.isArray(label)) {
      const [amount, unit] = label;
      const numeric = unit === "day" && amount === 1 ? "auto" : "always";
      label = unit === "second" ? t("commentJustNow")
        : new Intl.RelativeTimeFormat(locale, { numeric }).format(-amount, unit);
    }
    const time = makeElement("time", "", label);
    time.title = date.toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" });
    time.dateTime = date.toISOString();
    details.append(time);
  }
  const location = comment.location?.trim().replace(/^IP\s*属地\s*[:：]\s*/i, "");
  if (location) details.append(makeElement("span", "", location));
  const device = comment.device?.trim();
  if (device) details.append(makeElement("span", "", device));
  if (comment.author_liked) details.append(makeElement("span", "", t("commentAuthorLiked")));
  if (comment.author_replied) details.append(makeElement("span", "", t("commentAuthorReplied")));
  if (comment.reply_count > 0) {
    const label = t(comment.reply_count === 1 ? "commentOneReply" : "commentReplies");
    details.append(makeElement("span", "", label.replace("{count}", comment.reply_count.toLocaleString(locale))));
  }
  if (comment.like_count > 0) {
    const likes = makeElement("span", "comment-detail");
    setIcon(likes, "heart");
    likes.append(comment.like_count.toLocaleString(locale));
    likes.dataset.label = "commentLikes";
    likes.setAttribute("role", "group");
    details.append(likes);
  }

  let body = makeElement("div", "copy comment-copy");
  const translationKey = onDemandTranslation && comment.translation_key;
  const originalText = [];
  const target = comment.reply_name?.trim();
  const repliesToRoot = comment.reply_id != null && comment.reply_id === parent?.source_id;
  if (target && !repliesToRoot && !comment.contents[0]?.text?.trimStart().startsWith("@" + target)) {
    body.append(makeElement("span", "comment-mention", "@" + target + " "));
  }
  for (const part of comment.contents) {
    const picture = !part.layout && media[part.media]?.kind === "image";
    const className = picture ? "comment-pictures" : "copy comment-copy";
    if (body.className !== className) {
      if (body.childNodes.length) content.append(body);
      body = makeElement("div", className);
    }
    if (part.layout === "inline") {
      const sticker = makeElement("img", "comment-sticker");
      sticker.alt = part.text;
      sticker.hidden = true;
      const fallback = makeElement("span", "", part.text);
      sticker.addEventListener("load", () => {
        sticker.hidden = false;
        fallback.hidden = true;
      });
      sticker.addEventListener("error", () => {
        sticker.hidden = true;
        fallback.hidden = false;
      });
      mediaUpdates.push(() => {
        const url = mediaUrl(media[part.media]);
        if (url && sticker.getAttribute("src") !== url) sticker.src = url;
      });
      body.append(sticker, fallback);
    } else if (Number.isInteger(part.media)) {
      renderMedia(part.media, body, part.layout === "block" ? part.text : null);
    } else if (translationKey) {
      const text = makeElement("span", "comment-original-text", part.text);
      originalText.push(text);
      body.append(text);
    } else {
      body.append(part.text);
    }
  }
  if (body.childNodes.length) content.append(body);
  if (translationKey) {
    let block;
    const { button, setView } = createTranslationButton(comment, [{
      key: translationKey,
      render(translation) {
        if (translation && !block) {
          block = translationBlock(translation, { className: "comment-translation" });
          if (originalText.length) originalText[0].before(block);
          else content.insertBefore(block, content.children[bodyStart] ?? null);
        }
        for (const text of originalText) text.hidden = Boolean(translation);
        if (block) block.hidden = !translation;
      },
    }], translationGroup.update);
    details.append(button);
    translationGroup.entries.push({ comment, key: translationKey, setView });
  }
  if (details.childNodes.length) content.append(details);
  if (comment.replies?.length) {
    const replyList = makeElement("ul", "comments-list comment-replies");
    for (const reply of comment.replies) replyList.append(renderComment(reply, translationGroup, comment));
    content.append(replyList);
  }
  return row;
}

function renderResult(data, fallbackUrl = "") {
  const panel = makeElement("article", "result");
  const heading = makeElement("header", "result-heading");
  if (data.title) heading.append(makeElement("h2", "", data.title));
  const byline = makeElement("div", "byline");
  appendAvatar(byline, data.author?.avatar);
  if (data.author?.name) byline.append(makeElement("span", "", data.author.name));
  if (typeof data.timestamp === "number") {
    const date = new Date(data.timestamp * 1000);
    if (!Number.isNaN(date.getTime())) byline.append(makeElement("time", "", date.toLocaleString(locale)));
  }
  const original = safeUrl(data.url) || safeUrl(fallbackUrl.match(/https?:\/\/[^\s<>"'，。]+/)?.[0]);
  if (original) {
    const share = makeElement("span", "share-control");
    const feedback = makeElement("span", "share-feedback");
    feedback.setAttribute("role", "status");
    let feedbackTimer;
    const button = action("shareLink", "share-2", async () => {
      feedback.textContent = t(await copy(original) ? "copied" : "copyFailed");
      const { left, width } = share.getBoundingClientRect();
      const feedbackWidth = feedback.offsetWidth;
      const centeredLeft = left + (width - feedbackWidth) / 2;
      const maxLeft = document.documentElement.clientWidth - feedbackWidth - 8;
      feedback.style.left = `${Math.max(8, Math.min(centeredLeft, maxLeft)) - left}px`;
      clearTimeout(feedbackTimer);
      feedbackTimer = setTimeout(() => { feedback.textContent = ""; }, 2500);
    });
    share.append(button, feedback);
    byline.append(share);
  }

  panel.append(heading);
  if (data.quality?.options?.length) {
    // Music links: the parser asks for a quality first, so offer it here.
    const picker = makeElement("label", "quality-picker", t("qualityLabel", "音质"));
    const select = makeElement("select", "quality-select");
    for (const option of data.quality.options) {
      const item = makeElement("option", "", option.label);
      item.value = option.key;
      if (option.key === data.quality.selected) item.selected = true;
      select.append(item);
    }
    select.addEventListener("change", () => {
      if (!busy) parseInput(inputText, resultData?.platform?.name, undefined, select.value);
    });
    picker.append(select);
    panel.append(picker);
  }
  const items = makeElement("div", "items");
  if (Number.isInteger(data.cover) && !data.items.some((index) =>
    index === data.cover || media[index]?.items?.includes(data.cover))) {
    renderMedia(data.cover, items);
  }
  for (const index of data.items) renderMedia(index, items);
  if (items.hasChildNodes()) panel.append(items);

  const translatable = [];
  if (onDemandTranslation) {
    for (const container of items.children) {
      const item = media[container.dataset.mediaIndex];
      if (!item?.translation_key || !["text", "markdown"].includes(item.kind)) continue;
      const original = [...container.childNodes];
      let block;
      translatable.push({
        key: item.translation_key,
        render(translation) {
          if (translation) block ??= translationBlock(translation, { markdown: item.kind === "markdown" });
          container.replaceChildren(...(translation ? [block] : original));
        },
      });
    }
  }
  if (translatable.length) byline.append(createTranslationButton(data, translatable).button);
  if (byline.childNodes.length) heading.append(byline);

  const stats = makeElement("div", "post-stats");
  const interactions = makeElement("div", "post-interactions");
  let hasCount = false;
  for (const [field, key, icon] of [
    ["view_count", "postViews", "eye"],
    ["like_count", "postLikes", "heart"],
    ["favorite_count", "postFavorites", "star"],
    ["share_count", "postShares", "share-2"],
  ]) {
    const count = data[field];
    const value = formatCompactCount(count)
      ?? data.approximate_counts?.[field]
      ?? (Number.isInteger(count) ? count.toLocaleString(locale) : null);
    hasCount ||= value !== null;
    const isView = field === "view_count";
    const metric = makeElement("span", isView ? "post-interaction post-views" : "post-interaction");
    setIcon(metric, icon);
    if (value !== null && count !== 0) metric.append(value);
    metric.dataset.label = key;
    metric.setAttribute("role", "group");
    (isView ? stats : interactions).append(metric);
  }
  if (!hasCount) stats.replaceChildren();
  const device = data.device?.trim();
  if (device) stats.append(makeElement("span", "post-device", device));
  if (hasCount) stats.append(interactions);
  if (hasCount || device) panel.append(stats);

  const comments = data.comments ?? [];
  if (data.comment_preview_limit !== 0 && (comments.length || data.comment_cursor || data.comment_state)) {
    const section = makeElement("section", "comments");
    section.setAttribute("aria-label", t("comments"));
    const commentHeading = makeElement("h3");
    const label = makeElement("span");
    label.dataset.i18n = "comments";
    commentHeading.append(label);
    const count = makeElement("span", "comment-count");
    if (Number.isInteger(data.comment_count)) count.textContent = data.comment_count.toLocaleString(locale);
    commentHeading.append(count);
    const translationGroup = createCommentTranslationGroup();
    commentHeading.append(translationGroup.button);
    const list = makeElement("ul", "comments-list");
    const appendComments = (items) => {
      for (const comment of items) {
        list.append(renderComment(comment, translationGroup));
      }
      translationGroup.update();
    };
    let visible = data.visible_comments ?? (data.comment_preview_limit ?? comments.length);
    appendComments(comments.slice(0, visible));
    section.append(commentHeading, list);
    const controls = makeElement("div", "pagination-actions");
    const feedback = makeElement("span", "status");
    feedback.setAttribute("role", "status");
    controls.append(feedback);
    section.append(controls);
    async function loadMoreComments() {
      if (!section.isConnected) return;
      if (visible < comments.length) {
        appendComments(comments.slice(visible));
        visible = data.visible_comments = comments.length;
        translate(section);
        for (const update of mediaUpdates) update();
        updateCommentPagination();
        return;
      }
      const job = currentJob;
      const cursor = data.comment_cursor;
      if (!job || !cursor || pendingComments.has(data)) return;
      pendingComments.add(data);
      data.comment_error = null;
      setPaginationStatus(feedback, "loadingComments");
      let added;
      try {
        const response = await getComments(job, cursor);
        if (currentJob !== job || data.comment_cursor !== cursor) return;
        if (typeof response.translation_on_demand === "boolean") {
          onDemandTranslation = response.translation_on_demand;
        }
        mergeMedia(response.media);
        added = response.comments;
        comments.push(...added);
        data.comments = comments;
        data.visible_comments = comments.length;
        data.comment_cursor = response.next_cursor;
        if (Number.isInteger(response.comment_count)) data.comment_count = response.comment_count;
        data.comment_state = response.next_cursor ? null : response.first_page_only
          ? "commentPreviewOnly" : comments.length ? "commentsFinished" : "noComments";
      } catch (error) {
        if (currentJob !== job) return;
        data.comment_error = ["expiredResult", "loginRequired"].includes(error?.message)
          ? error.message : "commentsFailed";
      } finally {
        pendingComments.delete(data);
      }
      if (!section.isConnected) {
        if (resultContent.hasChildNodes() && !showingSearchCandidates) showResult();
        return;
      }
      if (added) {
        appendComments(added);
        visible = data.visible_comments;
        if (Number.isInteger(data.comment_count)) count.textContent = data.comment_count.toLocaleString(locale);
        translate(section);
        for (const update of mediaUpdates) update();
      }
      updateCommentPagination();
    }

    function updateCommentPagination() {
      if (pendingComments.has(data)) {
        setPaginationStatus(feedback, "loadingComments");
      } else if (data.comment_error) {
        setPaginationStatus(feedback, data.comment_error);
        if (data.comment_error !== "expiredResult") showPageRetry(controls, loadMoreComments);
      } else {
        setPaginationStatus(feedback, data.comment_state);
        if (visible < comments.length || data.comment_cursor) {
          observeNextPage(controls, loadMoreComments);
        }
      }
    }
    updateCommentPagination();
    panel.append(section);
  }
  return panel;
}

function resetResultView() {
  pauseGallery?.();
  pauseGallery = undefined;
  if (imageDialog.open) imageDialog.close();
  clearPagination(resultContent);
  mediaUpdates.length = 0;
}

function showResult() {
  if (showingSearchCandidates) return;
  resetResultView();
  resultContent.replaceChildren(renderResult(resultData, inputText));
  translate(results);
}

function mergeMedia(items) {
  for (const [index, item] of items.entries()) {
    if (!media[index] || media[index].status === "pending" || item.status !== "pending") {
      media[index] = item;
    }
  }
  if (imageDialog.open) updateMediaPreview();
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
}

function runDefaultAction() {
  const action = inferInputAction();
  if (action === "search") return searchInput();
  if (action === "parse") return parseInput(input.value);
}

async function parseInput(text, platform, candidateId, quality) {
  if (busy || !text.trim()) return;
  busy = true;
  samples.setBusy(true);
  updateInputActions();
  inputText = text.trim();
  showingSearchCandidates = false;
  platformSearchResults.hidden = true;
  resetResultView();
  resultContent.replaceChildren();
  window.scrollTo(0, 0);
  currentJob = undefined;
  resultData = undefined;
  media = [];
  onDemandTranslation = false;
  translationCache.clear();
  updateStatus("parsing");
  try {
    const { id } = await startParse({ text: inputText, platform, candidateId, quality });
    currentJob = id;
    while (true) {
      const state = await getResult(id);
      mergeMedia(state.media);
      if (typeof state.translation_on_demand === "boolean") {
        onDemandTranslation = state.translation_on_demand;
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
  const platform = selectedPlatform;
  if (busy || !keyword || !platform?.supports_search) return;
  const search = { platform, keyword, items: [], seenPages: new Set() };
  activeSearch = search;
  showingSearchCandidates = true;
  searchImageObserver.disconnect();
  searchCoverPreviewObserver.disconnect();
  clearPagination(platformSearchResults);
  platformSearchResults.classList.remove("text-results");
  platformSearchResults.hidden = false;
  resetResultView();
  resultContent.replaceChildren();
  window.scrollTo(0, 0);
  resultData = undefined;
  currentJob = undefined;
  updateStatus(null);
  await loadSearchPage(search, 1);
}

async function loadSearchPage(search, page) {
  if (activeSearch !== search || (page === 1 && busy)) return;
  if (page === 1) {
    busy = true;
    samples.setBusy(true);
    updateInputActions();
  }
  const footer = makeElement("div", "pagination-actions");
  const feedback = makeElement("span", "status");
  setPaginationStatus(feedback, "searching");
  feedback.setAttribute("role", "status");
  footer.append(feedback);
  platformSearchResults.querySelector(".pagination-actions")?.remove();
  if (page === 1) platformSearchResults.replaceChildren();
  platformSearchResults.append(footer);
  try {
    const { items, next_page } = await searchMedia(search.platform.name, search.keyword, page);
    if (activeSearch !== search) return;
    const identity = (item) => item.url || item.source_id || item.candidate_id;
    const signature = JSON.stringify(items.map(identity));
    const nextPage = search.seenPages.has(signature) ? null : next_page;
    search.seenPages.add(signature);
    const seen = new Set(search.items.map(identity));
    const added = items.filter((item) => {
      const key = identity(item);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
    const start = search.items.length;
    search.items.push(...added);
    const textOnly = !search.items.some((item) => item.cover);
    footer.remove();
    if (start && textOnly !== platformSearchResults.classList.contains("text-results")) {
      searchImageObserver.disconnect();
      searchCoverPreviewObserver.disconnect();
      platformSearchResults.replaceChildren();
      appendSearchResults(search.items, 0, textOnly);
    } else {
      appendSearchResults(added, start, textOnly);
    }
    platformSearchResults.append(footer);
    setPaginationStatus(feedback, nextPage ? null : search.items.length ? "searchFinished" : "noSearchResults");
    if (nextPage) observeNextPage(footer, () => loadSearchPage(search, nextPage));
  } catch (error) {
    if (activeSearch !== search) return;
    setPaginationStatus(feedback, error?.message === "unsupported" ? "unsupported" : "searchFailed");
    showPageRetry(footer, () => loadSearchPage(search, page));
  } finally {
    if (page === 1) {
      busy = false;
      samples.setBusy(false);
      updateInputActions();
    }
  }
}

function appendSearchResults(items, start, textOnly) {
  const compactCount = new Intl.NumberFormat(locale, {
    notation: "compact",
    maximumFractionDigits: 1,
  });
  platformSearchResults.classList.toggle("text-results", textOnly);
  for (const [index, item] of items.entries()) {
    const button = makeElement("button", "search-result");
    button.type = "button";
    const title = item.title?.trim();
    const summary = item.summary?.trim();
    const coverSummary = summary !== title ? summary : "";
    const coverText = !textOnly && !item.cover ? coverSummary || title : "";
    if (textOnly) {
      button.append(makeElement("span", "search-result-number", String(start + index + 1)));
    }
    const counts = [
      [item.view_count, "searchPlays", "video-play"],
      [item.like_count, "postLikes", "heart"],
    ].filter(([value]) => Number.isInteger(value) && value > 0);
    let duration = "";
    if (item.duration > 0) {
      const minutes = Math.floor(item.duration / 60);
      const seconds = String(item.duration % 60).padStart(2, "0");
      const hours = Math.floor(minutes / 60);
      duration = hours
        ? `${hours}:${String(minutes % 60).padStart(2, "0")}:${seconds}`
        : `${minutes}:${seconds}`;
    }
    if (!textOnly) {
      const cover = makeElement("span", "search-result-cover");
      if (coverText) {
        cover.classList.add("text-cover");
        const preview = makeElement("span", "search-cover-preview");
        const text = makeElement("span", "search-cover-preview-text", coverText);
        if (!coverSummary) text.classList.add("search-cover-preview-title");
        preview.append(text);
        cover.append(preview);
        searchCoverPreviewObserver.observe(preview);
      } else {
        const placeholder = makeElement("span", "search-cover-placeholder");
        setIcon(placeholder, "image");
        cover.append(placeholder);
      }
      if (item.cover) {
        const image = makeElement("img", "search-thumbnail");
        image.alt = "";
        image.loading = "lazy";
        image.dataset.candidateId = item.candidate_id;
        image.addEventListener("load", () => image.classList.add("is-loaded"), { once: true });
        image.addEventListener("error", () => image.remove(), { once: true });
        cover.append(image);
        searchImageObserver.observe(image);
      }
      if (counts.length || duration) {
        const overlay = makeElement("span", "search-cover-stats");
        if (counts.length) {
          const metrics = makeElement("span", "search-cover-counts");
          for (const [value, label, icon] of counts) {
            const metric = makeElement("span", "search-cover-count");
            setIcon(metric, icon);
            metric.append(formatCompactCount(value) ?? compactCount.format(value));
            metric.title = `${value.toLocaleString(locale)} ${t(label)}`;
            metrics.append(metric);
          }
          overlay.append(metrics);
        }
        if (duration) overlay.append(makeElement("span", "search-cover-duration", duration));
        cover.append(overlay);
      }
      button.append(cover);
    }
    const details = makeElement("span", "search-result-details");
    if (!coverText || (coverSummary && title)) {
      details.append(makeElement("span", "search-result-title", item.title));
    }
    if (textOnly && item.summary) {
      details.append(makeElement("span", "search-result-summary", item.summary));
    }
    const subtitle = [
      item.author?.name,
      ...(textOnly
        ? [duration, ...counts.map(([value, label]) => `${formatCompactCount(value) ?? value.toLocaleString(locale)} ${t(label)}`)]
        : [coverText ? "" : item.summary]),
    ].filter(Boolean).join(" · ");
    if (subtitle) {
      const byline = makeElement("span", "search-result-byline");
      if (item.author?.name && item.author.avatar) {
        const avatar = makeElement("img", "search-result-avatar");
        avatar.alt = "";
        avatar.loading = "lazy";
        avatar.dataset.candidateId = item.candidate_id;
        avatar.dataset.kind = "avatar";
        avatar.addEventListener("error", () => avatar.remove(), { once: true });
        byline.append(avatar);
        searchImageObserver.observe(avatar);
      }
      byline.append(makeElement("span", "search-result-subtitle", subtitle));
      details.append(byline);
    }
    button.append(details);
    button.addEventListener("click", () => {
      if (busy) return;
      if (activeSearch) activeSearch.scrollTop = window.scrollY;
      platformSearchResults.hidden = true;
      input.value = item.url;
      showingSearchCandidates = false;
      homeButton.title = t("backToCandidates");
      homeButton.setAttribute("aria-label", homeButton.title);
      updateInputActions();
      parseInput(item.url, item.platform.name, item.candidate_id);
    });
    platformSearchResults.append(button);
  }
}

homeButton.addEventListener("click", () => {
  if (activeSearch) {
    resetResultView();
    showingSearchCandidates = true;
    platformSearchResults.hidden = false;
    resultContent.replaceChildren();
    input.value = activeSearch.keyword;
    window.scrollTo(0, activeSearch.scrollTop ?? 0);
    homeButton.title = t("home");
    homeButton.setAttribute("aria-label", homeButton.title);
  } else if (!busy) {
    resetResultView();
    showingSearchCandidates = false;
    platformSearchResults.hidden = true;
    resultContent.replaceChildren();
    resultData = undefined;
    currentJob = undefined;
    input.value = "";
    updateStatus(null);
  }
  updateInputActions();
  input.focus({ preventScroll: true });
});

byId("parse-form").addEventListener("submit", (event) => {
  event.preventDefault();
  runDefaultAction();
});

parseButton.addEventListener("click", () => parseInput(input.value));
platformSearchButton.addEventListener("click", searchInput);

input.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  if (!event.shiftKey) runDefaultAction();
});

const samples = setupSamples((text, platform) => {
  input.value = text.replace(/\r\n?|\n/g, " ");
  updateInputActions();
  return parseInput(text, platform);
}, (platform) => {
  selectedPlatform = platform;
  activeSearch = undefined;
  showingSearchCandidates = false;
  clearPagination(platformSearchResults);
  searchImageObserver.disconnect();
  searchCoverPreviewObserver.disconnect();
  platformSearchResults.hidden = true;
  updateInputActions();
});

const localizePlatformManagement = setupPlatformManagement(async () => {
  await samples.load();
  if (!busy && !resultData && (!statusKey || statusKey === "noPlatforms")) {
    updateStatus(samples.platform ? null : "noPlatforms");
  }
});

input.addEventListener("compositionstart", () => { isComposing = true; });
input.addEventListener("compositionend", () => {
  isComposing = false;
  updateInputActions();
});
input.addEventListener("input", (event) => {
  if (isComposing || event.isComposing) return;
  // Keep pasted share text on one line without joining a URL to adjacent words.
  const value = input.value;
  if (value.includes("\n")) input.setRangeText(value.replaceAll("\n", " "), 0, value.length, "preserve");
  updateInputActions();
});

for (const node of document.querySelectorAll("[data-icon]")) setIcon(node, node.dataset.icon);
for (const node of document.querySelectorAll("[data-close]")) {
  node.addEventListener("click", () => byId(node.dataset.close).close());
}
galleryPrevious.addEventListener("click", () => selectPreview(previewPosition - 1));
galleryNext.addEventListener("click", () => selectPreview(previewPosition + 1));
videoFullscreen.addEventListener("click", async () => {
  if (imageDialog.classList.contains("video-dialog-expanded")) {
    setVideoPageFullscreen(false);
    return;
  }
  try {
    if (document.fullscreenEnabled && expandedVideo.requestFullscreen) {
      await expandedVideo.requestFullscreen();
      return;
    }
    if (expandedVideo.webkitSupportsFullscreen && expandedVideo.webkitEnterFullscreen) {
      expandedVideo.webkitEnterFullscreen();
      return;
    }
  } catch {
    // Use the available page area when the browser rejects native fullscreen.
  }
  if (imageDialog.open && !videoFullscreen.hidden) setVideoPageFullscreen(true);
});
imageDialog.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && imageDialog.classList.contains("video-dialog-expanded")) {
    event.preventDefault();
    setVideoPageFullscreen(false);
    return;
  }
  if (previewItems.length < 2 || event.target === expandedVideo) return;
  if (event.key === "ArrowLeft" && !galleryPrevious.disabled) galleryPrevious.click();
  else if (event.key === "ArrowRight" && !galleryNext.disabled) galleryNext.click();
  else return;
  event.preventDefault();
});
expandedVideo.addEventListener("error", updateMediaPreview);
imageDialog.addEventListener("close", () => {
  if (imageDialog.open) return;
  previewItems = [];
  pendingPreviewImage = undefined;
  expandedImage.removeAttribute("src");
  expandedImage.hidden = true;
  expandedVideo.pause();
  if (inlinePreviewPlayer?.isConnected && expandedVideo.readyState >= 1) {
    inlinePreviewPlayer.currentTime = expandedVideo.currentTime;
  }
  inlinePreviewPlayer = undefined;
  expandedVideo.removeAttribute("src");
  expandedVideo.load();
  expandedVideo.hidden = true;
  if (imageDialog.classList.contains("video-dialog-expanded")) setVideoPageFullscreen(false);
  imageDownloadAction.replaceChildren();
});

await bridge.ready();
bridge.onContext((context) => {
  const nextLocale = context?.locale || "zh-CN";
  if (locale === nextLocale) return;
  locale = nextLocale;
  document.documentElement.lang = locale;
  document.title = t("title");
  translate();
  if (statusKey) status.textContent = t(statusKey);
  homeButton.title = activeSearch && !showingSearchCandidates
    ? t("backToCandidates")
    : t("home");
  homeButton.setAttribute("aria-label", homeButton.title);
  if (resultData) {
    showResult();
    for (const update of mediaUpdates) update();
  }
  localizePlatformManagement();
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
