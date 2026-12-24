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

Large media is loaded over connections that proved fast, because some routes to
a CDN lose packets. See ``GoodConnections``.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import socket
import ssl
import time
from typing import Any

import certifi
from mitmproxy import ctx, http
import mitmproxy_rs

logger = logging.getLogger(__name__)

IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"

# Waits before each direct question to the DNS server after a failed lookup.
DNS_RETRY_DELAYS = (0.0, 0.3, 1.0, 2.5)
DNS_QUERY_TIMEOUT = 3.0
DNS_REMEMBERED_NAMES = 2000
DNS_PARALLEL_LOOKUPS = 4
DNS_REFRESH_SECONDS = 600.0
DNS_FAILURE_PAUSE = 30.0
DNS_WARM_UP_PAUSE = 0.2

# Downloading a large picture in parts.
PART_BYTES = 128 * 1024
PART_CONNECTIONS = 24
PART_TRIES = 6
PART_TIMEOUT = 15.0
RACE_SECONDS = 1.0  # A part slower than this also starts on another connection.

# Keeping the connections that turned out fast.
GOOD_BYTES = 32 * 1024  # Too little data says nothing about a connection.
GOOD_BYTES_PER_SECOND = 512 * 1024
IDLE_SECONDS = 100.0
IDLE_CONNECTIONS = 12
WAIT_FOR_GOOD = 0.8
ENOUGH_GOOD = 8
SEARCH_CONNECTIONS = 6
SEARCH_PAUSE = 1.0
BUSY_PAUSE = 0.5  # After "429 Too Many Requests"; no search for BUSY_NO_SEARCH.
BUSY_NO_SEARCH = 30.0
PART_MAX_TOTAL = 32 * 1024 * 1024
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


def _memory_path(config: dict[str, Any]) -> Path:
    """Return the file that keeps CDN addresses between restarts."""
    if configured := config.get("address_memory"):
        return Path(configured).expanduser()
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "cdn-accel" / "addresses.json"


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


async def _ask_dns_server(host: str) -> list[str]:
    """Ask the network's DNS server for IPv4 addresses, past the system cache."""
    # A new resolver each time, so that it has no remembered failure either.
    resolver = mitmproxy_rs.dns.DnsResolver(name_servers=_dns_servers(), use_hosts_file=False)
    return await asyncio.wait_for(resolver.lookup_ipv4(host), DNS_QUERY_TIMEOUT)


class SteadyResolver:
    """Wrap an event loop's ``getaddrinfo`` for the intercepted hosts only.

    Some routers intermittently answer SERVFAIL, more so when a scrolling feed
    asks for dozens of names at once, or run DNS64 and return only a synthetic
    ``64:ff9b::`` IPv6 address on a network without an IPv6 route.
    systemd-resolved then repeats that failure for about 10 seconds.

    So a known name is answered from memory at once and refreshed in the
    background. The memory is kept on disk. Only an unknown name waits for DNS:
    the system first, then the network's DNS server directly. Few questions run
    at the same time, and connections to one name share one lookup.
    """

    def __init__(self, original: Any, is_target: Any, memory_path: Path) -> None:
        self.original = original
        self.is_target = is_target
        self.memory_path = memory_path
        self.known: OrderedDict[str, list[str]] = OrderedDict()
        self.fresh_until: dict[str, float] = {}
        self.suspect: set[str] = set()
        self.lookups: dict[str, asyncio.Task[list[str]]] = {}
        self.slots = asyncio.Semaphore(DNS_PARALLEL_LOOKUPS)
        self.load()

    async def __call__(self, host: Any, port: Any, **kwargs: Any) -> list[Any]:
        if not isinstance(host, str) or not self.is_target(host):
            return await self.original(host, port, **kwargs)
        host = host.lower()
        addresses = self.known.get(host)
        if addresses is None:
            # shield: a browser that gives up must not cancel the shared lookup.
            addresses = await asyncio.shield(self.lookup(host))
        elif host in self.suspect:
            try:
                addresses = await asyncio.wait_for(
                    asyncio.shield(self.lookup(host)), DNS_QUERY_TIMEOUT
                )
            except (OSError, TimeoutError):
                logger.info("DNS failed for %s, using its last good address", host)
        elif self.fresh_until.get(host, 0) < time.monotonic():
            self.lookup(host)
        return [self._info(address, port) for address in addresses]

    @staticmethod
    def _info(address: str, port: Any) -> tuple[Any, ...]:
        if ":" in address:
            family, target = socket.AF_INET6, (address, port, 0, 0)
        else:
            family, target = socket.AF_INET, (address, port)
        return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", target)

    def lookup(self, host: str) -> asyncio.Task[list[str]]:
        """Start a lookup, or join the one already running for this name."""
        task = self.lookups.get(host)
        if task is None:
            task = asyncio.get_running_loop().create_task(self._lookup(host))
            self.lookups[host] = task
            task.add_done_callback(lambda done: self._finished(host, done))
        return task

    def _finished(self, host: str, task: asyncio.Task[list[str]]) -> None:
        self.lookups.pop(host, None)
        if not task.cancelled():
            task.exception()  # Mark it as seen; a background refresh may fail.

    async def _lookup(self, host: str) -> list[str]:
        error: Exception = socket.gaierror(socket.EAI_AGAIN, f"no routable address for {host}")
        for delay in (None, *DNS_RETRY_DELAYS):
            if delay:
                await asyncio.sleep(delay)
            try:
                async with self.slots:
                    if delay is None:
                        found = await self.original(host, 443, type=socket.SOCK_STREAM)
                        addresses = [i[4][0] for i in found if _has_route(i[0], i[4])]
                    else:
                        addresses = await _ask_dns_server(host)
            except (OSError, ValueError, TimeoutError) as exc:
                logger.info("DNS lookup for %s failed: %r", host, exc)
                if isinstance(exc, socket.gaierror):
                    error = exc
                continue
            if addresses:
                self._remember(host, list(dict.fromkeys(addresses)))
                return self.known[host]
        # Do not ask again at every request while the router is struggling.
        self.fresh_until[host] = time.monotonic() + DNS_FAILURE_PAUSE
        raise error

    def _remember(self, host: str, addresses: list[str]) -> None:
        changed = self.known.get(host) != addresses
        self.known[host] = addresses
        self.known.move_to_end(host)
        self.fresh_until[host] = time.monotonic() + DNS_REFRESH_SECONDS
        self.suspect.discard(host)
        while len(self.known) > DNS_REMEMBERED_NAMES:
            old, _ = self.known.popitem(last=False)
            self.fresh_until.pop(old, None)
        if changed:
            self.save()

    async def warm_up(self) -> None:
        """Refresh every remembered name, one by one to spare the router."""
        for host in list(self.known):
            with contextlib.suppress(OSError, TimeoutError):
                await self.lookup(host)
            await asyncio.sleep(DNS_WARM_UP_PAUSE)

    def load(self) -> None:
        try:
            data = json.loads(self.memory_path.read_text(encoding="utf-8"))
            for host, addresses in data.items():
                for address in addresses:
                    ipaddress.ip_address(address)
                if addresses and self.is_target(host):
                    self.known[host] = addresses
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            logger.warning("ignoring address memory %s: %s", self.memory_path, exc)

    def save(self) -> None:
        try:
            self.memory_path.parent.mkdir(parents=True, exist_ok=True)
            part = self.memory_path.with_suffix(".part")
            part.write_text(json.dumps(self.known, indent=0), encoding="utf-8")
            part.replace(self.memory_path)
        except OSError as exc:
            logger.warning("cannot save address memory %s: %s", self.memory_path, exc)


class Connection:
    """One HTTP/1.1 connection to a CDN."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.good = False
        self.idle_since = 0.0
        cert = writer.get_extra_info("peercert") or {}
        self.names = tuple(n.lower() for kind, n in cert.get("subjectAltName", ()) if kind == "DNS")

    def usable(self) -> bool:
        fresh = time.monotonic() - self.idle_since < IDLE_SECONDS
        return fresh and not self.reader.at_eof() and not self.writer.is_closing()

    def covers(self, host: str) -> bool:
        """Tell whether the server's certificate is also valid for ``host``."""
        return host in self.names or f"*.{host.partition('.')[2]}" in self.names


class GoodConnections:
    """Keep the fast connections and use them again.

    The way to a CDN can consist of many parallel routes, some of which lose
    packets. The port numbers of a connection choose its route, so a connection
    stays fast, or stays slow, for its whole life. Measured on VK: 3 of 10
    connections needed 0.1 s for 128 KB, the other 7 about 4 s.

    Hosts matching ``share_connections`` are one CDN whose servers all answer
    for each other, so they share their connections.
    """

    def __init__(self, shared: tuple[str, ...]) -> None:
        self.shared = shared
        self.idle: dict[Any, list[Connection]] = {}
        self.busy: dict[Any, set[Connection]] = {}
        self.waiting: dict[Any, list[asyncio.Future[Connection]]] = {}
        self.setup: dict[Any, float] = {}
        self.tls = ssl.create_default_context(cafile=certifi.where())

    def is_shared(self, host: str) -> bool:
        return any(host_matches(host, pattern) for pattern in self.shared)

    def key(self, request: http.Request) -> Any:
        host = request.pretty_host.lower()
        return (request.scheme, request.port, "" if self.is_shared(host) else host)

    def count(self, key: Any) -> int:
        self._drop_old(key)
        return len(self.idle.get(key, ())) + len(self.busy.get(key, ()))

    async def take(self, request: http.Request, new: bool = False) -> Connection:
        """Return a good idle connection, or wait shortly for one, or open one."""
        key, host = self.key(request), request.pretty_host.lower()
        if not new:
            self._drop_old(key)
            idle = self.idle.get(key, [])
            for conn in reversed(idle):
                if self._fits(conn, request.scheme, host):
                    idle.remove(conn)
                    self.busy.setdefault(key, set()).add(conn)
                    return conn
            if self.busy.get(key) and (conn := await self._wait(key)):
                if self._fits(conn, request.scheme, host):
                    return conn
                self.give(key, conn)
        begun = time.monotonic()
        conn = Connection(*await asyncio.open_connection(
            host, request.port, ssl=self.tls if request.scheme == "https" else None
        ))
        took = time.monotonic() - begun
        self.setup[key] = min(took, self.setup.get(key, took))
        return conn

    @staticmethod
    def _fits(conn: Connection, scheme: str, host: str) -> bool:
        return scheme != "https" or conn.covers(host)

    async def _wait(self, key: Any) -> Connection | None:
        future = asyncio.get_running_loop().create_future()
        queue = self.waiting.setdefault(key, [])
        queue.append(future)
        try:
            await asyncio.wait([future], timeout=WAIT_FOR_GOOD)
            return future.result() if future.done() else None
        except asyncio.CancelledError:
            if future.done():
                self.give(key, future.result())
            raise
        finally:
            if future in queue:
                queue.remove(future)

    def judge(self, key: Any, conn: Connection, size: int, seconds: float) -> None:
        """Decide from one answer whether this connection is a fast one."""
        if size >= GOOD_BYTES:
            conn.good = seconds < 2 * self.setup.get(key, 0) + size / GOOD_BYTES_PER_SECOND

    def give(self, key: Any, conn: Connection) -> None:
        """Take a connection back after a complete answer. Only good ones stay."""
        queue = self.waiting.get(key)
        idle = self.idle.setdefault(key, [])
        if conn.good and queue:
            self.busy.setdefault(key, set()).add(conn)
            queue.pop(0).set_result(conn)
        elif conn.good and len(idle) < IDLE_CONNECTIONS:
            self.busy.get(key, set()).discard(conn)
            conn.idle_since = time.monotonic()
            idle.append(conn)
            asyncio.get_running_loop().call_later(IDLE_SECONDS + 1, self._drop_old, key)
        else:
            self.drop(key, conn)

    def drop(self, key: Any, conn: Connection) -> None:
        self.busy.get(key, set()).discard(conn)
        conn.writer.close()

    def _drop_old(self, key: Any) -> None:
        idle = self.idle.get(key, [])
        for conn in [c for c in idle if not c.usable()]:
            idle.remove(conn)
            conn.writer.close()


class PartDownloader:
    """Download one picture as ranges, over connections known to be fast.

    A part that takes too long also starts on another connection, and the first
    complete answer wins. Any problem returns ``None`` and mitmproxy loads the
    picture normally.
    """

    FORWARD = ("user-agent", "accept", "accept-language", "referer", "origin")

    def __init__(self, shared: tuple[str, ...] = ()) -> None:
        self.running: dict[str, asyncio.Task[tuple[bytes, dict[str, str]] | None]] = {}
        self.slots = asyncio.Semaphore(PART_CONNECTIONS)
        self.connections = GoodConnections(shared)
        self.searches: set[asyncio.Task[Any]] = set()
        self.next_search: dict[Any, float] = {}

    async def fetch(self, request: http.Request) -> tuple[bytes, dict[str, str]] | None:
        """Download ``request``; simultaneous requests for one URL share the work."""
        url = request.pretty_url
        task = self.running.get(url)
        if task is None:
            task = asyncio.create_task(self._fetch(request.copy()))
            self.running[url] = task
            task.add_done_callback(lambda _: self.running.pop(url, None))
        return await asyncio.shield(task)

    async def _fetch(self, request: http.Request) -> tuple[bytes, dict[str, str]] | None:
        try:
            first, total, headers = await self._part(request, 0)
            if total > PART_MAX_TOTAL:
                return None
            rest = await asyncio.gather(
                *(self._part(request, start) for start in range(PART_BYTES, total, PART_BYTES))
            )
        except (OSError, EOFError, ValueError, KeyError, asyncio.LimitOverrunError) as exc:
            logger.info("download in parts failed for %s: %r", request.pretty_host, exc)
            return None
        # Some servers of one CDN send no ETag, so only two different ones count.
        tags = {h["etag"] for h in (headers, *(h for _, _, h in rest)) if "etag" in h}
        if len(tags) > 1 or any(size != total for _, size, _ in rest):
            return None
        body = b"".join([first, *(part for part, _, _ in rest)])
        return (body, headers) if len(body) == total else None

    async def _part(self, request: http.Request, start: int) -> tuple[bytes, int, dict[str, str]]:
        """Get one part, on more connections when the first one is slow or fails."""
        running: set[asyncio.Task[Any]] = set()
        started = 0
        async with self.slots, asyncio.timeout(PART_TIMEOUT):
            try:
                while True:
                    if started < PART_TRIES:
                        running.add(asyncio.create_task(self._part_once(request, start)))
                        started += 1
                    done, running = await asyncio.wait(
                        running,
                        timeout=RACE_SECONDS if started < PART_TRIES else None,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    errors = [task.exception() for task in done]
                    for task, error in zip(done, errors):
                        if error is None:
                            return task.result()
                    for error in errors:
                        if not isinstance(error, (OSError, EOFError)):
                            raise error
                        if not running and started == PART_TRIES:
                            raise error
            finally:
                for task in running:
                    task.cancel()

    def _search(self, request: http.Request) -> None:
        """Try several new connections at once when too few good ones are left."""
        key, now = self.connections.key(request), time.monotonic()
        if not self.connections.is_shared(request.pretty_host):
            return
        if self.connections.count(key) >= ENOUGH_GOOD or now < self.next_search.get(key, 0):
            return
        self.next_search[key] = now + SEARCH_PAUSE
        for _ in range(SEARCH_CONNECTIONS):
            task = asyncio.create_task(self._try_new(request))
            self.searches.add(task)
            task.add_done_callback(self.searches.discard)

    async def _try_new(self, request: http.Request) -> None:
        with contextlib.suppress(OSError, EOFError, ValueError, KeyError, asyncio.LimitOverrunError):
            async with asyncio.timeout(RACE_SECONDS):
                await self._part_once(request, 0, new=True)

    async def _part_once(
        self, request: http.Request, start: int, new: bool = False
    ) -> tuple[bytes, int, dict[str, str]]:
        key = self.connections.key(request)
        conn = await self.connections.take(request, new)
        keep = False
        try:
            begun = time.monotonic()
            result = await self._ask(conn, request, start, new)
            self.connections.judge(key, conn, len(result[0]), time.monotonic() - begun)
            keep = result[2].get("connection", "").lower() != "close"
            return result
        finally:
            if keep:
                self.connections.give(key, conn)
            else:
                self.connections.drop(key, conn)

    async def _ask(
        self, conn: Connection, request: http.Request, start: int, searching: bool
    ) -> tuple[bytes, int, dict[str, str]]:
        lines = [
            f"GET {request.path} HTTP/1.1",
            f"Host: {request.pretty_host}",
            f"Range: bytes={start}-{start + PART_BYTES - 1}",
            "Accept-Encoding: identity",
            *(f"{n}: {request.headers[n]}" for n in self.FORWARD if n in request.headers),
        ]
        conn.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8", "surrogateescape"))
        await conn.writer.drain()
        head = (await conn.reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        status = head[0].split(" ")[1:2]
        if status in (["429"], ["503"]):
            self.next_search[self.connections.key(request)] = time.monotonic() + BUSY_NO_SEARCH
            await asyncio.sleep(BUSY_PAUSE)
            raise ConnectionError(f"server is busy: {head[0]}")
        if status != ["206"]:
            raise ValueError(f"no range support: {head[0]}")
        pairs = (line.split(":", 1) for line in head[1:] if ":" in line)
        headers = {name.strip().lower(): value.strip() for name, value in pairs}
        if not head[0].startswith("HTTP/1.1"):
            headers["connection"] = "close"
        span, total = headers["content-range"].removeprefix("bytes ").split("/")
        first, last = map(int, span.split("-"))
        if first != start or "transfer-encoding" in headers:
            raise ValueError("wrong range")
        if not searching and last - first + 1 >= 2 * GOOD_BYTES:
            self._search(request)
        return await conn.reader.readexactly(last - first + 1), int(total), headers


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
        self.resolver: SteadyResolver | None = None
        self.parts: PartDownloader | None = None
        split = self.config.get("split_if_url_matches")
        self.split_pattern: re.Pattern[str] | None = re.compile(split) if split else None

    def load(self, loader: Any) -> None:
        """Apply mitmproxy options when the addon is loaded."""
        # Do not open a connection of mitmproxy's own before one is needed. It
        # would delay each new host, and most pictures come from the RAM cache or
        # the good connections.
        ctx.options.update(connection_strategy="lazy", upstream_cert=False)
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
        self.resolver = SteadyResolver(
            loop.getaddrinfo, self._is_target_host, _memory_path(self.config)
        )
        loop.getaddrinfo = self.resolver  # type: ignore[method-assign]
        self.parts = PartDownloader(tuple(self.config.get("share_connections", ())))
        self.warm_up = loop.create_task(self.resolver.warm_up())

    def server_connect_error(self, data: Any) -> None:
        """Look a name up again when its remembered address stops working."""
        host = str(data.server.address[0]).lower()
        if self.resolver and host in self.resolver.known and "disconnect" not in str(data.server.error):
            self.resolver.suspect.add(host)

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

    async def request(self, flow: http.HTTPFlow) -> None:
        """Rewrite feed requests, serve RAM hits, and split large downloads."""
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
            return

        private = any(n in flow.request.headers for n in ("range", "cookie", "authorization"))
        if self.parts and self.split_pattern and not private:
            if self.split_pattern.search(cache_key):
                if done := await self.parts.fetch(flow.request):
                    body, raw_headers = done
                    for name in ("content-range", "connection", "keep-alive"):
                        raw_headers.pop(name, None)
                    flow.response = http.Response.make(200, body, raw_headers)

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
