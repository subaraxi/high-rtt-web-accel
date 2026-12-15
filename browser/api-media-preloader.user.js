// ==UserScript==
// @name         High-RTT API Media Preloader
// @namespace    https://example.com/high-rtt-web-accel
// @version      1.1.0
// @description  Pre-warms TLS origins, extracts media URLs from SPA API JSON before Virtual DOM mount, decodes images off-main-thread while yielding during scroll, and pre-warms normalized full-size assets with high-priority fetch on detail link hover intent.
// @match        https://*.example.com/*
// @run-at       document-start
// @grant        none
// ==/UserScript==

(function () {
  'use strict';

  const CONFIG = {
    // Substrings identifying SPA API endpoints that return media metadata JSON.
    apiPathSubstrings: ['/api/', '/feed/', '/graphql'],

    // Hostnames or leading-dot domain suffixes of media CDNs to pre-fetch.
    mediaHostPatterns: ['cdn.example.com', '.media-shard.example.net'],

    // Static origins to preconnect immediately at document-start.
    preconnectOrigins: [
      'https://cdn.example.com',
      'https://a.media-shard.example.net',
      'https://b.media-shard.example.net',
    ],

    // Allowed image path extensions for extracted media URLs.
    mediaExtensions: ['.webp', '.jpg', '.jpeg', '.png', '.avif'],

    // Concurrency and queue bounds for background Image().decode() prefetching.
    maxConcurrentPrefetch: 4,
    maxQueueSize: 200,

    // Bounded ring buffer keeping decoded Image bitmaps pinned in memory.
    pinnedBitmapBufferSize: 120,

    // Pause background prefetch launches while the user is actively scrolling.
    scrollPauseMs: 180,

    // Grid- and feed-aware hover-intent settings for full-size detail pre-warming.
    detailLinkSelector: 'a[href*="/detail/"]',
    cardContainerSelector: 'article, [role="listitem"], [data-feed-item], [data-grid-item]',
    hoverIntentDelayMs: 120,
    presetPathRegex: /\/preset\/[^/]+\/full-size\//i,
    thumbnailPresetSegment: '/preset/600x1200_webp/full-size/',
    fullSizeSegment: '/full-size/',
    maxPrewarmedCacheSize: 300,

    debug: false,
  };

  function log(...args) {
    if (CONFIG.debug) {
      console.debug('[high-rtt-preloader]', ...args);
    }
  }

  function hostMatches(hostname, pattern) {
    const host = (hostname || '').toLowerCase();
    const pat = (pattern || '').toLowerCase();
    if (!host || !pat) return false;
    if (pat.startsWith('.')) {
      const apex = pat.slice(1);
      return host === apex || host.endsWith(pat);
    }
    return host === pat;
  }

  function isTargetApiUrl(rawUrl) {
    if (!rawUrl || typeof rawUrl !== 'string') return false;
    if (CONFIG.apiPathSubstrings.length === 0) return true;
    return CONFIG.apiPathSubstrings.some((part) => rawUrl.includes(part));
  }

  function isTargetMediaUrl(rawUrl) {
    if (!rawUrl || typeof rawUrl !== 'string') return false;
    if (!rawUrl.startsWith('https://') && !rawUrl.startsWith('http://')) {
      return false;
    }
    let parsed;
    try {
      parsed = new URL(rawUrl);
    } catch {
      return false;
    }
    if (!CONFIG.mediaHostPatterns.some((pat) => hostMatches(parsed.hostname, pat))) {
      return false;
    }
    const lowerPath = parsed.pathname.toLowerCase();
    return CONFIG.mediaExtensions.some((ext) => lowerPath.endsWith(ext));
  }

  // ---------------------------------------------------------------------------
  // 1. Preconnect TLS warming for sharded media origins
  // ---------------------------------------------------------------------------
  const preconnectedOrigins = new Set();
  const pendingPreconnects = [];

  function flushPreconnects() {
    const parent = document.head || document.documentElement;
    if (!parent) return;
    while (pendingPreconnects.length > 0) {
      const origin = pendingPreconnects.shift();
      const link = document.createElement('link');
      link.rel = 'preconnect';
      link.href = origin;
      link.crossOrigin = 'anonymous';
      parent.appendChild(link);
      log('preconnect injected:', origin);
    }
  }

  function ensurePreconnect(origin) {
    if (!origin || preconnectedOrigins.has(origin)) return;
    preconnectedOrigins.add(origin);
    pendingPreconnects.push(origin);
    flushPreconnects();
  }

  for (const origin of CONFIG.preconnectOrigins) {
    ensurePreconnect(origin);
  }

  if (!document.head && !document.documentElement) {
    const observer = new MutationObserver(() => {
      if (document.head || document.documentElement) {
        flushPreconnects();
        observer.disconnect();
      }
    });
    observer.observe(document, { childList: true, subtree: true });
  } else {
    document.addEventListener('DOMContentLoaded', flushPreconnects, { once: true });
  }

  // ---------------------------------------------------------------------------
  // 2. Bounded pinned-bitmap ring buffer & scroll-yielding decode scheduler
  // ---------------------------------------------------------------------------
  const pinnedBitmaps = new Array(CONFIG.pinnedBitmapBufferSize);
  let pinnedWriteIndex = 0;

  const seenUrls = new Set();
  const prefetchQueue = [];
  let inFlightCount = 0;

  let isScrolling = false;
  let scrollResumeTimer = null;

  function pinDecodedBitmap(img) {
    pinnedBitmaps[pinnedWriteIndex] = img;
    pinnedWriteIndex = (pinnedWriteIndex + 1) % CONFIG.pinnedBitmapBufferSize;
  }

  function enqueueMediaUrl(url) {
    if (!isTargetMediaUrl(url)) return;

    try {
      ensurePreconnect(new URL(url).origin);
    } catch {
      return;
    }

    if (seenUrls.has(url)) return;
    seenUrls.add(url);

    // Cap seenUrls memory growth during long browsing sessions.
    if (seenUrls.size > CONFIG.maxQueueSize * 8) {
      const oldest = seenUrls.values().next().value;
      if (oldest !== undefined) seenUrls.delete(oldest);
    }

    if (prefetchQueue.length >= CONFIG.maxQueueSize) {
      prefetchQueue.shift();
    }
    prefetchQueue.push(url);
    drainQueue();
  }

  function startDecode(url) {
    inFlightCount += 1;
    const img = new Image();
    img.decoding = 'async';
    img.src = url;

    const finalize = () => {
      inFlightCount = Math.max(0, inFlightCount - 1);
      drainQueue();
    };

    if (typeof img.decode === 'function') {
      img
        .decode()
        .then(() => {
          pinDecodedBitmap(img);
          log('decoded & pinned:', url);
          finalize();
        })
        .catch(() => {
          finalize();
        });
    } else {
      img.onload = () => {
        pinDecodedBitmap(img);
        finalize();
      };
      img.onerror = finalize;
    }
  }

  function drainQueue() {
    if (isScrolling) return;

    while (inFlightCount < CONFIG.maxConcurrentPrefetch && prefetchQueue.length > 0) {
      startDecode(prefetchQueue.shift());
    }
  }

  window.addEventListener(
    'scroll',
    () => {
      isScrolling = true;
      if (scrollResumeTimer !== null) {
        clearTimeout(scrollResumeTimer);
      }
      scrollResumeTimer = setTimeout(() => {
        isScrolling = false;
        scrollResumeTimer = null;
        drainQueue();
      }, CONFIG.scrollPauseMs);
    },
    { passive: true }
  );

  // ---------------------------------------------------------------------------
  // 3. Recursive API JSON media extraction & detail-link full-res index
  // ---------------------------------------------------------------------------
  const detailAssetMap = new Map();

  function recordDetailAsset(detailPath, mediaUrl) {
    if (!detailPath || !mediaUrl) return;
    if (!detailAssetMap.has(detailPath)) {
      if (detailAssetMap.size > 500) {
        const firstKey = detailAssetMap.keys().next().value;
        detailAssetMap.delete(firstKey);
      }
      detailAssetMap.set(detailPath, new Set());
    }
    detailAssetMap.get(detailPath).add(mediaUrl);
  }

  function extractFromJson(node, visited = new WeakSet(), depth = 0) {
    if (node === null || node === undefined || depth > 12) return;

    if (typeof node === 'string') {
      if (isTargetMediaUrl(node)) {
        enqueueMediaUrl(node);
      }
      return;
    }

    if (typeof node !== 'object') return;
    if (visited.has(node)) return;
    visited.add(node);

    if (Array.isArray(node)) {
      for (let i = 0; i < node.length; i += 1) {
        extractFromJson(node[i], visited, depth + 1);
      }
      return;
    }

    let objectDetailPath = null;
    const objectMediaUrls = [];

    for (const value of Object.values(node)) {
      if (typeof value === 'string') {
        if (value.includes('/detail/')) {
          try {
            objectDetailPath = new URL(value, window.location.origin).pathname;
          } catch {
            objectDetailPath = value;
          }
        }
        if (isTargetMediaUrl(value)) {
          objectMediaUrls.push(value);
          enqueueMediaUrl(value);
        }
      } else if (value && typeof value === 'object') {
        extractFromJson(value, visited, depth + 1);
      }
    }

    if (objectDetailPath && objectMediaUrls.length > 0) {
      for (const mediaUrl of objectMediaUrls) {
        recordDetailAsset(objectDetailPath, mediaUrl);
      }
    }
  }

  // ---------------------------------------------------------------------------
  // 4. Document-start hooks for window.fetch and XMLHttpRequest
  // ---------------------------------------------------------------------------
  const nativeFetch = window.fetch;
  if (typeof nativeFetch === 'function') {
    window.fetch = function hookedFetch(input, init) {
      const requestUrl =
        typeof input === 'string'
          ? input
          : input && typeof input.url === 'string'
            ? input.url
            : '';

      const fetchPromise = nativeFetch.apply(this, arguments);

      if (isTargetApiUrl(requestUrl)) {
        fetchPromise
          .then((response) => {
            if (!response || !response.ok) return;
            const contentType = response.headers.get('content-type') || '';
            if (!contentType.toLowerCase().includes('json')) return;
            response
              .clone()
              .json()
              .then((payload) => extractFromJson(payload))
              .catch(() => {});
          })
          .catch(() => {});
      }

      return fetchPromise;
    };
  }

  const nativeXhrOpen = XMLHttpRequest.prototype.open;
  const nativeXhrSend = XMLHttpRequest.prototype.send;

  XMLHttpRequest.prototype.open = function hookedXhrOpen(method, url) {
    this.__highRttUrl = typeof url === 'string' ? url : String(url || '');
    return nativeXhrOpen.apply(this, arguments);
  };

  XMLHttpRequest.prototype.send = function hookedXhrSend() {
    if (isTargetApiUrl(this.__highRttUrl)) {
      this.addEventListener('load', () => {
        try {
          if (this.status < 200 || this.status >= 300) return;
          if (this.responseType === 'json' && this.response) {
            extractFromJson(this.response);
            return;
          }
          const contentType = this.getResponseHeader('content-type') || '';
          if (!contentType.toLowerCase().includes('json')) return;
          if (typeof this.responseText === 'string' && this.responseText.length > 0) {
            extractFromJson(JSON.parse(this.responseText));
          }
        } catch {
          // Never interfere with the page's own XHR lifecycle.
        }
      });
    }
    return nativeXhrSend.apply(this, arguments);
  };

  // ---------------------------------------------------------------------------
  // 5. Grid- and feed-aware hover-intent (120 ms) full-size asset pre-warming
  // ---------------------------------------------------------------------------
  const prewarmedFullRes = new Set();
  let activeHoverAnchor = null;
  let hoverIntentTimer = null;

  function normalizeToFullSizeUrl(candidateUrl) {
    if (!candidateUrl || typeof candidateUrl !== 'string') return null;

    let parsed;
    try {
      parsed = new URL(candidateUrl, window.location.origin);
    } catch {
      return null;
    }

    let path = parsed.pathname;
    if (CONFIG.presetPathRegex.test(path)) {
      path = path.replace(CONFIG.presetPathRegex, CONFIG.fullSizeSegment);
    } else if (
      CONFIG.thumbnailPresetSegment &&
      CONFIG.fullSizeSegment &&
      path.includes(CONFIG.thumbnailPresetSegment)
    ) {
      path = path.replace(CONFIG.thumbnailPresetSegment, CONFIG.fullSizeSegment);
    }

    parsed.pathname = path;
    return parsed.href;
  }

  function collectImagesForDetailAnchor(anchor) {
    const imgs = new Set();

    // Grid tiles typically nest the thumbnail <img> directly inside the detail <a>.
    for (const img of anchor.querySelectorAll('img')) {
      imgs.add(img);
    }

    // Feed cards often place the detail link on a header/title sibling next to the media.
    if (imgs.size === 0 && CONFIG.cardContainerSelector) {
      const container = anchor.closest(CONFIG.cardContainerSelector);
      if (container) {
        for (const img of container.querySelectorAll('img')) {
          imgs.add(img);
        }
      }
    }

    return imgs;
  }

  function prewarmWithHighPriorityFetch(url) {
    if (!url || !isTargetMediaUrl(url) || prewarmedFullRes.has(url)) return;

    try {
      ensurePreconnect(new URL(url).origin);
    } catch {
      return;
    }

    prewarmedFullRes.add(url);
    if (prewarmedFullRes.size > CONFIG.maxPrewarmedCacheSize) {
      const oldest = prewarmedFullRes.values().next().value;
      if (oldest !== undefined) prewarmedFullRes.delete(oldest);
    }

    log('hover-intent high-priority fetch:', url);
    if (typeof window.fetch === 'function') {
      window.fetch(url, { priority: 'high' }).catch(() => {});
    }
  }

  function prewarmDetailAnchor(anchor) {
    const candidates = new Set();

    const explicitFullSrc = anchor.getAttribute('data-full-src');
    if (explicitFullSrc) {
      candidates.add(normalizeToFullSizeUrl(explicitFullSrc));
    }

    try {
      const detailPath = new URL(anchor.href, window.location.origin).pathname;
      const mapped = detailAssetMap.get(detailPath);
      if (mapped) {
        for (const url of mapped) {
          candidates.add(normalizeToFullSizeUrl(url));
        }
      }
    } catch {
      // Ignore malformed hrefs.
    }

    for (const img of collectImagesForDetailAnchor(anchor)) {
      const dataFull = img.getAttribute('data-full-src');
      if (dataFull) {
        candidates.add(normalizeToFullSizeUrl(dataFull));
      }
      const src = img.currentSrc || img.src;
      if (src) {
        candidates.add(normalizeToFullSizeUrl(src));
      }
    }

    for (const url of candidates) {
      if (url) {
        prewarmWithHighPriorityFetch(url);
      }
    }
  }

  document.addEventListener(
    'pointerover',
    (event) => {
      const target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      const anchor = target.closest(CONFIG.detailLinkSelector);
      if (!anchor || anchor === activeHoverAnchor) return;

      if (hoverIntentTimer !== null) {
        clearTimeout(hoverIntentTimer);
      }
      activeHoverAnchor = anchor;
      hoverIntentTimer = setTimeout(() => {
        hoverIntentTimer = null;
        if (activeHoverAnchor === anchor) {
          prewarmDetailAnchor(anchor);
        }
      }, CONFIG.hoverIntentDelayMs);
    },
    { passive: true }
  );

  document.addEventListener(
    'pointerout',
    (event) => {
      if (!activeHoverAnchor) return;
      const related = event.relatedTarget;
      if (related && activeHoverAnchor.contains(related)) {
        return;
      }
      if (hoverIntentTimer !== null) {
        clearTimeout(hoverIntentTimer);
        hoverIntentTimer = null;
      }
      activeHoverAnchor = null;
    },
    { passive: true }
  );
})();
