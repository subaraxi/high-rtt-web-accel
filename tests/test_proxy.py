"""End-to-end tests: a real mitmdump, a real local image server, a broken DNS.

Run:  python3 -m unittest discover -s tests -v
Set MITMDUMP to choose the command, ADDON to test another copy of the addon.
"""

from concurrent.futures import ThreadPoolExecutor
import http.client
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
ADDON = Path(os.environ.get("ADDON", ROOT / "proxy" / "cdn_accel.py"))
MITMDUMP = os.environ.get("MITMDUMP", "mitmdump")
BIG = bytes(range(256)) * 2400  # 600 KiB
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 64


class Origin(http.server.BaseHTTPRequestHandler):
    hits: dict[str, int] = {}

    def do_GET(self):
        self.hits[self.path] = self.hits.get(self.path, 0) + 1
        kind, body = "image/png", PNG
        if self.path == "/empty.png":
            body = b""
        elif self.path == "/error.png":
            kind, body = "text/html", b"<h1>try later</h1>"
        elif self.path.startswith("/big"):
            return self.slow_big()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def slow_big(self):
        """Serve BIG at 200 KiB/s per connection, as a throttling CDN does."""
        start, end, wanted = 0, len(BIG), self.headers.get("Range")
        if wanted and "norange" not in self.path:
            start, end = wanted.removeprefix("bytes=").split("-")
            start, end = int(start), min(int(end) + 1, len(BIG))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end - 1}/{len(BIG)}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(end - start))
        self.end_headers()
        try:
            for at in range(start, end, 20480):
                time.sleep(0.1)
                self.wfile.write(BIG[at:min(at + 20480, end)])
        except OSError:
            pass

    def log_message(self, *args):
        pass


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class UnevenOrigin(Origin):
    """Like a CDN behind parallel routes: only every fourth connection is fast."""

    protocol_version = "HTTP/1.1"
    connections = 0
    lock = threading.Lock()

    def setup(self):
        super().setup()
        with self.lock:
            UnevenOrigin.connections += 1
            self.slow = UnevenOrigin.connections % 4 != 0

    def do_GET(self):
        start, end = self.headers.get("Range", f"bytes=0-{len(BIG) - 1}").removeprefix("bytes=").split("-")
        start, end = int(start), min(int(end) + 1, len(BIG))
        with self.lock:
            hits = self.hits[self.path] = self.hits.get(self.path, 0) + 1
        if self.path.startswith("/busy") and hits == 1:
            self.send_response(429)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if "Range" in self.headers else 200)
        if start == 0:  # Some servers of a CDN send an ETag and others do not.
            self.send_header("ETag", "abc")
        if "Range" in self.headers:
            self.send_header("Content-Range", f"bytes {start}-{end - 1}/{len(BIG)}")
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(end - start))
        self.end_headers()
        try:
            for at in range(start, end, 16384):
                if self.slow:
                    time.sleep(0.5)  # 32 KiB/s
                self.wfile.write(BIG[at:min(at + 16384, end)])
        except OSError:
            pass


@unittest.skipUnless(shutil.which(MITMDUMP), "mitmdump is not installed")
class ProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Origin.hits.clear()
        cls.origin = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        threading.Thread(target=cls.origin.serve_forever, daemon=True).start()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.memory = Path(cls.tmp.name) / "addresses.json"
        # As left by an earlier run. Nothing listens on 127.0.0.2.
        cls.memory.write_text(json.dumps({
            "remembered.flaky.test": ["127.0.0.1"], "moved.flaky.test": ["127.0.0.2"]}))
        config = Path(cls.tmp.name) / "rules.json"
        config.write_text(json.dumps({"intercept_hosts": [".flaky.test"], "rewrite_rules": [], "split_if_url_matches": "[?&]big=1",
            "share_connections": ["shared.flaky.test"],
            "address_memory": str(cls.memory)}))
        cls.port = free_port()
        cls.proxy = subprocess.Popen(
            [MITMDUMP, "-q", "--listen-host", "127.0.0.1", "-p", str(cls.port),
             "--set", f"confdir={cls.tmp.name}/mitm",
             "-s", str(ROOT / "tests" / "flaky_dns.py"), "-s", str(ADDON)],
            env={**os.environ, "CDN_ACCEL_CONFIG": str(config)},
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", cls.port), 1).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("mitmdump did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proxy.terminate()
        cls.proxy.wait(10)
        cls.origin.shutdown()
        cls.origin.server_close()
        cls.tmp.cleanup()

    def get(self, host: str, path: str):
        """Fetch through the proxy on a NEW connection, so the name is looked up again."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        url = f"http://{host}.flaky.test:{self.origin.server_port}{path}"
        conn.request("GET", url, headers={"Connection": "close"})
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response, body

    def test_failed_lookup_is_retried(self):
        response, body = self.get("servfail", "/a.png")
        self.assertEqual((response.status, body), (200, PNG))

    def test_unroutable_ipv6_only_answer_is_retried(self):
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
            if probe.connect_ex(("2001:db8::1", 9)) == 0:
                self.skipTest("this machine has an IPv6 route")
        response, body = self.get("v6only", "/b.png")
        self.assertEqual((response.status, body), (200, PNG))

    def test_last_good_address_is_used_when_dns_dies(self):
        self.assertEqual(self.get("later", "/c1.png")[0].status, 200)
        self.assertEqual(self.get("later", "/c2.png")[0].status, 200)

    def test_address_from_an_earlier_run_needs_no_dns(self):
        start = time.time()
        self.assertEqual(self.get("remembered", "/f.png")[0].status, 200)
        self.assertLess(time.time() - start, 1)

    def test_remembered_address_that_stopped_working_is_replaced(self):
        deadline = time.time() + 15
        while (status := self.get("moved", "/g.png")[0].status) != 200:
            self.assertLess(time.time(), deadline, f"still {status}")
            time.sleep(0.5)
        self.assertEqual(json.loads(self.memory.read_text())["moved.flaky.test"], ["127.0.0.1"])

    def test_simultaneous_pictures_share_one_lookup(self):
        with ThreadPoolExecutor(8) as pool:
            done = list(pool.map(lambda i: self.get("busy", f"/h{i}.png")[0].status, range(8)))
        self.assertEqual(done, [200] * 8)

    def test_large_picture_is_downloaded_in_parts(self):
        start = time.time()
        response, body = self.get("good", "/big.png?big=1")
        self.assertEqual((response.status, body), (200, BIG))
        self.assertNotIn("Content-Range", response.headers)
        self.assertLess(time.time() - start, 2.2)  # one connection needs 3 s
        self.assertEqual(self.get("good", "/big.png?big=1")[1], BIG)
        self.assertEqual(Origin.hits["/big.png?big=1"], 5)

    def test_server_without_ranges_still_works(self):
        response, body = self.get("good", "/big-norange.png?big=1")
        self.assertEqual((response.status, body), (200, BIG))

    def test_good_connections_are_used_again(self):
        uneven = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UnevenOrigin)
        self.addCleanup(uneven.server_close)
        self.addCleanup(uneven.shutdown)
        threading.Thread(target=uneven.serve_forever, daemon=True).start()

        def load(n):
            proxy = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
            start = time.time()
            proxy.request("GET", f"http://shared.flaky.test:{uneven.server_port}/{n}?big=1")
            body = proxy.getresponse().read()
            proxy.close()
            self.assertEqual(body, BIG)
            return time.time() - start

        load(0)  # Finds the good connections.
        opened = UnevenOrigin.connections
        with ThreadPoolExecutor(6) as pool:
            times = list(pool.map(load, range(1, 13)))
        self.assertLess(max(times), 2, times)
        self.assertLess(UnevenOrigin.connections - opened, 15)
        self.assertEqual(Origin.hits["/5?big=1"], 5)  # The parts were used, not thrown away.
        self.assertLess(load("busy"), 2)

    def test_dead_name_still_fails_quickly(self):
        start = time.time()
        self.assertEqual(self.get("dead", "/d.png")[0].status, 502)
        self.assertLess(time.time() - start, 10)

    def test_good_picture_is_cached(self):
        self.get("good", "/e.png")
        response, body = self.get("good", "/e.png")
        self.assertEqual(body, PNG)
        self.assertIn("immutable", response.headers["Cache-Control"])
        self.assertEqual(Origin.hits["/e.png"], 1)

    def test_empty_and_html_answers_are_not_cached(self):
        for path in ("/empty.png", "/error.png"):
            with self.subTest(path):
                self.get("good", path)
                response, _ = self.get("good", path)
                self.assertNotIn("immutable", response.headers.get("Cache-Control", ""))
                self.assertEqual(Origin.hits[path], 2)


if __name__ == "__main__":
    unittest.main()
