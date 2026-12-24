"""Test endpoint for telemetry.py: accepts POSTs, optionally stalls (--delay) or hangs, counts bytes."""

import argparse
import http.server
import threading
import time

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=8787)
ap.add_argument(
    "--delay",
    type=float,
    default=0.0,
    help="seconds to stall before replying (>telemetry timeout = hang)",
)
a = ap.parse_args()
stats = {"posts": 0, "bytes": 0}


class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("content-length", 0))
        stats["bytes"] += len(self.rfile.read(n))
        stats["posts"] += 1
        time.sleep(a.delay)
        try:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        except Exception:
            pass

    def log_message(self, *x):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), H)
threading.Thread(
    target=lambda: [time.sleep(30) or print(stats, flush=True) for _ in iter(int, 1)], daemon=True
).start()
srv.serve_forever()
