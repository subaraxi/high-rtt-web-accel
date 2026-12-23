// ==UserScript==
// @name         High-RTT Image Retry
// @namespace    https://example.com/high-rtt-web-accel
// @version      1.0.0
// @description  Reloads pictures that failed to load, up to 3 times each, instead of leaving an empty box.
// @match        https://*.example.com/*
// @run-at       document-start
// @grant        none
// ==/UserScript==

(function () {
  'use strict';

  const CONFIG = {
    // Hostnames or leading-dot domain suffixes of the media CDNs to retry.
    mediaHostPatterns: ['cdn.example.com', '.media-shard.example.net'],
    // Wait before each reload. The number of entries is the number of reloads.
    // The last one outlasts the ~10 s that systemd-resolved remembers a DNS failure.
    retryDelaysMs: [500, 3000, 12000],
  };

  // <img> -> { url, tries }. Weak, so removed feed items are forgotten.
  const failures = new WeakMap();

  function isMediaUrl(rawUrl) {
    let host;
    try {
      host = new URL(rawUrl).hostname.toLowerCase();
    } catch {
      return false;
    }
    return CONFIG.mediaHostPatterns.some((pattern) =>
      pattern.startsWith('.')
        ? host === pattern.slice(1) || host.endsWith(pattern)
        : host === pattern
    );
  }

  function currentUrl(img) {
    return img.currentSrc || img.src;
  }

  function onError(event) {
    const img = event.target;
    if (!img || img.tagName !== 'IMG') return;
    const url = currentUrl(img);
    if (!isMediaUrl(url)) return;

    const last = failures.get(img);
    const tries = last && last.url === url ? last.tries : 0;
    if (tries >= CONFIG.retryDelaysMs.length) return;
    failures.set(img, { url, tries: tries + 1 });

    setTimeout(() => {
      // The page may have removed the picture or given it a new address meanwhile.
      if (!img.isConnected || currentUrl(img) !== url) return;
      // Assigning the same address again makes the browser request it again.
      img.src = img.src;
    }, CONFIG.retryDelaysMs[tries]);
  }

  // "error" does not bubble, but a capturing listener on document still sees it.
  document.addEventListener('error', onError, true);
})();
