# Packet-to-Pixel Architecture

Media-heavy Single Page Applications (SPAs) degrade sharply on high-latency (~250–300 ms RTT) links because four independent bottlenecks compound sequentially: TCP congestion-window collapse, Virtual DOM lazy-mounting, HTTP/2 head-of-line & unscaled asset transfers (including accidental double-prefixing of pre-resized grid thumbnails), and browser disk cache / bitmap eviction.

`high-rtt-web-accel` addresses each bottleneck across four coordinated layers.

## End-to-End Pipeline

```mermaid
flowchart TD
    A["1. SPA API Response (JSON)"] -->|"fetch / XHR hook at document-start"| B["browser/api-media-preloader.user.js"]
    B -->|"link rel=preconnect"| C["Warm TLS to sharded media origins"]
    B -->|"Off-main-thread Image().decode() + scroll yield"| D["Chromium Network Stack"]
    B -->|"120 ms grid/feed hover intent -> normalize preset -> fetch(..., { priority: 'high' })"| D
    D -->|"Dynamic PAC (--proxy-pac-url)"| E{"Host in intercept_hosts?"}
    E -->|"No (app HTML, API, auth, other sites)"| F["DIRECT"]
    E -->|"Yes (cdn.example.com, .media-shard.example.net)"| G["Local Edge Proxy (proxy/cdn_accel.py on 127.0.0.1:8080)"]
    G -->|"Referer lacks /detail/ + path_starts_with + path_ends_with"| H["Rewrite /full-size/ -> /preset/600x1200_webp/full-size/ (skip /preset/... grid thumbs)"]
    H --> I{"In-memory OrderedDict LRU hit?"}
    I -->|"Hit"| J["Serve 200 from RAM + Cache-Control: immutable"]
    I -->|"Miss"| K["Upstream HTTP/2 (http2_ping_keepalive=15s)"]
    K -->|"Linux Kernel (kernel/99-high-rtt-bbr.conf: BBR + fq + 16 MiB buffers + no idle cwnd reset)"| L["Origin Media CDN"]
    L --> G
    J --> M["Chromium tmpfs Cache (XDG_RUNTIME_DIR/brave-cache, 2 GiB)"]
    M --> N["GPU Rasterization + Zero-Copy + Pinned Bitmap Ring Buffer (2048 MB GPU cap)"]
```

---

## Layer 1: Kernel TCP Transport Tuning (`kernel/99-high-rtt-bbr.conf`)

### Bottleneck
Linux defaults to `cubic` congestion control with `net.ipv4.tcp_slow_start_after_idle = 1` and modest socket buffer limits. When a user pauses briefly to read a feed item, the kernel collapses the congestion window (`cwnd`) back to initial slow-start values. At 250–300 ms RTT, recovering `cwnd` costs multiple round trips per pause, stalling image bursts as soon as the user resumes scrolling.

### Solution
- **`net.core.default_qdisc = fq` + `net.ipv4.tcp_congestion_control = bbr`**: Replaces loss-based `cubic` with model-based BBR pacing, keeping pipes full without bloating intermediate queues on high-RTT links.
- **`net.ipv4.tcp_slow_start_after_idle = 0`**: Preserves the measured `cwnd` across reading pauses so the next scroll burst transmits immediately at line rate.
- **`rmem_max`, `wmem_max`, `tcp_rmem`, `tcp_wmem` = `16777216` (16 MiB)**: Sizes kernel socket and TCP auto-tuning ceilings above the Bandwidth-Delay Product (BDP) of a 250–300 ms RTT path.

---

## Layer 2: Selective PAC Routing & Local Edge Proxy (`browser/apply-brave-flags.sh`, `proxy/cdn_accel.py`, `proxy/cdn-accel.service`)

### Bottleneck
1. Routing *all* browser traffic through a local MITM proxy breaks certificate-pinned sites, adds overhead to HTML/API traffic, and enlarges the TLS interception surface.
2. Media-heavy SPAs frequently serve unscaled `/full-size/` assets (435–1,390 KB) directly inside timeline feeds over a single multiplexed HTTP/2 socket.
3. Naive substring rewriting (`"/full-size/" in path`) accidentally **double-prefixes already-resized grid thumbnails** such as `/preset/300x300_webp/full-size/item_thumb.jpg`, breaking URLs with invalid nested `/preset/.../preset/...` paths.
4. Idle HTTP/2 sockets drop silently behind stateful NATs/load balancers, incurring cold TCP + TLS handshakes (~500–900 ms at 250–300 ms RTT), while short-lived CDN cache headers force revalidation on scroll-back.

5. `mitmproxy` resolves each CDN name once. If the router answers `SERVFAIL`, or runs DNS64 and returns only a synthetic `64:ff9b::` IPv6 address on a network with no IPv6 route, the proxy answers `502` and the browser draws a broken picture.

### Solution
- **Steady DNS**: On `running()`, `SteadyResolver` wraps the event loop's `getaddrinfo` for `intercept_hosts` only. It drops addresses the kernel has no route to, answers known names from an address memory on disk (`~/.local/state/cdn-accel/addresses.json`, or `address_memory` in the config) and refreshes them in the background. For a new name it asks the system, then the network's DNS server directly up to 4 times. The direct question matters because `systemd-resolved` repeats a failure for about 10 seconds. No other DNS provider is contacted.
- **Large pictures in parts**: When a URL matches `split_if_url_matches`, `PartDownloader` fetches it as 128 KB ranges. `GoodConnections` keeps the connections that proved fast and reuses them, because the ports of a connection pick its route and some routes lose packets. A part slower than 1 s races on a second connection. Hosts in `share_connections` share their fast connections. Requests with `Range`, `Cookie` or `Authorization` headers are never split, and any failure falls back to a normal download.
- **Selective PAC Routing**: `browser/apply-brave-flags.sh` reads `config/rules.local.json` (falling back to `config/rules.example.json`) and dynamically base64-encodes a `FindProxyForURL(url, host)` function into `--proxy-pac-url=data:application/x-ns-proxy-autoconfig;base64,...`. Only hosts in `intercept_hosts` (`cdn.example.com`, `.media-shard.example.net`) traverse `PROXY 127.0.0.1:8080; DIRECT`; all other hosts use `DIRECT`.
- **Strict Prefix/Suffix & Referer Guards**: On `request()`, `proxy/cdn_accel.py` enforces `host`, `skip_if_referer_contains` (`/detail/`), `path_starts_with` (`/full-size/`), and `path_ends_with` (`["_full.jpg", "_full.png"]`) before rewriting `replace_from` (`/full-size/`) to `replace_to` (`/preset/600x1200_webp/full-size/`). Already-resized grid thumbnails starting with `/preset/...` fail `path_starts_with` and pass through untouched, preventing double-prefixing.
- **HTTP/2 Keepalive**: On `load()`, `proxy/cdn_accel.py` sets `ctx.options.http2_ping_keepalive` from config (`15` seconds by default) to keep upstream HTTP/2 connections warm.
- **In-Memory LRU Cache + Immutable Headers**: On `response()`, non-empty, non-HTML HTTP `200` `GET` responses for intercepted hosts are stored in a bounded `OrderedDict` LRU cache (`cache_max_items`, default `800`) after stripping hop-by-hop, content-encoding, and old cache/validator headers (`connection`, `transfer-encoding`, `content-encoding`, `pragma`, `expires`, `age`, `etag`, `last-modified`). Both cached and live responses receive:
  ```http
  Cache-Control: public, max-age=31536000, immutable
  ```
  Repeat views are satisfied directly from browser memory in 0–9 ms without hitting localhost or the origin CDN.
- **User Service Lifecycle**: `proxy/cdn-accel.service` runs `mitmdump -q --listen-host 127.0.0.1 -p 8080 -s %h/cdn_accel.py` under `systemd --user` with `Restart=on-failure` and `RestartSec=2`.

---

## Layer 3: API JSON Prefetching & Hover Pre-Warming (`browser/api-media-preloader.user.js`)

### Bottleneck
Virtualized SPA feeds already receive media URLs in API JSON payloads, yet withhold `<img>` elements until scroll intersection. Over a 250–300 ms RTT link, waiting for scroll intersection introduces visible blank placeholders during DNS lookup, sharded TLS handshakes, download, and image decoding.

### Solution
- **Early API Interception (`@run-at document-start`)**: Hooks `window.fetch` and `XMLHttpRequest.prototype.{open,send}` before SPA bundles initialize. Matching JSON responses are cloned and recursively traversed without mutating app responses.
- **Sharded Origin TLS Preconnect**: Injects deduplicated `<link rel="preconnect" crossorigin>` hints for configured origins and newly discovered sharded media origins (`.media-shard.example.net`).
- **Scroll-Yielding `Image().decode()` Queue + Pinned-Bitmap Ring Buffer**: Pre-fetches and decodes images off-main-thread with bounded concurrency, storing decoded `Image` objects in a fixed-size circular ring buffer (`pinnedBitmapBufferSize`, default `120`) to prevent premature bitmap eviction before Virtual DOM mounting. A passive `scroll` listener pauses background launches during active scrolling (`scrollPauseMs`) so visible media gets priority bandwidth.
- **Grid- and Feed-Aware Hover-Intent Pre-Warming**: A delegated `pointerover` / `pointerout` listener on `a[href*="/detail/"]` waits `120 ms` to filter incidental pointer motion, inspects both nested grid tile `<img>` tags and enclosing feed card containers, normalizes thumbnail preset paths (`/preset/.../full-size/`) back to full-size `/full-size/` URLs, and pre-warms them with `fetch(url, { priority: 'high' })` before the user clicks.

---

### Failed pictures (`browser/image-retry.user.js`)
A capturing `error` listener on `document` notices any failed `<img>` from a configured CDN host and assigns its address again after 0.5, 3 and 12 s. It gives up after 3 reloads, and does nothing if the page has removed the picture or changed its address.

---

## Layer 4: Chromium `tmpfs` Cache & GPU Rasterization Flags (`browser/apply-brave-flags.sh`)

### Bottleneck
Disk-backed browser caches add storage I/O latency, while conservative GPU tile budgets cause Chromium to evict decoded image textures rapidly during fast scrolling.

### Solution
`browser/apply-brave-flags.sh` creates `${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/brave-cache` on RAM-backed `tmpfs`, applies `flatpak override --user --filesystem=xdg-run/brave-cache:create com.brave.Browser` when Flatpak Brave is detected, and writes `brave-flags.conf`:

| Flag | Purpose |
| --- | --- |
| `--enable-gpu-rasterization` | Routes rasterization onto the GPU pipeline. |
| `--enable-zero-copy` | Eliminates redundant CPU-to-GPU texture copies during compositing. |
| `--force-gpu-mem-available-mb=2048` | Expands GPU tile/texture capacity to reduce bitmap eviction during scrolling. |
| `--disk-cache-size=2147483648` | Sets a 2 GiB HTTP cache ceiling. |
| `--disk-cache-dir=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/brave-cache` | Stores the HTTP cache in `tmpfs` RAM to eliminate disk I/O overhead. |
| `--proxy-pac-url=data:application/x-ns-proxy-autoconfig;base64,...` | Dynamically routes only `intercept_hosts` to the local edge proxy. |

---

## Anonymized Benchmark Summary

Measured on a high-latency (~250–300 ms RTT) link against a media-heavy virtualized SPA feed comparing stock browser defaults to the full four-layer pipeline:

| Metric | Stock Browser Defaults | Full `high-rtt-web-accel` Pipeline |
| --- | --- | --- |
| Feed payload | ~435–1,390 KB | ~25–60 KB WebP |
| Uncached item load | ~7.8–58 s | ~380–600 ms |
| Scroll-back load | ~150–400 ms | 0–9 ms |
| GPU compositor init | ~690 ms | ~185–215 ms |
