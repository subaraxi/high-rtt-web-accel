"""Local HTTP/2 edge proxy addon for high-RTT media acceleration.

Loads routing and rewrite rules from ``config/rules.local.json`` (falling back
to ``config/rules.example.json``), rewrites unscaled feed image URLs when not
browsing a detail view while enforcing prefix/suffix guards to prevent
double-prefixing pre-resized grid thumbnails, maintains an in-memory LRU cache,
and injects immutable browser caching headers so repeat views never hit
localhost or the origin CDN.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import logging
import os
from pathlib import Path
from typing import Any

from mitmproxy import ctx, http

logger = logging.getLogger(__name__)

IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"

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

        body = flow.response.content
        if body is None:
            return

        cached_headers = self._build_cache_headers(flow.response)
        self._store_in_cache(flow.request.pretty_url, body, cached_headers)

        # Remove conflicting cache validators/directives and mark immutable.
        for obsolete in ("pragma", "expires", "age", "etag", "last-modified"):
            if obsolete in flow.response.headers:
                del flow.response.headers[obsolete]
        flow.response.headers["Cache-Control"] = IMMUTABLE_CACHE_CONTROL


addons = [CdnAccel()]
