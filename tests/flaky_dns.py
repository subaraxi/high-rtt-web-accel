"""mitmproxy test addon: replace DNS with one that fails like a bad router.

Load it BEFORE proxy/cdn_accel.py. The system lookup and the direct question to
the DNS server fail separately, because systemd-resolved repeats a failure for
about 10 seconds while the router itself already answers again.

name                     system lookup                   direct question
good.flaky.test          works                           not needed
shared.flaky.test        works                           not needed
servfail.flaky.test      always fails                    fails once, then works
v6only.flaky.test        only an unroutable IPv6         works
later.flaky.test         works once, then fails          always fails
remembered.flaky.test    always fails                    always fails
moved.flaky.test         fails once, then works          always fails
busy.flaky.test          works once, after 6 seconds     always fails
dead.flaky.test          always fails                    always fails
"""

import asyncio
import collections
import socket

import mitmproxy_rs

V4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1",))
# Documentation prefix (RFC 3849): never a usable destination.
V6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1",))
FAIL = None

SYSTEM = {
    "good.flaky.test": lambda n: V4,
    "shared.flaky.test": lambda n: V4,
    "servfail.flaky.test": lambda n: FAIL,
    "v6only.flaky.test": lambda n: V6,
    "later.flaky.test": lambda n: V4 if n == 1 else FAIL,
    "moved.flaky.test": lambda n: FAIL if n == 1 else V4,
    "busy.flaky.test": lambda n: V4 if n == 1 else FAIL,
    "remembered.flaky.test": lambda n: FAIL,
    "dead.flaky.test": lambda n: FAIL,
}
DIRECT = {
    "servfail.flaky.test": lambda n: n > 1,
    "v6only.flaky.test": lambda n: True,
}
calls = collections.Counter()


class FakeDnsResolver:
    def __init__(self, **kwargs):
        pass

    async def lookup_ipv4(self, host):
        calls["direct", host] += 1
        if DIRECT.get(host, lambda n: False)(calls["direct", host]):
            return ["127.0.0.1"]
        raise socket.gaierror(-3, "SERVFAIL")


mitmproxy_rs.dns.DnsResolver = FakeDnsResolver


def running():
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo

    async def flaky(host, port, **kwargs):
        rule = SYSTEM.get(host)
        if rule is None:
            return await original(host, port, **kwargs)
        calls[host] += 1
        answer = rule(calls[host])
        if host.startswith("busy") and answer is not FAIL:
            await asyncio.sleep(6)
        if answer is FAIL:
            raise socket.gaierror(-2, "Name or service not known")
        family, kind, proto, name, address = answer
        tail = (port,) if family == socket.AF_INET else (port, 0, 0)
        return [(family, kind, proto, name, address + tail)]

    loop.getaddrinfo = flaky
