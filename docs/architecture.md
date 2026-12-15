# Packet-to-Pixel Architecture

Media-heavy Single Page Applications (SPAs) degrade sharply on high-latency (~250–300 ms RTT) links because four independent bottlenecks compound sequentially: TCP congestion-window collapse, Virtual DOM lazy-mounting, HTTP/2 head-of-line & oversized asset transfers, and browser disk cache / bitmap eviction.

`high-rtt-web-accel` eliminates each bottleneck across four coordinated layers.

## End-to-End Pipeline

```mermaid
flowchart TD
    A["1. SPA API Response (JSON)"] -->|"fetch / XHR hook at document-start"| B["browser/api-media-preloader.user.js"]
    B -->|"link rel=preconnect"| C["Warm TLS to sharded media origins"]
    B -->|"Off-main-thread Image().decode() + scroll yield + 120 ms hover intent"| D["Chromium Network Stack"]
    D -->|"Dynamic PAC (--proxy-pac-url)"| E{"Host in intercept_hosts?"}
    E -->|"No (app HTML, API, auth, other sites)"| F["DIRECT"]
    E -->|"Yes (cdn.example.com, .media-shard.example.net)"| G["Local Edge Proxy (proxy/cdn_accel.py on 127.0.0.1:8080)"]
    G -->|"Referer lacks /detail/ + path has /full-size/"| H["Rewrite path -> /preset/600x1200_webp/full-size/"]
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
Linux defaults to `cubic` congestion control with `net.ipv4.tcp_slow_start_after_idle = 1` and relatively small socket buffer limits. When a user pauses for a few seconds to read a feed item, the kernel collapses the congestion window (`cwnd`) back to initial slow-start values. At 250–300 ms RTT, recovering `cwnd` costs multiple round trips per pause, stalling image bursts right as the user resumes scrolling.

### Solution
- **`net.core.default_qdisc = fq` + `net.ipv4.tcp_congestion_control = bbr`**: Replaces loss-based `cubic` with model-based BBR pacing, maintaining high throughput without filling intermediate queues on high-RTT links.
- **`net.ipv4.tcp_slow_start_after_idle = 0`**: Preserves the measured `cwnd` across brief reading pauses so the next scroll burst transmits immediately at line rate.
- **`rmem_max`, `wmem_max`, `tcp_rmem`, `tcp_wmem` = `16777216` (16 MiB)**: Ensures the kernel send/receive windows can cover the full Bandwidth-Delay Product (BDP) of a 250–300 ms RTT connection without self-throttling.

---

## Layer 2: Selective PAC Routing & Local Edge Proxy (`browser/apply-brave-flags.sh`, `proxy/cdn_accel.py`, `proxy/cdn-accel.service`)

### Bottleneck
1. Routing *all* browser traffic through a local MITM proxy breaks certificate-pinned sites, adds unnecessary overhead to API/HTML requests, and widens the TLS interception surface.
2. Media-heavy SPAs frequently request full-resolution assets (`/full-size/`) directly inside narrow feed timelines, transferring 435–1,390 KB per image over a single multiplexed HTTP/2 socket.
3. Idle HTTP/2 sockets drop silently behind stateful NATs or load balancers, forcing fresh TCP + TLS handshakes (~500–900 ms at 250–300 ms RTT).
4. Short-lived CDN `Cache-Control` headers force conditional revalidation round trips on scroll-back.

### Solution
- **Selective PAC Routing**: `browser/apply-brave-flags.sh` reads `config/rules.local.json` (falling back to `config/rules.example.json`) and dynamically base64-encodes a `FindProxyForURL(url, host)` script into `--proxy-pac-url=data:application/x-ns-proxy-autoconfig;base64,...`. Only hosts in `intercept_hosts` (for example `cdn.example.com` and `.media-shard.example.net`) traverse `PROXY 127.0.0.1:8080; DIRECT`; all other traffic goes `DIRECT`. If the local proxy stops, the `; DIRECT` fallback prevents browsing outages.
- **Referer-Aware Payload Downscaling**: On `request()`, `proxy/cdn_accel.py` checks `rewrite_rules`. When a request targets a configured host (e.g., `cdn.example.com`) with `/full-size/` in its path and the `Referer` header does **not** contain `/detail/`, it rewrites `/full-size/` to `/preset/600x1200_webp/full-size/` (guarding against double-rewrites). Opening a `/detail/` page skips the rewrite so full-resolution images remain untouched.
- **HTTP/2 Keepalive**: On `load()`, `proxy/cdn_accel.py` sets `ctx.options.http2_ping_keepalive` from config (`15` seconds by default) to keep upstream HTTP/2 connections warm through NATs and idle pauses.
- **In-Memory LRU Cache + Immutable Headers**: On `response()`, `200 OK` `GET` responses for intercepted hosts are decoded, stripped of hop-by-hop and transfer/encoding headers (`content-encoding`, `transfer-encoding`, `connection`, `pragma`, `expires`, etc.), and stored in a bounded `OrderedDict` LRU cache (`cache_max_items`, default `800`). Both the cached response and live browser response receive:
  ```http
  Cache-Control: public, max-age=31536000, immutable
  ```
  Repeat views are then satisfied directly from browser memory in 0–9 ms without even contacting `127.0.0.1:8080`.
- **User Service Lifecycle**: `proxy/cdn-accel.service` runs `mitmdump -q -p 8080 -s %h/cdn_accel.py` under `systemd --user` with `Restart=on-failure`.

---

## Layer 3: API JSON Prefetching & Off-Main-Thread Decoding (`browser/api-media-preloader.user.js`)

### Bottleneck
Virtualized SPA feeds fetch JSON metadata early, but defer creating `<img>` DOM nodes until an `IntersectionObserver` fires near the viewport. On a 250–300 ms RTT link, waiting for scroll intersection guarantees visible blank placeholders while the browser resolves DNS, opens TLS to sharded origins (`.media-shard.example.net`), downloads the asset, and decodes it.

### Solution
- **Early API Interception (`@run-at document-start`)**: Hooks `window.fetch` and `XMLHttpRequest.prototype.{open,send}` before SPA bundles initialize. Matching JSON responses are cloned and walked recursively without interfering with application state.
- **Sharded Origin TLS Preconnect**: Injects deduplicated `<link rel="preconnect" crossorigin>` tags for configured origins and any newly discovered sharded media origins from API JSON payloads, eliminating cold TLS handshakes ahead of image fetches.
- **Scroll-Yielding `Image().decode()` Queue**: Prefetches discovered URLs with bounded concurrency and decodes them off-main-thread via `Image().decode()`. A passive `scroll` listener pauses normal background launches during active scrolling (`scrollPauseMs`) so on-screen media gets full socket bandwidth, then resumes draining the queue once scrolling settles.
- **Bounded Pinned-Bitmap Ring Buffer**: Decoded `Image` objects are retained in a fixed-size circular buffer (`pinnedBitmapBufferSize`, default `120`) so Chromium does not evict decoded bitmaps before the Virtual DOM mounts the corresponding `<img>` element, while strictly bounding memory growth.
- **Hover-Intent Full-Resolution Pre-Warming**: A delegated `pointerover` / `pointerout` listener on `a[href*="/detail/"]` waits `120 ms` to filter incidental pointer passes, then promotes full-resolution image candidates (from `data-full-src`, API metadata associations, or stripping the thumbnail preset segment back to `/full-size/`) to a high-priority decode queue before the user clicks.

---

## Layer 4: Chromium `tmpfs` Cache & GPU Rasterization Flags (`browser/apply-brave-flags.sh`)

### Bottleneck
Default browser disk caches incur filesystem sync/read latency on SSDs and HDDs, while conservative GPU tile memory ceilings cause Chromium to evict decoded image textures aggressively during fast feed scrolling, triggering repeated decode and GPU upload stalls.

### Solution
`browser/apply-brave-flags.sh` provisions `${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/brave-cache` (backed by RAM `tmpfs` on Linux), grants Flatpak Brave access via `flatpak override --user --filesystem=xdg-run/brave-cache:create com.brave.Browser` when Flatpak Brave is installed, and writes the following flags to `brave-flags.conf`:

| Flag | Purpose |
| --- | --- |
| `--enable-gpu-rasterization` | Moves image and layer rasterization onto the GPU pipeline. |
| `--enable-zero-copy` | Eliminates redundant CPU-to-GPU texture copies during compositing. |
| `--force-gpu-mem-available-mb=2048` | Raises Chromium's GPU tile/texture budget to reduce bitmap eviction on media-heavy feeds. |
| `--disk-cache-size=2147483648` | Allocates a 2 GiB HTTP cache ceiling. |
| `--disk-cache-dir=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/brave-cache` | Places the HTTP cache on RAM-backed `tmpfs` to eliminate disk I/O overhead. |
| `--proxy-pac-url=data:application/x-ns-proxy-autoconfig;base64,...` | Dynamically routes only `intercept_hosts` to the local edge proxy. |

---

## Anonymized Benchmark Comparison

Measured on a high-latency (~250–300 ms RTT) connection against a media-heavy virtualized SPA feed comparing stock browser defaults to the full four-layer pipeline:

| Metric | Stock Browser Defaults | Full `high-rtt-web-accel` Pipeline |
| --- | --- | --- |
| Feed image payload | ~435–1,390 KB | ~25–60 KB WebP |
| Uncached media load | ~7.8–58 s | ~380–600 ms |
| Scroll-back media load | ~150–400 ms | 0–9 ms |
| GPU initialization | ~690 ms | ~185–215 ms |
