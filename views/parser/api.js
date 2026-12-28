const bridge = window.AstrBotPluginView;

export function startParse({ text, platform, candidateId, quality }) {
  const payload = { text };
  if (platform) payload.platform = platform;
  if (candidateId) payload.candidate_id = candidateId;
  if (quality) payload.quality = quality;
  return bridge.apiPost("parse", payload);
}

export function getResult(id) {
  return bridge.apiGet("result", { id });
}

export function searchMedia(platform, keyword, page) {
  return bridge.apiPost("search", { platform, keyword, page });
}

export function getComments(id, cursor) {
  return bridge.apiGet("comments", { id, cursor });
}

export function translateContent(id, keys, comments = false) {
  return bridge.apiPost("translate", comments ? { id, keys, comments } : { id, keys });
}

export function getSearchThumbnail(candidateId, kind) {
  const query = { id: candidateId };
  if (kind) query.kind = kind;
  return bridge.apiGet("search/thumbnail", query);
}

export function downloadMedia(id, item, filename) {
  return bridge.download("media/download", { id, item }, filename);
}

export function listPlatforms({ includeDisabled = false } = {}) {
  return includeDisabled
    ? bridge.apiGet("platforms", { include_disabled: "1" })
    : bridge.apiGet("platforms");
}

export function listSamples() {
  return bridge.apiGet("samples");
}

export function setPlatformEnabled(platform, enabled) {
  return bridge.apiPost("platforms/config", { platform, enabled });
}

export function setPlatformCookies(platform, cookies) {
  return bridge.apiPost("platforms/config", { platform, cookies });
}

export function checkLogin(platform) {
  return bridge.apiPost("login/check", { platform });
}

export function subscribeLogin(platform, handlers) {
  return bridge.subscribeSSE("login", handlers, { platform });
}

export function unsubscribeLogin(id) {
  return bridge.unsubscribeSSE(id);
}
