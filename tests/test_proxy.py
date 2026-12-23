"""End-to-end tests: a real mitmdump, a real local image server, a broken DNS.

Run:  python3 -m unittest discover -s tests -v
Set MITMDUMP to choose the command, ADDON to test another copy of the addon.
"""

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
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(shutil.which(MITMDUMP), "mitmdump is not installed")
class ProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Origin.hits.clear()
        cls.origin = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        threading.Thread(target=cls.origin.serve_forever, daemon=True).start()
        cls.tmp = tempfile.TemporaryDirectory()
        config = Path(cls.tmp.name) / "rules.json"
        config.write_text(json.dumps({"intercept_hosts": [".flaky.test"], "rewrite_rules": []}))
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
