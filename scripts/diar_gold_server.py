"""Local diarization labeling page.

    python scripts/diar_gold_server.py [port]  ->  http://127.0.0.1:8766/?t=TOKEN

Stdlib only. Serves ~/.cache/citypods/diar-gold (clips, tasks.json) and saves labels/<sid>.json
atomically. Label file: {sid, status: todo|in-progress|done, notes, speakers: {name: {role}},
turns: [{start, end, speaker, overlap}]}
"""

import json
import re
import secrets
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path.home() / ".cache/citypods/diar-gold"
TOKEN = ""  # set by load_token() at startup; importing this module touches no files
SID = re.compile(r"^[0-9a-f]{12}$")
PAGE = Path(__file__).with_name("diar_gold_page.html")


def load_token() -> str:
    path = ROOT / ".page_token"
    if not path.exists():
        ROOT.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(18))
        path.chmod(0o600)
    return path.read_text().strip()


class H(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def _ok(self):
        return bool(TOKEN) and (self.headers.get("x-token") == TOKEN or f"t={TOKEN}" in self.path)

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            if not self._ok():
                return self._json({"error": "token"}, 403)
            b = PAGE.read_bytes()
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.send_header("content-length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if path == "/api/tasks":
            if not self._ok():
                return self._json({"error": "token"}, 403)
            tasks = json.loads((ROOT / "tasks.json").read_text())
            for t in tasks:
                lp = ROOT / "labels" / f"{t['sid']}.json"
                t["status"] = (
                    json.loads(lp.read_text()).get("status", "todo") if lp.exists() else "todo"
                )
            return self._json(tasks)
        m = re.match(r"^/api/label/([0-9a-f]{12})$", path)
        if m:
            if not self._ok():
                return self._json({"error": "token"}, 403)
            lp = ROOT / "labels" / f"{m.group(1)}.json"
            return self._json(json.loads(lp.read_text()) if lp.exists() else None)
        if path.startswith("/clips/") and SID.match(Path(path).stem):
            return super().do_GET()
        self.send_error(404)

    def do_POST(self):
        m = re.match(r"^/api/label/([0-9a-f]{12})$", self.path.split("?")[0])
        if not m or not self._ok():
            return self._json({"error": "bad request"}, 403)
        data = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
        data["sid"] = m.group(1)
        lp = ROOT / "labels" / f"{m.group(1)}.json"
        tmp = lp.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(lp)
        self._json({"ok": True})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8766
    TOKEN = load_token()
    (ROOT / "labels").mkdir(exist_ok=True)
    print(f"http://127.0.0.1:{port}/?t={TOKEN}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
