# high-rtt-web-accel

A general-purpose, full-stack media acceleration pipeline for media-heavy Single Page Applications (SPAs) over high-latency (~250–300 ms RTT) connections.

## Problems Solved

1. **Kernel TCP congestion-window collapse**: Linux defaults (`cubic` + `tcp_slow_start_after_idle=1`) reset `cwnd` during brief reading pauses, stalling image bursts on high-RTT paths.
2. **Virtual DOM lazy-mounting delays**: Virtualized SPAs already hold media URLs in API JSON responses but withhold `<img>` elements until scroll intersection.
3. **HTTP/2 congestion, unscaled feed payloads, and cold TLS handshakes**: Feeds often fetch full-resolution images over a single congested HTTP/2 socket and open cold TLS connections to sharded media subdomains on demand.
4. **Browser disk cache I/O and aggressive bitmap eviction**: Default disk-backed caches and conservative GPU memory budgets cause repeated decode and I/O stalls while scrolling.

## Architecture Overview

```text
[Kernel TCP: BBR + fq + no idle cwnd reset + 16 MiB buffers]
        ^
        |  (HTTP/2 keepalive 15s)
[Local Edge Proxy: mitmproxy RAM LRU + Referer-aware WebP rewrite + immutable Cache-Control]
        ^
        |  (Dynamic PAC: only intercept_hosts -> 127.0.0.1:8080; everything else DIRECT)
[Browser: tmpfs 2 GiB cache + GPU rasterization/zero-copy + 2048 MB GPU memory]
        ^
        |  (document-start fetch/XHR hook + preconnect + scroll-yielding Image().decode() + 120 ms hover intent)
[Userscript: API Media Preloader]
```

See [docs/architecture.md](docs/architecture.md) for the full packet-to-pixel technical breakdown.

## Repository Layout

| Path | Description |
| --- | --- |
| `config/rules.example.json` | Generic template defining proxy port, LRU size, HTTP/2 ping interval, intercepted hosts, and path rewrite rules. |
| `kernel/99-high-rtt-bbr.conf` | Linux `sysctl` configuration enabling BBR, `fq`, `tcp_slow_start_after_idle = 0`, and 16 MiB TCP buffers. |
| `proxy/cdn_accel.py` | `mitmproxy` addon implementing host-scoped path rewrites, in-memory `OrderedDict` LRU caching, and immutable `Cache-Control` injection. |
| `proxy/cdn-accel.service` | `systemd --user` service template running `mitmdump` with automatic restart on failure. |
| `browser/apply-brave-flags.sh` | Executable script that builds a dynamic base64 PAC URL from config, creates the `tmpfs` cache dir, applies Flatpak overrides if needed, and writes `brave-flags.conf`. |
| `browser/api-media-preloader.user.js` | `@run-at document-start` userscript for API JSON media extraction, `<link rel="preconnect">` injection, scroll-yielding `Image().decode()` with a pinned-bitmap ring buffer, and 120 ms hover-intent full-res pre-warming. |
| `docs/architecture.md` | Detailed packet-to-pixel architecture documentation and design rationale. |

## Anonymized Benchmarks

Measured over a ~250–300 ms RTT link on a media-heavy virtualized SPA feed:

| Metric | Stock Browser Defaults | Full Pipeline |
| --- | --- | --- |
| Feed payload | ~435–1,390 KB | ~25–60 KB WebP |
| Uncached load | ~7.8–58 s | ~380–600 ms |
| Scroll-back load | ~150–400 ms | 0–9 ms |
| GPU init | ~690 ms | ~185–215 ms |

## Setup Instructions

### 1. Clone and create your local rules config

```bash
git clone git@github.com:<your-user>/high-rtt-web-accel.git
cd high-rtt-web-accel
cp config/rules.example.json config/rules.local.json
```

Edit `config/rules.local.json` with your target media hostnames and rewrite presets. `config/rules.local.json` is listed in `.gitignore` so personal host lists are never committed.

### 2. Apply kernel TCP tuning

```bash
sudo cp kernel/99-high-rtt-bbr.conf /etc/sysctl.d/99-high-rtt-bbr.conf
sudo sysctl --system
```

Verify BBR and idle slow-start settings:

```bash
sysctl net.core.default_qdisc net.ipv4.tcp_congestion_control net.ipv4.tcp_slow_start_after_idle
```

### 3. Generate and trust the local `mitmproxy` CA certificate

Install `mitmproxy` (via your distribution package manager or `pipx install mitmproxy`), then start `mitmdump` once to generate your local CA certificate in `~/.mitmproxy/`:

```bash
mitmdump --listen-port 8080
# Press Ctrl+C once ~/.mitmproxy/mitmproxy-ca-cert.pem is created.
```

Import `~/.mitmproxy/mitmproxy-ca-cert.pem` into your browser's certificate authorities (or system trust store). Never commit `~/.mitmproxy/` or any `.pem`, `.crt`, `.key`, or `.p12` files.

### 4. Enable the `systemd --user` edge proxy service

Copy `proxy/cdn_accel.py` to `~/cdn_accel.py` (or adjust `ExecStart` in the unit file) and ensure `config/rules.local.json` is reachable (either under `~/config/rules.local.json` or via `Environment=CDN_ACCEL_CONFIG=/path/to/config/rules.local.json` in the unit):

```bash
cp proxy/cdn_accel.py ~/cdn_accel.py
mkdir -p ~/.config/systemd/user
cp proxy/cdn-accel.service ~/.config/systemd/user/cdn-accel.service
systemctl --user daemon-reload
systemctl --user enable --now cdn-accel.service
systemctl --user status cdn-accel.service
```

### 5. Apply browser `tmpfs`, GPU, and selective PAC flags

Preview the generated flags first with `--dry-run`:

```bash
./browser/apply-brave-flags.sh --dry-run
```

Then apply them (creates `${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/brave-cache`, applies the Flatpak `xdg-run/brave-cache:create` override if Flatpak Brave is installed, and writes `brave-flags.conf`):

```bash
./browser/apply-brave-flags.sh
```

Restart Brave so the new flags take effect.

### 6. Install the API media preloader userscript

1. Open your userscript manager and create a new script from `browser/api-media-preloader.user.js`.
2. Update `@match` and the `CONFIG` block at the top of the script to match your target SPA origin, API path substrings, and media CDN host patterns.

## Security & Privacy Hygiene

- Keep `config/rules.local.json`, `brave-flags.conf`, and `~/.mitmproxy/` local-only; all of them are excluded by `.gitignore`.
- The PAC script is generated dynamically at runtime by `browser/apply-brave-flags.sh`—do not commit hardcoded base64 PAC strings.
- Only hosts listed in `intercept_hosts` are routed through `127.0.0.1:<proxy_port>`; all authentication, banking, and unrelated traffic bypasses the local proxy via `DIRECT`.
