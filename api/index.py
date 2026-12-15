import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("STAFF_STATE_PATH", "/tmp/staff_state.json")
from staff.ui import Handler as _Handler
from urllib.parse import urlparse, parse_qs

class handler(_Handler):
    def _normalize(self):
        # Vercel rewrites every path to this function; recover the
        # original path from ?path= when present, else strip the
        # function prefix Vercel passes through.
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if "path" in qs:
            p = "/" + qs["path"][0].lstrip("/")
            rest = "&".join(f"{k}={v[0]}" for k, v in qs.items() if k != "path")
            self.path = p + (("?" + rest) if rest else "")
        elif parsed.path in ("/api/index", "/api/index.py", "/api"):
            self.path = "/"
        elif parsed.path.startswith("/api/index.py/"):
            self.path = parsed.path[len("/api/index.py"):] + (("?" + parsed.query) if parsed.query else "")
    def do_GET(self):
        self._normalize(); super().do_GET()
    def do_POST(self):
        self._normalize(); super().do_POST()
