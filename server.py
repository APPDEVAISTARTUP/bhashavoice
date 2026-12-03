"""Local dev server for BhashaVoice.

    pip install -r requirements.txt
    python3 server.py        # then open http://localhost:8000

Serves the site from public/ and the API from api/index.py (the same code Vercel runs).
"""

import json
import mimetypes
import os
from http.server import ThreadingHTTPServer
from pathlib import Path

from api.index import VOICES, Handler  # importing loads .env and the Sarvam client

PUBLIC = (Path(__file__).parent / "public").resolve()
# Same headers vercel.json sets in production, so problems show up locally too.
SECURITY_HEADERS = {h["key"]: h["value"] for h in json.load(open(Path(__file__).parent / "vercel.json"))["headers"][0]["headers"]}
mimetypes.add_type("image/avif", ".avif")


class LocalHandler(Handler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            return super().do_GET()
        if path == "/":  # signed-out visitors get the landing page, like the Vercel rewrite
            f = PUBLIC / ("app.html" if "bv_session=" in (self.headers.get("Cookie") or "") else "landing.html")
        else:
            f = (PUBLIC / path.lstrip("/")).resolve()
            if not f.is_relative_to(PUBLIC) or not f.is_file():
                f = PUBLIC / "app.html"
        self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream", SECURITY_HEADERS)


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    print(f"BhashaVoice running on http://{host}:{port}  ({len(VOICES)} voices loaded)")
    ThreadingHTTPServer((host, port), LocalHandler).serve_forever()
