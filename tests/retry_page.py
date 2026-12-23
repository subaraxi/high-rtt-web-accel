"""Local page for checking browser/image-retry.user.js in a real browser.

Run:   python3 tests/retry_page.py 8765
Open:  http://127.0.0.1:8765/        script on:  the first three pictures recover
       http://127.0.0.1:8765/?off    script off: they stay broken
Each picture answers 502 a fixed number of times, then loads.
"""

import collections
import http.server
from pathlib import Path
import sys

SCRIPT = Path(__file__).resolve().parent.parent / "browser" / "image-retry.user.js"
SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80">'
       b'<rect width="80" height="80" fill="green"/></svg>')
FAILS = {"once": 1, "three": 3, "srcset": 1, "always": 10**9}
hits = collections.Counter()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path, _, query = self.path.partition("?")
        name = path.strip("/")
        if name in FAILS:
            hits[self.path] += 1
            good = hits[self.path] > FAILS[name]
            return self.reply(200 if good else 502, "image/svg+xml", SVG if good else b"")
        if name:
            return self.reply(404, "text/plain", b"")
        code = SCRIPT.read_text().replace("'cdn.example.com'", "'127.0.0.1'")
        script = "" if query == "off" else f"<script>{code}</script>"
        run = f"{query}{hits['page']}"
        hits["page"] += 1
        page = (f"<!doctype html>{script}"
                f"<img id=once src='/once?{run}'><img id=three src='/three?{run}'>"
                f"<img id=srcset srcset='/srcset?{run} 1x' src='/unused'>"
                f"<img id=always src='/always?{run}'>")
        self.reply(200, "text/html", page.encode())

    def reply(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
