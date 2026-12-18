#!/usr/bin/env python3
"""
Google Cloud Run Full-Stack Web App:
Polymarket 24-Hour Weather Scanner + Gemini AI Analyzer

Endpoint:
  GET /             -> Dashboard Web Interaktif (otomatis scan & tampilkan analisa Gemini)
  GET /api/analyze  -> JSON hasil scan live METAR + Open-Meteo + CLOB + Gemini AI
                       Query params: capital=100, max_events=35, model=gemini-2.5-flash, force=0
  GET /healthz      -> Health check untuk Google Cloud Run
"""

import http.server
import json
import os
import threading
import time
import urllib.parse
from typing import Any, Dict

import weather_gemini_bot as wb

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
wb.load_dotenv_simple(os.path.join(BASE_DIR, ".env"))

CACHE_LOCK = threading.Lock()
CACHE_TTL_SEC = int(os.environ.get("CACHE_TTL_SEC", "60"))
CACHE: Dict[str, Any] = {
    "key": None,
    "updated_at": 0.0,
    "data": None,
}

UI_PATH = os.path.join(BASE_DIR, "webapp_ui.html")


def run_live_analysis(capital: float, max_events: int, model: str, force: bool = False) -> Dict[str, Any]:
    cache_key = (round(capital, 2), max_events, model)
    now = time.time()

    with CACHE_LOCK:
        if (
            not force
            and CACHE["data"] is not None
            and CACHE["key"] == cache_key
            and (now - CACHE["updated_at"]) < CACHE_TTL_SEC
        ):
            cached = dict(CACHE["data"])
            cached["from_cache"] = True
            cached["cache_age_sec"] = round(now - CACHE["updated_at"], 1)
            return cached

    t0 = time.time()
    dataset = wb.collect_weather_intelligence(max_events=max_events, budget_usd=capital)
    gemini_enabled = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    gemini_res = wb.call_gemini_analyzer(dataset, model=model) if gemini_enabled else None

    result = {
        **dataset,
        "gemini_enabled": gemini_enabled,
        "gemini_model": model,
        "gemini_analysis": gemini_res,
        "total_seconds": round(time.time() - t0, 2),
        "from_cache": False,
        "cache_age_sec": 0.0,
    }

    with CACHE_LOCK:
        CACHE["key"] = cache_key
        CACHE["updated_at"] = time.time()
        CACHE["data"] = result

    return result


class WeatherWebHandler(http.server.BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/healthz":
            self._send_json(200, {"status": "ok", "gemini_key_configured": bool(os.environ.get("GEMINI_API_KEY", "").strip())})
            return

        if parsed.path == "/api/analyze":
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                capital = max(10.0, min(10000.0, float(qs.get("capital", ["100"])[0])))
                max_events = max(10, min(50, int(qs.get("max_events", ["35"])[0])))
                model = qs.get("model", [os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")])[0]
                if model not in ("gemini-3-flash-preview", "gemini-flash-lite-latest", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"):
                    model = "gemini-3-flash-preview"
                force = qs.get("force", ["0"])[0] == "1"
                data = run_live_analysis(capital=capital, max_events=max_events, model=model, force=force)
                self._send_json(200, data)
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if parsed.path in ("/", "/index.html"):
            try:
                with open(UI_PATH, "rb") as f:
                    html = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
            except FileNotFoundError:
                self._send_json(500, {"error": "webapp_ui.html tidak ditemukan"})
            return

        self._send_json(404, {"error": "Not found"})

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[http] {self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), WeatherWebHandler)
    has_key = "AKTIF" if os.environ.get("GEMINI_API_KEY", "").strip() else "BELUM DISET (mode detektor meteorologi saja)"
    print(f"Polymarket Weather + Gemini WebApp aktif di http://0.0.0.0:{port} | GEMINI_API_KEY: {has_key}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
