"use strict";

/** Decides where a link opens. No Electron imports; covered by `node --test`. */

const EXTERNAL_PROTOCOLS = new Set(["http:", "https:", "mailto:"]);

/**
 * "app" for the backend's own pages, "browser" for other web and mail links
 * (documents and chat answers contain them), "nowhere" for anything else
 * (file:, javascript:, custom schemes).
 */
function linkDestination(target, backendUrl) {
  let url;
  try {
    url = new URL(target);
  } catch {
    return "nowhere";
  }
  if (backendUrl && url.origin === new URL(backendUrl).origin) return "app";
  return EXTERNAL_PROTOCOLS.has(url.protocol) ? "browser" : "nowhere";
}

module.exports = { linkDestination };
