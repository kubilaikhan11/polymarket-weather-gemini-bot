#!/usr/bin/env python3
"""
Lightweight local server for Polymarket Live Arbitrage Alert Radar.
Menjalankan scanner secara berkala di background dan menyediakan endpoint:
  GET /api/scan?capital=100&events=120  -> JSON hasil scan live terbaru
  GET /                                 -> Web Alert Dashboard
"""

import http.server
import json
import os
import threading
import time
import urllib.parse
from scanner import scan_polymarket

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_LOCK = threading.Lock()
CACHE = {"data": None, "updated_at": 0.0, "capital": 100.0, "events": 120}


def get_or_refresh(capital: float = 100.0, events: int = 120, force: bool = False):
    now = time.time()
    with CACHE_LOCK:
        stale = (now - CACHE["updated_at"]) > 20.0
        changed = (abs(CACHE["capital"] - capital) > 1e-6) or (CACHE["events"] != events)
        if CACHE["data"] is not None and not stale and not changed and not force:
            return CACHE["data"]

    data = scan_polymarket(event_limit=events, capital_usd=capital)
    with CACHE_LOCK:
        CACHE["data"] = data
        CACHE["updated_at"] = time.time()
        CACHE["capital"] = capital
        CACHE["events"] = events
    return data


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/scan":
            qs = urllib.parse.parse_qs(parsed.query)
            capital = float(qs.get("capital", ["100"])[0])
            events = int(qs.get("events", ["120"])[0])
            force = qs.get("force", ["0"])[0] == "1"
            try:
                data = get_or_refresh(capital=max(10.0, min(50000.0, capital)), events=max(20, min(200, events)), force=force)
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                err = json.dumps({"error": str(exc)}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(err)
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    print(f"Polymarket Arb API listening on http://127.0.0.1:{port}/api/scan")
    http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
