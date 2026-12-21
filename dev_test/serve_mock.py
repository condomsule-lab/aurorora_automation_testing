"""Serves mock_aurora.html for every path (single-page app). The mock data resets on each start."""
import http.server
import sys
import time
from pathlib import Path

HTML = Path(__file__).with_name("mock_aurora.html")
VERSION = str(time.time())


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = HTML.read_text(encoding="utf-8").replace("__SEED_VERSION__", VERSION).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"mock Aurora on http://127.0.0.1:{port}", flush=True)
    http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
