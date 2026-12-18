#!/usr/bin/env python3
"""
Google Cloud Run Full-Stack Web App:
Polymarket 24-Hour Weather Scanner + Gemini 4 Carbon Strict 99% Analyzer
(Dilengkapi Autentikasi Login Cookie HMAC-SHA256 & Secret Manager)

Endpoint:
  GET  /             -> Dashboard Web Interaktif (wajib login jika auth aktif)
  GET  /login        -> Halaman Login Akses Pribadi
  POST /login        -> Verifikasi kredensial & terbitkan cookie sesi HttpOnly
  GET  /logout       -> Hapus sesi & kembali ke halaman login
  GET  /api/analyze  -> JSON hasil scan live METAR + Ensemble ECMWF/GFS + CLOB + Gemini 4 (wajib login)
  GET  /healthz      -> Health check untuk Google Cloud Run
"""

import base64
import hashlib
import hmac
import http.cookies
import http.server
import json
import os
import secrets
import signal
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import weather_gemini_bot as wb
import poly_autotrader as pat

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
wb.load_dotenv_simple(os.path.join(BASE_DIR, ".env"))

CACHE_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()
CACHE_TTL_SEC = int(os.environ.get("CACHE_TTL_SEC", "60"))
CACHE: Dict[str, Any] = {
    "key": None,
    "updated_at": 0.0,
    "data": None,
}

ALLOWED_MODELS = (
    "gemini-4-carbon",
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)

UI_PATH = os.path.join(BASE_DIR, "webapp_ui.html")
SESSION_COOKIE_NAME = "pw_session"
SESSION_TTL_SEC = 7 * 24 * 3600  # 7 hari

# Rate limiter sederhana anti brute-force login (maks 8 gagal per 5 menit per IP)
LOGIN_LOCK = threading.Lock()
LOGIN_FAILS: Dict[str, List[float]] = {}
MAX_LOGIN_FAILS = 8
LOGIN_WINDOW_SEC = 300

_EPHEMERAL_SESSION_SECRET = secrets.token_hex(32)


def _sync_daemon_scan_to_cache(result: Dict[str, Any]) -> None:
    cap = round(float(result.get("budget_usd") or 100.0), 2)
    evs = int(result.get("events_analyzed") or 35)
    model = str(result.get("gemini_model") or "gemini-4-carbon")
    rp = str(result.get("risk_profile") or TRADER.config.get("risk_profile") or "strict")
    with CACHE_LOCK:
        CACHE["key"] = (cap, evs, model, rp)
        CACHE["updated_at"] = time.time()
        CACHE["data"] = result


TRADER = pat.WeatherAutoTrader(on_scan_complete=_sync_daemon_scan_to_cache)


def _load_auth_config() -> Tuple[str, str, str]:
    """
    Baca kredensial login dari environment / Secret Manager tanpa hardcode di kode.
    Mendukung `APP_AUTH_SECRET_JSON` (JSON: {"user","pass","session_secret"})
    atau variabel terpisah `APP_AUTH_USER`, `APP_AUTH_PASS`, `APP_SESSION_SECRET`.
    """
    user = ""
    password = ""
    session_secret = ""

    raw_json = os.environ.get("APP_AUTH_SECRET_JSON", "").strip()
    if raw_json:
        try:
            obj = json.loads(raw_json)
            user = str(obj.get("user") or "").strip()
            password = str(obj.get("pass") or "")
            session_secret = str(obj.get("session_secret") or "").strip()
        except Exception:
            pass

    if not user:
        user = os.environ.get("APP_AUTH_USER", "").strip()
    if not password:
        password = os.environ.get("APP_AUTH_PASS", "")
    if not session_secret:
        session_secret = os.environ.get("APP_SESSION_SECRET", "").strip()

    if not session_secret:
        # Turunkan deterministik dari password jika disediakan agar sesi tetap konsisten antar instance Cloud Run
        if user and password:
            session_secret = hashlib.sha256(f"pw-session-v1:{user}:{password}".encode("utf-8")).hexdigest()
        else:
            session_secret = _EPHEMERAL_SESSION_SECRET

    return user, password, session_secret


AUTH_USER, AUTH_PASS, SESSION_SECRET = _load_auth_config()
AUTH_ENABLED = bool(AUTH_USER and AUTH_PASS)


def _sign_session(username: str, exp_ts: int) -> str:
    payload = f"{username}|{exp_ts}".encode("utf-8")
    sig = hmac.new(SESSION_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    token = base64.urlsafe_b64encode(f"{username}|{exp_ts}|{sig}".encode("utf-8")).decode("ascii")
    return token


def _verify_session_token(token: str) -> Optional[str]:
    if not token:
        return None
    try:
        decoded = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        parts = decoded.split("|")
        if len(parts) != 3:
            return None
        username, exp_str, sig = parts
        exp_ts = int(exp_str)
        if exp_ts < int(time.time()):
            return None
        if not hmac.compare_digest(username, AUTH_USER):
            return None
        expected_sig = hmac.new(
            SESSION_SECRET.encode("utf-8"),
            f"{username}|{exp_ts}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        return username
    except Exception:
        return None


def _render_login_html(error_msg: str = "") -> bytes:
    err_html = (
        f'<div class="err-box">{error_msg}</div>' if error_msg else ""
    )
    html = f"""<!DOCTYPE html>
<html lang="id">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Login — Polymarket Weather 24h &amp; Gemini 4 Carbon</title>
  <style>
    :root {{
      --bg: #f8fafc; --card: #ffffff; --border: #e2e8f0;
      --fg: #0f172a; --muted: #475569; --primary: #0f766e; --primary-fg: #ffffff; --error: #b91c1c;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0b1117; --card: #121a24; --border: #263447;
        --fg: #f1f5f9; --muted: #94a3b8; --primary: #14b8a6; --primary-fg: #042f2e; --error: #f87171;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: var(--bg); color: var(--fg); padding: 16px;
    }}
    .box {{
      width: 100%; max-width: 390px; background: var(--card); border: 1px solid var(--border);
      border-radius: 14px; padding: 26px 24px; box-shadow: 0 10px 30px rgba(0,0,0,0.08);
    }}
    h1 {{ margin: 0 0 6px; font-size: 20px; letter-spacing: -0.02em; }}
    .sub {{ color: var(--muted); font-size: 13px; margin-bottom: 20px; }}
    label {{ display: block; font-size: 12.5px; font-weight: 600; color: var(--muted); margin-bottom: 6px; }}
    input {{
      width: 100%; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--bg); color: var(--fg); font-size: 14px; margin-bottom: 14px;
    }}
    input:focus {{ outline: 2px solid var(--primary); border-color: transparent; }}
    button {{
      width: 100%; padding: 11px 14px; border-radius: 8px; border: none;
      background: var(--primary); color: var(--primary-fg); font-weight: 700; font-size: 14px; cursor: pointer;
    }}
    button:hover {{ opacity: 0.94; }}
    .err-box {{
      background: rgba(185, 28, 28, 0.12); color: var(--error); border: 1px solid var(--error);
      border-radius: 8px; padding: 10px 12px; font-size: 13px; margin-bottom: 14px;
    }}
    .foot {{ margin-top: 14px; text-align: center; font-size: 12px; color: var(--muted); }}
  </style>
</head>
<body>
  <div class="box">
    <h1>Radar Cuaca 24-Jam</h1>
    <div class="sub">Akses privat Polymarket Weather &amp; Gemini 4 Carbon. Masuk untuk membuka dashboard.</div>
    {err_html}
    <form method="POST" action="/login" autocomplete="on">
      <label for="username">Username</label>
      <input id="username" name="username" type="text" required autofocus autocomplete="username" />
      <label for="password">Password</label>
      <input id="password" name="password" type="password" required autocomplete="current-password" />
      <button type="submit">Masuk ke Dashboard</button>
    </form>
    <div class="foot">Sesi aman (HttpOnly Cookie &middot; 7 hari)</div>
  </div>
</body>
</html>"""
    return html.encode("utf-8")


def get_latest_cached_analysis() -> Optional[Dict[str, Any]]:
    """Ambil hasil scan terakhir dari cache/daemon TANPA pernah memicu scan baru."""
    now = time.time()
    with CACHE_LOCK:
        if CACHE["data"] is not None:
            cached = dict(CACHE["data"])
            cached["from_cache"] = True
            cached["cache_age_sec"] = round(max(0.0, now - CACHE["updated_at"]), 1)
            return cached
    if TRADER.last_dataset_result is not None:
        cached = dict(TRADER.last_dataset_result)
        cached["from_cache"] = True
        return cached
    return None


def run_live_analysis(
    capital: float,
    max_events: int,
    model: str,
    force: bool = False,
    risk_profile: Optional[str] = None,
    max_position_pct: Optional[float] = None,
) -> Dict[str, Any]:
    rp = str(risk_profile or TRADER.config.get("risk_profile") or "strict").strip().lower()
    if rp not in pat.VALID_RISK_PROFILES:
        rp = "strict"
    pos_cap_pct = wb.clamp_max_position_pct(
        max_position_pct if max_position_pct is not None else TRADER.config.get("max_position_pct", 10.0)
    )
    cache_key = (round(capital, 2), max_events, model, rp, pos_cap_pct)
    if not force:
        latest = get_latest_cached_analysis()
        if latest is not None:
            return latest

    # Single-flight lock: cegah 2 klik bersamaan menembak Gemini API bersamaan
    with SCAN_LOCK:
        if not force:
            latest = get_latest_cached_analysis()
            if latest is not None:
                return latest

        t0 = time.time()
        dataset = wb.collect_weather_intelligence(
            max_events=max_events,
            budget_usd=capital,
            risk_profile=rp,
            max_position_pct=pos_cap_pct,
        )
        portfolio_ctx = TRADER.build_portfolio_context_for_gemini(dataset, force_audit=True)
        gemini_enabled = bool(os.environ.get("GEMINI_API_KEY", "").strip())
        gemini_res = (
            wb.call_gemini_analyzer(
                dataset,
                model=model,
                portfolio_context=portfolio_ctx,
                risk_profile=rp,
                max_position_pct=pos_cap_pct,
            )
            if gemini_enabled else None
        )

        result = {
            **dataset,
            "events": [wb._strip_internal_event_fields(e) for e in dataset.get("events", [])],
            "gemini_enabled": gemini_enabled,
            "gemini_model": model,
            "risk_profile": rp,
            "max_position_pct": pos_cap_pct,
            "gemini_analysis": gemini_res,
            "total_seconds": round(time.time() - t0, 2),
            "from_cache": False,
            "cache_age_sec": 0.0,
            "trigger": "manual_scan_btn",
        }

        with CACHE_LOCK:
            CACHE["key"] = cache_key
            CACHE["updated_at"] = time.time()
            CACHE["data"] = result

        # Catat scan manual juga ke Structured Audit Log agar bisa dianalisis
        try:
            top_n = len((gemini_res or {}).get("top_picks") or [])
            rej_list = (gemini_res or {}).get("rejected_picks") or []
            if gemini_res and gemini_res.get("error"):
                TRADER._log(
                    "ERROR",
                    f"[Scan Manual] Gemini API error: {gemini_res.get('error')}",
                    category="GEMINI",
                    detail={"model": model, "risk_profile": rp, "error": gemini_res.get("error")},
                )
            elif rej_list:
                TRADER._log(
                    "FIREWALL",
                    f"[Scan Manual · {rp.upper()}] 8-Gate Firewall memblokir {len(rej_list)} kandidat.",
                    category="FIREWALL",
                    detail={"rejected_picks": rej_list, "risk_profile": rp},
                )
            TRADER._log(
                "INFO",
                f"[Scan Manual · {rp.upper()}] {dataset.get('events_analyzed', 0)} kota dipindai (matang: {dataset.get('mature_events_count', 0)}), "
                f"lolos 8-Gate: {top_n} ({result['total_seconds']}s).",
                category="SCAN",
                detail={
                    "trigger": "manual_scan_btn",
                    "risk_profile": rp,
                    "max_events": max_events,
                    "events_analyzed": dataset.get("events_analyzed", 0),
                    "mature_events_count": dataset.get("mature_events_count", 0),
                    "top_picks_count": top_n,
                    "rejected_count": len(rej_list),
                    "model": model,
                },
            )
        except Exception:
            pass

        return result


class WeatherWebHandler(http.server.BaseHTTPRequestHandler):
    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "unknown"

    def _is_https(self) -> bool:
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _is_authenticated(self) -> bool:
        if not AUTH_ENABLED:
            return True
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return False
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return False
        morsel = jar.get(SESSION_COOKIE_NAME)
        if not morsel:
            return False
        return _verify_session_token(morsel.value) is not None

    def _send_json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, code: int, html_bytes: bytes, extra_headers: Optional[List[Tuple[str, str]]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        for hk, hv in (extra_headers or []):
            self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(html_bytes)

    def _redirect(self, location: str, code: int = 302, extra_headers: Optional[List[Tuple[str, str]]] = None) -> None:
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        for hk, hv in (extra_headers or []):
            self.send_header(hk, hv)
        self.end_headers()

    def _cookie_header(self, value: str, max_age: int) -> str:
        attrs = [
            f"{SESSION_COOKIE_NAME}={value}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={max_age}",
        ]
        if self._is_https():
            attrs.append("Secure")
        return "; ".join(attrs)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if parsed.path == "/healthz":
            st = TRADER.get_status()
            wd = st.get("watchdog") or {}
            self._send_json(200, {
                "status": "ok",
                "gemini_key_configured": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
                "auth_enabled": AUTH_ENABLED,
                "daemon_alive": st["daemon_alive"],
                "watchdog_alive": bool(wd.get("alive")),
                "watchdog_active": bool(wd.get("active")),
                "bot_mode": st["config"]["mode"],
                "wallet_connected": st["wallet"]["connected"],
            })
            return

        if parsed.path == "/login":
            if self._is_authenticated():
                self._redirect("/")
                return
            self._send_html(200, _render_login_html())
            return

        if parsed.path == "/logout":
            self._redirect("/login", code=303, extra_headers=[("Set-Cookie", self._cookie_header("", 0))])
            return

        if parsed.path == "/api/latest":
            if not self._is_authenticated():
                self._send_json(401, {"error": "Unauthorized. Silakan login terlebih dahulu."})
                return
            latest = get_latest_cached_analysis()
            st = TRADER.get_status()
            self._send_json(200, {
                "ready": latest is not None,
                "data": latest,
                "is_ticking": st["is_ticking"],
                "next_tick_in_sec": st["next_tick_in_sec"],
                "scan_interval_sec": st["config"].get("scan_interval_sec", 300),
            })
            return

        if parsed.path == "/api/bot/status":
            if not self._is_authenticated():
                self._send_json(401, {"error": "Unauthorized. Silakan login terlebih dahulu."})
                return
            self._send_json(200, TRADER.get_status())
            return

        if parsed.path == "/api/bot/portfolio":
            if not self._is_authenticated():
                self._send_json(401, {"error": "Unauthorized. Silakan login terlebih dahulu."})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            force = qs.get("force", ["0"])[0] == "1"
            try:
                self._send_json(200, TRADER.get_portfolio(force=force))
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if parsed.path == "/api/bot/logs":
            if not self._is_authenticated():
                self._send_json(401, {"error": "Unauthorized. Silakan login terlebih dahulu."})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            level = (qs.get("level") or [""])[0]
            category = (qs.get("category") or [""])[0]
            q = (qs.get("q") or [""])[0]
            try:
                limit = int((qs.get("limit") or ["200"])[0])
            except ValueError:
                limit = 200
            rows = TRADER.get_logs(level=level, category=category, q=q, limit=limit)
            self._send_json(200, {"count": len(rows), "total_buffered": len(TRADER.logs), "logs": rows})
            return

        if parsed.path == "/api/bot/logs/download":
            if not self._is_authenticated():
                self._send_json(401, {"error": "Unauthorized. Silakan login terlebih dahulu."})
                return
            rows = TRADER.get_logs(limit=500)
            payload = json.dumps(
                {
                    "exported_at_wib": pat._wib_now_str(),
                    "config": TRADER.config,
                    "tick_count": TRADER.tick_count,
                    "total_logs": len(rows),
                    "logs": rows,
                },
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="polymarket-weather-audit-logs.json"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path == "/api/analyze":
            if not self._is_authenticated():
                self._send_json(401, {"error": "Unauthorized. Silakan login terlebih dahulu."})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                use_auto_comp = qs.get("auto_compound", ["1" if TRADER.config.get("auto_compounding", True) else "0"])[0] == "1"
                if use_auto_comp and TRADER.config.get("auto_compounding", True):
                    capital = TRADER._effective_bankroll(refresh_live=True)
                else:
                    capital = max(10.0, min(10000.0, float(qs.get("capital", ["100"])[0])))
                raw_me = int(qs.get("max_events", ["0"])[0])
                max_events = 0 if raw_me <= 0 else max(10, min(500, raw_me))
                model = qs.get("model", [os.environ.get("GEMINI_MODEL", "gemini-4-carbon")])[0]
                if model not in ALLOWED_MODELS:
                    model = "gemini-4-carbon"
                risk_profile = qs.get("risk_profile", [str(TRADER.config.get("risk_profile") or "strict")])[0]
                raw_pos_pct = qs.get("max_position_pct", [str(TRADER.config.get("max_position_pct") or 10.0)])[0]
                max_pos_pct = wb.clamp_max_position_pct(raw_pos_pct)
                force = qs.get("force", ["0"])[0] == "1"
                data = run_live_analysis(
                    capital=capital,
                    max_events=max_events,
                    model=model,
                    force=force,
                    risk_profile=risk_profile,
                    max_position_pct=max_pos_pct,
                )
                self._send_json(200, data)
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if parsed.path in ("/", "/index.html"):
            if not self._is_authenticated():
                self._redirect("/login")
                return
            try:
                with open(UI_PATH, "rb") as f:
                    html = f.read()
                self._send_html(200, html)
            except FileNotFoundError:
                self._send_json(500, {"error": "webapp_ui.html tidak ditemukan"})
            return

        self._send_json(404, {"error": "Not found"})

    def _read_json_body(self, max_bytes: int = 32768) -> Dict[str, Any]:
        try:
            length = min(max_bytes, int(self.headers.get("Content-Length", "0")))
        except ValueError:
            length = 0
        raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length > 0 else ""
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/logout":
            self._redirect("/login", code=303, extra_headers=[("Set-Cookie", self._cookie_header("", 0))])
            return

        # Endpoint kontrol Auto-Trader 24/7 (SEMUA WAJIB LOGIN!)
        if parsed.path.startswith("/api/bot/"):
            if not self._is_authenticated():
                self._send_json(401, {"error": "Unauthorized. Silakan login terlebih dahulu."})
                return
            body = self._read_json_body()
            try:
                if parsed.path == "/api/bot/config":
                    ok, msg = TRADER.update_config(body)
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "status": TRADER.get_status()})
                    return
                if parsed.path == "/api/bot/tick":
                    res = TRADER.trigger_tick_now()
                    self._send_json(200, {
                        "ok": bool(res.get("ok")),
                        "skipped": bool(res.get("skipped")),
                        "reason": res.get("reason", ""),
                        "summary": res.get("summary") or {},
                        "status": TRADER.get_status(),
                        "analysis": res.get("result"),
                    })
                    return
                if parsed.path == "/api/bot/manual-buy":
                    pick = body.get("pick") if isinstance(body.get("pick"), dict) else body
                    ok, msg, rec = TRADER.execute_pick(pick, source="manual")
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "order": rec, "status": TRADER.get_status()})
                    return
                if parsed.path == "/api/bot/execute-position-action":
                    act_obj = body.get("action_obj") if isinstance(body.get("action_obj"), dict) else body
                    ok, msg, rec = TRADER.execute_position_action(act_obj, source="manual")
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "order": rec, "status": TRADER.get_status()})
                    return
                if parsed.path == "/api/bot/cancel-order":
                    oid = str(body.get("order_id") or "").strip()
                    if not oid:
                        self._send_json(400, {"ok": False, "message": "order_id wajib diisi."})
                        return
                    ok, msg = TRADER.cancel_single_order(oid)
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "status": TRADER.get_status()})
                    return
                if parsed.path == "/api/bot/cancel-all":
                    ok, msg = TRADER.cancel_all_orders(reason="Manual Cancel All")
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "status": TRADER.get_status()})
                    return
                if parsed.path == "/api/bot/kill-switch":
                    ok, msg = TRADER.activate_kill_switch()
                    self._send_json(200, {"ok": ok, "message": msg, "status": TRADER.get_status()})
                    return
                if parsed.path == "/api/bot/sync-wallet":
                    ok, msg = TRADER.sync_wallet_now()
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "status": TRADER.get_status()})
                    return
                if parsed.path == "/api/bot/reset-paper":
                    ok, msg = TRADER.reset_paper_account()
                    self._send_json(200, {"ok": ok, "message": msg, "status": TRADER.get_status()})
                    return
                self._send_json(404, {"error": "Endpoint bot tidak ditemukan."})
                return
            except Exception as exc:
                self._send_json(500, {"ok": False, "message": str(exc), "status": TRADER.get_status()})
                return

        if parsed.path != "/login":
            self._send_json(404, {"error": "Not found"})
            return

        if not AUTH_ENABLED:
            self._redirect("/", code=303)
            return

        # Cek rate-limit brute-force per IP (sekalian pangkas entri kadaluarsa agar RAM 24/7 stabil)
        ip = self._client_ip()
        now = time.time()
        with LOGIN_LOCK:
            if len(LOGIN_FAILS) > 200:
                stale_ips = [
                    k for k, ts_list in LOGIN_FAILS.items()
                    if not any((now - t) < LOGIN_WINDOW_SEC for t in ts_list)
                ]
                for k in stale_ips:
                    LOGIN_FAILS.pop(k, None)
            recent_fails = [t for t in LOGIN_FAILS.get(ip, []) if (now - t) < LOGIN_WINDOW_SEC]
            if recent_fails:
                LOGIN_FAILS[ip] = recent_fails
            else:
                LOGIN_FAILS.pop(ip, None)
            if len(recent_fails) >= MAX_LOGIN_FAILS:
                self._send_html(429, _render_login_html("Terlalu banyak percobaan gagal. Coba lagi dalam 5 menit."))
                return

        try:
            length = min(4096, int(self.headers.get("Content-Length", "0")))
        except ValueError:
            length = 0
        raw_body = self.rfile.read(length).decode("utf-8", errors="ignore")
        ctype = (self.headers.get("Content-Type") or "").lower()

        username = ""
        password = ""
        if "application/json" in ctype:
            try:
                obj = json.loads(raw_body)
                username = str(obj.get("username") or "").strip()
                password = str(obj.get("password") or "")
            except Exception:
                pass
        else:
            form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
            username = (form.get("username") or [""])[0].strip()
            password = (form.get("password") or [""])[0]

        ok_user = hmac.compare_digest(username, AUTH_USER)
        ok_pass = hmac.compare_digest(password, AUTH_PASS)
        if ok_user and ok_pass:
            with LOGIN_LOCK:
                LOGIN_FAILS.pop(ip, None)
            exp_ts = int(time.time()) + SESSION_TTL_SEC
            token = _sign_session(AUTH_USER, exp_ts)
            cookie_val = self._cookie_header(token, SESSION_TTL_SEC)
            if "application/json" in ctype:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", cookie_val)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
            else:
                self._redirect("/", code=303, extra_headers=[("Set-Cookie", cookie_val)])
            return

        with LOGIN_LOCK:
            LOGIN_FAILS.setdefault(ip, []).append(now)

        if "application/json" in ctype:
            self._send_json(401, {"error": "Username atau password salah."})
        else:
            self._send_html(401, _render_login_html("Username atau password salah."))

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[http] {self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    if os.environ.get("BOT_DISABLE_DAEMON", "0") != "1":
        TRADER.start_daemon()
    port = int(os.environ.get("PORT", "8080"))
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), WeatherWebHandler)
    server.daemon_threads = True

    _shutdown_called = threading.Event()

    def _graceful_shutdown(signum: int, _frame: Any) -> None:
        if _shutdown_called.is_set():
            return
        _shutdown_called.set()
        print(f"[shutdown] Menerima sinyal {signum}, menghentikan daemon & menyinkronkan state ke GCS...", flush=True)
        try:
            TRADER.stop_daemon()
            TRADER.flush_state_sync()
        except Exception as exc:
            print(f"[shutdown] Gagal flush state: {exc}", flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _graceful_shutdown)
        signal.signal(signal.SIGINT, _graceful_shutdown)
    except Exception:
        pass

    has_key = "AKTIF" if os.environ.get("GEMINI_API_KEY", "").strip() else "BELUM DISET"
    auth_state = "AKTIF (Private Login)" if AUTH_ENABLED else "NONAKTIF (Dev Lokal)"
    w_state = "TERHUBUNG" if TRADER.live_client.connected else "PAPER ONLY"
    rp_state = str(TRADER.config.get("risk_profile") or "strict").upper()
    cap_pos_state = wb.clamp_max_position_pct(TRADER.config.get("max_position_pct", 10.0))
    print(
        f"Polymarket Weather 24/7 Auto-Trader + WebApp aktif di http://0.0.0.0:{port} | "
        f"GEMINI_API_KEY: {has_key} | AUTH: {auth_state} | WALLET: {w_state} | RISK: {rp_state} | CAP_POS: {cap_pos_state:.0f}%",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        if not _shutdown_called.is_set():
            try:
                TRADER.stop_daemon()
                TRADER.flush_state_sync()
            except Exception:
                pass
        server.server_close()


if __name__ == "__main__":
    main()
