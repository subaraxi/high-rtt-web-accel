"""Local HTTP/2 edge proxy addon for high-RTT media acceleration.

Loads routing and rewrite rules from ``config/rules.local.json`` (falling back
to ``config/rules.example.json``), rewrites unscaled feed image URLs when not
browsing a detail view while enforcing prefix/suffix guards to prevent
double-prefixing pre-resized grid thumbnails, maintains an in-memory LRU cache,
and injects immutable browser caching headers so repeat views never hit
localhost or the origin CDN.

It also resolves the intercepted hosts defensively. mitmproxy looks a name up
once and answers ``502 Bad Gateway`` when that fails, which the browser shows as
a broken picture. See ``SteadyResolver``.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import ipaddress
import json
import logging
import os
from pathlib import Path
import socket
from typing import Any

from mitmproxy import ctx, http
import mitmproxy_rs

logger = logging.getLogger(__name__)

IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"

# Waits before each direct question to the DNS server after a failed lookup.
DNS_RETRY_DELAYS = (0.0, 0.3, 1.0, 2.5)
DNS_QUERY_TIMEOUT = 3.0
DNS_REMEMBERED_NAMES = 2000
# systemd-resolved lists the real servers in the first file; /etc/resolv.conf
# then only names its local stub, 127.0.0.53.
RESOLV_CONF_FILES = ("/run/systemd/resolve/resolv.conf", "/etc/resolv.conf")

# Headers stripped before storing decoded payloads in the in-memory LRU cache.
STRIP_CACHE_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-encoding",
        "content-length",
        "cache-control",
        "pragma",
        "expires",
        "age",
        "etag",
        "last-modified",
    }
)


def _find_config_path() -> Path:
    """Resolve the active configuration file path.

    Preference order:
    1. ``CDN_ACCEL_CONFIG`` environment variable (if set).
    2. ``config/rules.local.json`` relative to repo root, script dir, or CWD.
    3. ``config/rules.example.json`` relative to repo root, script dir, or CWD.
    """
    env_path = os.environ.get("CDN_ACCEL_CONFIG")
    if env_path:
        return Path(env_path).expanduser().resolve()

    script_dir = Path(__file__).resolve().parent
    search_bases = (script_dir.parent, script_dir, Path.cwd())

    for filename in ("rules.local.json", "rules.example.json"):
        for base in search_bases:
            candidate = base / "config" / filename
            if candidate.is_file():
                return candidate

    return script_dir.parent / "config" / "rules.example.json"


def _load_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load JSON configuration from disk."""
    path = config_path if config_path is not None else _find_config_path()
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def host_matches(host: str, pattern: str) -> bool:
    """Match a request hostname against an exact host or leading-dot suffix."""
    normalized_host = host.strip().lower()
    normalized_pattern = pattern.strip().lower()
    if not normalized_host or not normalized_pattern:
        return False
    if normalized_pattern.startswith("."):
        apex = normalized_pattern[1:]
        return normalized_host == apex or normalized_host.endswith(normalized_pattern)
    return normalized_host == normalized_pattern


def _normalize_suffixes(raw_value: Any) -> tuple[str, ...]:
    """Normalize ``path_ends_with`` into a tuple of lowercase suffixes."""
    if not raw_value:
        return ()
    if isinstance(raw_value, str):
        return (raw_value.lower(),)
    if isinstance(raw_value, (list, tuple)):
        return tuple(str(item).lower() for item in raw_value if str(item))
    return ()


def _has_route(family: int, address: tuple[Any, ...]) -> bool:
    """Tell whether the kernel has a route to ``address``. Sends no packet."""
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.connect(address)
        return True
    except OSError:
        return False


def _dns_servers() -> list[str]:
    """Return the network's own DNS servers. Re-read because Wi-Fi changes them."""
    for path in RESOLV_CONF_FILES:
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        servers = []
        for fields in (line.split() for line in lines):
            if len(fields) < 2 or fields[0] != "nameserver":
                continue
            try:
                ipaddress.ip_address(fields[1])
            except ValueError:
                continue  # for example a scoped fe80::1%wlan0, which the client rejects
            servers.append(fields[1])
        if servers:
            return servers
    return []


async def _ask_dns_server(host: str, port: Any) -> list[Any]:
    """Ask the network's DNS server for IPv4 addresses, past the system cache."""
    # A new resolver each time, so that it has no remembered failure either.
    resolver = mitmproxy_rs.dns.DnsResolver(name_servers=_dns_servers(), use_hosts_file=False)
    found = await asyncio.wait_for(resolver.lookup_ipv4(host), DNS_QUERY_TIMEOUT)
    return [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))
        for address in found
    ]


class SteadyResolver:
    """Wrap an event loop's ``getaddrinfo`` for the intercepted hosts only.

    Some routers intermittently answer SERVFAIL, or run DNS64 and return only a
    synthetic ``64:ff9b::`` IPv6 address on a network without an IPv6 route.
    systemd-resolved then repeats that failure for about 10 seconds, so asking
    the system again soon is useless. This wrapper drops addresses that have no
    route, then uses the last address that worked for that name, or else asks
    the network's DNS server directly.
    """

    def __init__(self, original: Any, is_target: Any) -> None:
        self.original = original
        self.is_target = is_target
        self.last_good: OrderedDict[tuple[Any, ...], list[Any]] = OrderedDict()

    async def __call__(self, host: Any, port: Any, **kwargs: Any) -> list[Any]:
        if not isinstance(host, str) or not self.is_target(host):
            return await self.original(host, port, **kwargs)

        key = (host.lower(), port, *sorted(kwargs.items()))
        error: Exception = socket.gaierror(socket.EAI_AGAIN, f"no routable address for {host}")
        try:
            found = await self.original(host, port, **kwargs)
            if usable := self._keep_usable(key, found):
                return usable
        except socket.gaierror as exc:
            error = exc

        if key in self.last_good:
            logger.info("DNS failed for %s, using its last good address", host)
            return self.last_good[key]

        for delay in DNS_RETRY_DELAYS:
            await asyncio.sleep(delay)
            try:
                if usable := self._keep_usable(key, await _ask_dns_server(host, port)):
                    logger.info("DNS failed for %s, the DNS server answered directly", host)
                    return usable
            except (OSError, ValueError, TimeoutError) as exc:
                logger.info("direct DNS question for %s failed: %s", host, exc)
        raise error

    def _keep_usable(self, key: tuple[Any, ...], found: list[Any]) -> list[Any]:
        """Return the routable addresses, and remember them if there are any."""
        usable = [info for info in found if _has_route(info[0], info[4])]
        if usable:
            self.last_good[key] = usable
            self.last_good.move_to_end(key)
            if len(self.last_good) > DNS_REMEMBERED_NAMES:
                self.last_good.popitem(last=False)
        return usable


class CdnAccel:
    """mitmproxy addon implementing host-scoped URL rewrites and RAM LRU caching."""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path if config_path is not None else _find_config_path()
        self.config: dict[str, Any] = _load_config(self.config_path)
        self.cache_max_items: int = max(1, int(self.config.get("cache_max_items", 800)))
        self.http2_ping_keepalive: int = max(0, int(self.config.get("http2_ping_keepalive", 15)))
        self.intercept_hosts: tuple[str, ...] = tuple(self.config.get("intercept_hosts", ()))
        self.rewrite_rules: tuple[dict[str, Any], ...] = tuple(
            self.config.get("rewrite_rules", ())
        )
        self.cache: OrderedDict[str, tuple[bytes, dict[str, str]]] = OrderedDict()

    def load(self, loader: Any) -> None:
        """Apply HTTP/2 keepalive tuning when the addon is loaded by mitmproxy."""
        if hasattr(ctx.options, "http2_ping_keepalive"):
            ctx.options.http2_ping_keepalive = self.http2_ping_keepalive
        logger.info(
            "cdn_accel loaded config=%s hosts=%d rules=%d cache_max_items=%d h2_ping=%ds",
            self.config_path,
            len(self.intercept_hosts),
            len(self.rewrite_rules),
            self.cache_max_items,
            self.http2_ping_keepalive,
        )

    def running(self) -> None:
        """Install the resolver on mitmproxy's own event loop."""
        loop = asyncio.get_running_loop()
        if not isinstance(loop.getaddrinfo, SteadyResolver):
            loop.getaddrinfo = SteadyResolver(  # type: ignore[method-assign]
                loop.getaddrinfo, self._is_target_host
            )

    def _is_target_host(self, host: str) -> bool:
        return any(host_matches(host, pattern) for pattern in self.intercept_hosts)

    def _apply_rewrite_rules(self, flow: http.HTTPFlow) -> None:
        host = flow.request.pretty_host
        referer = flow.request.headers.get("referer", "")
        raw_path = flow.request.path
        path_only, sep, query = raw_path.partition("?")
        path_lower = path_only.lower()

        for rule in self.rewrite_rules:
            rule_host = str(rule.get("host", ""))
            if not host_matches(host, rule_host):
                continue

            skip_sub = str(rule.get("skip_if_referer_contains", ""))
            if skip_sub and skip_sub in referer:
                continue

            path_starts_with = str(rule.get("path_starts_with", ""))
            if path_starts_with and not path_only.startswith(path_starts_with):
                continue

            suffixes = _normalize_suffixes(rule.get("path_ends_with"))
            if suffixes and not any(path_lower.endswith(suffix) for suffix in suffixes):
                continue

            path_contains = str(rule.get("path_contains", ""))
            if path_contains and path_contains not in path_only:
                continue

            replace_from = str(rule.get("replace_from", ""))
            replace_to = str(rule.get("replace_to", ""))

            if not replace_from or not replace_to:
                continue
            if replace_from not in path_only or replace_to in path_only:
                continue

            rewritten_path = path_only.replace(replace_from, replace_to, 1)
            flow.request.path = f"{rewritten_path}{sep}{query}" if sep else rewritten_path
            break

    def _build_cache_headers(self, response: http.Response) -> dict[str, str]:
        headers: dict[str, str] = {}
        for name, value in response.headers.items():
            if name.lower() in STRIP_CACHE_HEADERS:
                continue
            headers[name] = value
        headers["Cache-Control"] = IMMUTABLE_CACHE_CONTROL
        return headers

    def _store_in_cache(self, key: str, body: bytes, headers: dict[str, str]) -> None:
        self.cache[key] = (body, headers)
        self.cache.move_to_end(key)
        while len(self.cache) > self.cache_max_items:
            self.cache.popitem(last=False)

    def request(self, flow: http.HTTPFlow) -> None:
        """Rewrite eligible feed requests and serve RAM LRU cache hits."""
        host = flow.request.pretty_host
        if not self._is_target_host(host):
            return

        self._apply_rewrite_rules(flow)

        if flow.request.method.upper() != "GET":
            return

        cache_key = flow.request.pretty_url
        cached = self.cache.get(cache_key)
        if cached is not None:
            self.cache.move_to_end(cache_key)
            body, headers = cached
            flow.metadata["cdn_accel_cache_hit"] = True
            flow.response = http.Response.make(200, body, dict(headers))

    def response(self, flow: http.HTTPFlow) -> None:
        """Cache HTTP 200 GET responses in RAM and inject immutable caching."""
        if flow.response is None:
            return
        if flow.metadata.get("cdn_accel_cache_hit"):
            return
        if flow.request.method.upper() != "GET":
            return
        if not self._is_target_host(flow.request.pretty_host):
            return
        if flow.response.status_code != 200:
            return

        # An empty or HTML answer to a media request is an error page. Marking it
        # immutable would keep that picture broken for a year.
        body = flow.response.content
        content_type = flow.response.headers.get("content-type", "").lower()
        if not body or content_type.startswith("text/html"):
            return

        cached_headers = self._build_cache_headers(flow.response)
        self._store_in_cache(flow.request.pretty_url, body, cached_headers)

        # Remove conflicting cache validators/directives and mark immutable.
        for obsolete in ("pragma", "expires", "age", "etag", "last-modified"):
            if obsolete in flow.response.headers:
                del flow.response.headers[obsolete]
        flow.response.headers["Cache-Control"] = IMMUTABLE_CACHE_CONTROL


addons = [CdnAccel()]
