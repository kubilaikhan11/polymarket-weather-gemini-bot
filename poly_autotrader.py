#!/usr/bin/env python3
"""
Polymarket 24/7 Autonomous Weather Trader + Manual Control Engine
=================================================================
Berjalan di background 24/7 di dalam Cloud Run (--min-instances=1 --max-instances=1 --no-cpu-throttling)
dan dikendalikan/dipantau lewat dashboard web privat (weather_webapp.py).

Fitur Pengaman Anti-Rugi:
  1. Default selalu ke mode `paper` (simulasi saldo virtual $100) sampai pengguna
     mengaktifkan `live` secara eksplisit dengan konfirmasi ganda.
  2. Mendukung akun Email/Google Polymarket (Magic Proxy, signature_type=1),
     Browser Wallet Proxy (signature_type=2), maupun EOA (signature_type=0).
  3. Hanya mengeksekusi rekomendasi yang LOLOS 8-Gate Firewall (>= 98.5%,
     sizing 15%/25%/40% total modal, spread <= $0.08, bid depth 5¢ >= $10, +EV).
  4. Anti-Double-Buy: 1 event/token hanya boleh dibeli 1x per hari; di mode LIVE
     disinkronkan langsung dengan Polymarket CLOB (get_orders + get_trades) agar
     tahan terhadap restart container.
  5. Global Exposure Cap (default 80% saldo), Max Daily Trades (default 6/hari),
     Order TTL Auto-Cancel (15 menit), Geo-block Check, dan Kill Switch darurat.
  6. Dua gaya eksekusi order yang dapat diganti langsung dari dashboard web:
       - `limit_instant`   (default): Limit GTC <= max_limit_price (langsung eksekusi di ask aman)
       - `maker_post_only`          : Limit GTC post_only=True di best_ask - 1 tick (0% Maker Fee)
"""

import datetime as dt
import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import weather_gemini_bot as wb

CLOB_HOST = "https://clob.polymarket.com"
CHAIN_ID = 137  # Polygon Mainnet
STATE_FILE = os.environ.get("BOT_STATE_FILE", "/tmp/poly_weather_autotrader_state.json")

VALID_MODES = ("paper", "live")
VALID_ORDER_STYLES = ("limit_instant", "maker_post_only")
VALID_RISK_PROFILES = wb.VALID_RISK_PROFILES


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _wib_now_str() -> str:
    wib = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=7)
    return wib.strftime("%Y-%m-%d %H:%M:%S WIB")


def _today_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def _mask_addr(addr: str) -> str:
    s = (addr or "").strip()
    if len(s) < 12:
        return s or "-"
    return f"{s[:6]}...{s[-4:]}"


def round_to_tick(price: float, tick: float = 0.01) -> float:
    if tick <= 0:
        tick = 0.01
    decimals = max(0, int(round(-math.log10(tick))))
    val = round(math.floor((price / tick) + 1e-9) * tick, decimals)
    max_px = round(1.0 - tick, decimals)
    return max(tick, min(max_px, val))


def _parse_usdc_amount(raw: Any) -> float:
    """
    Polymarket CLOB mengembalikan balance/allowance USDC.e dalam 6 desimal (micro-USDC),
    mis. "100000000" = $100.00. Fungsi ini aman menangani format micro-USDC maupun float.
    """
    if raw is None or raw == "":
        return 0.0
    try:
        s = str(raw).strip()
        val = float(s)
        if "." not in s and val >= 1000.0:
            return round(val / 1e6, 4)
        if val > 100000.0:
            return round(val / 1e6, 4)
        return round(val, 4)
    except (ValueError, TypeError):
        return 0.0


def check_polymarket_geoblock(timeout: int = 6) -> Dict[str, Any]:
    """Cek apakah IP server saat ini diizinkan trading oleh Polymarket CLOB (dengan retry 2x)."""
    last_exc: Optional[Exception] = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                "https://polymarket.com/api/geoblock",
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return {
                "checked": True,
                "blocked": bool(data.get("blocked")),
                "country": data.get("country") or "UNKNOWN",
                "region": data.get("region") or "",
                "ip_ok": not bool(data.get("blocked")),
            }
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(1.0)
    return {
        "checked": False,
        "blocked": False,
        "country": "UNKNOWN",
        "region": "",
        "ip_ok": True,
        "error": str(last_exc)[:120] if last_exc else "timeout",
    }


def load_wallet_credentials() -> Dict[str, Any]:
    """
    Baca kredensial Polymarket secara aman dari Secret Manager / environment.
    TIDAK PERNAH me-return atau mencetak private_key ke publik.
    Format didukung:
      1. `POLY_WALLET_SECRET_JSON`: {"private_key": "0x...", "funder_address": "0x...", "signature_type": 1}
      2. Env terpisah: `POLY_PRIVATE_KEY`, `POLY_FUNDER_ADDRESS`, `POLY_SIGNATURE_TYPE` (default 1 = Magic Proxy)
    """
    private_key = ""
    funder_address = ""
    signature_type = 1  # Default Magic Proxy (Akun Email / Google Polymarket)

    raw_json = os.environ.get("POLY_WALLET_SECRET_JSON", "").strip()
    if raw_json:
        try:
            obj = json.loads(raw_json)
            private_key = str(obj.get("private_key") or "").strip()
            funder_address = str(obj.get("funder_address") or "").strip()
            if obj.get("signature_type") is not None:
                signature_type = int(obj.get("signature_type"))
        except Exception:
            pass

    if not private_key:
        private_key = os.environ.get("POLY_PRIVATE_KEY", "").strip()
    if not funder_address:
        funder_address = os.environ.get("POLY_FUNDER_ADDRESS", "").strip()
    if os.environ.get("POLY_SIGNATURE_TYPE", "").strip():
        try:
            signature_type = int(os.environ.get("POLY_SIGNATURE_TYPE", "1").strip())
        except ValueError:
            signature_type = 1

    if private_key and not private_key.startswith("0x") and len(private_key) == 64:
        private_key = "0x" + private_key

    return {
        "private_key": private_key,
        "funder_address": funder_address,
        "signature_type": signature_type,
        "configured": bool(private_key and (signature_type == 0 or funder_address)),
        "missing_funder": bool(private_key and signature_type in (1, 2) and not funder_address),
    }


class LivePolymarketClient:
    """
    Wrapper aman untuk SDK resmi Polymarket 2026 (`polymarket-client` / `polymarket.SecureClient`).
    Mendukung otomatis collateral pUSD, CLOB V2, Protocol V2 (ExchangeV3), Magic Proxy, Safe, dan EOA.
    """

    def __init__(self) -> None:
        self.client: Any = None
        self.connected: bool = False
        self.last_error: str = ""
        self.signature_type: int = 1
        self._funder_address: str = ""
        self.funder_masked: str = "-"
        self.signer_masked: str = "-"
        self.usdc_balance: Optional[float] = None
        self.portfolio_value: Optional[float] = None
        self.usdc_allowance: Optional[float] = None
        self.last_balance_sync_utc: Optional[str] = None
        self._consecutive_errors: int = 0
        self._last_reconnect_ts: float = 0.0
        self._lock = threading.RLock()

    def _maybe_auto_reconnect_unlocked(self) -> None:
        self._consecutive_errors += 1
        now = time.time()
        if self._consecutive_errors >= 3 and (now - self._last_reconnect_ts) >= 60.0:
            self._last_reconnect_ts = now
            self._consecutive_errors = 0
            try:
                self.connect()
            except Exception:
                pass

    def connect(self) -> Tuple[bool, str]:
        with self._lock:
            creds_cfg = load_wallet_credentials()
            self.signature_type = creds_cfg["signature_type"]
            self._funder_address = creds_cfg["funder_address"]
            self.funder_masked = _mask_addr(creds_cfg["funder_address"])

            if not creds_cfg["private_key"]:
                self.connected = False
                self.last_error = "Kredensial wallet belum dipasang di Secret Manager (POLY_WALLET_SECRET_JSON / POLY_PRIVATE_KEY)."
                return False, self.last_error
            if creds_cfg["missing_funder"]:
                self.connected = False
                self.last_error = "POLY_FUNDER_ADDRESS (alamat deposit proxy Polymarket) wajib diisi untuk akun Magic/Safe Proxy."
                return False, self.last_error

            try:
                from eth_account import Account
                from polymarket import SecureClient
            except ImportError as exc:
                self.connected = False
                self.last_error = f"SDK resmi polymarket-client belum terpasang: {exc}"
                return False, self.last_error

            try:
                if self.client is not None:
                    try:
                        self.client.close()
                    except Exception:
                        pass
                    self.client = None

                funder = creds_cfg["funder_address"] or None
                signer_addr = Account.from_key(creds_cfg["private_key"]).address
                self.signer_masked = _mask_addr(signer_addr)

                client = SecureClient.create(
                    private_key=creds_cfg["private_key"],
                    wallet=funder,
                )
                self.client = client
                self.connected = True
                self.last_error = ""
                self._consecutive_errors = 0
                bal, _ = self._refresh_balance_unlocked()
                bal_txt = f"${bal:.2f} pUSD" if bal is not None else "-"
                return True, f"Terhubung ke Polymarket V2 (Funder {self.funder_masked}, Saldo {bal_txt})"
            except Exception as exc:
                self.connected = False
                self.client = None
                self.last_error = f"Gagal koneksi Polymarket V2: {str(exc)[:180]}"
                return False, self.last_error

    def _refresh_balance_unlocked(self) -> Tuple[Optional[float], Optional[float]]:
        if not self.connected or self.client is None:
            return None, None
        try:
            ba = self.client.get_balance_allowance(asset_type="COLLATERAL")
            bal = round(float(ba.balance) / 1e6, 4) if getattr(ba, "balance", None) is not None else 0.0
            allowances = getattr(ba, "allowances", None) or {}
            if isinstance(allowances, dict) and allowances:
                allow = max(round(float(v) / 1e6, 2) for v in allowances.values())
            else:
                allow = 0.0
            self.usdc_balance = bal
            self.usdc_allowance = allow
            try:
                pv = self.client.get_portfolio_value()
                self.portfolio_value = round(float(pv.value), 4) if getattr(pv, "value", None) is not None else 0.0
            except Exception:
                pass
            self.last_balance_sync_utc = _utc_now_iso()
            self._consecutive_errors = 0
            return bal, allow
        except Exception as exc:
            self.last_error = f"Gagal baca saldo pUSD: {str(exc)[:150]}"
            self._maybe_auto_reconnect_unlocked()
        return self.usdc_balance, self.usdc_allowance

    def refresh_balance(self) -> Tuple[Optional[float], Optional[float]]:
        with self._lock:
            return self._refresh_balance_unlocked()

    def get_open_orders(self) -> List[Dict[str, Any]]:
        with self._lock:
            if not self.connected or self.client is None:
                return []
            try:
                out: List[Dict[str, Any]] = []
                for page in self.client.list_open_orders():
                    for o in (getattr(page, "items", None) or ()):
                        ct = getattr(o, "created_at", None)
                        ct_wib = (
                            (ct.astimezone(dt.timezone.utc) + dt.timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S WIB")
                            if hasattr(ct, "astimezone") else "-"
                        )
                        orig_sz = float(getattr(o, "original_size", 0))
                        matched_sz = float(getattr(o, "size_matched", 0))
                        px = float(getattr(o, "price", 0))
                        out.append({
                            "id": str(getattr(o, "id", "")),
                            "order_id": str(getattr(o, "id", "")),
                            "asset_id": str(getattr(o, "asset_id", "")),
                            "status": str(getattr(o, "status", "LIVE")).upper(),
                            "side": str(getattr(o, "side", "")),
                            "outcome": str(getattr(o, "outcome", "")),
                            "order_type": str(getattr(o, "order_type", "GTC")),
                            "price": round(px, 4),
                            "original_size": round(orig_sz, 4),
                            "size_matched": round(matched_sz, 4),
                            "remaining_usd": round(max(0.0, orig_sz - matched_sz) * px, 2),
                            "created_ts": ct.timestamp() if hasattr(ct, "timestamp") else 0.0,
                            "created_at_wib": ct_wib,
                            "source": "CLOB_LIVE",
                        })
                    if len(out) >= 100:
                        break
                return out
            except Exception as exc:
                self.last_error = f"Gagal tarik open orders: {str(exc)[:150]}"
                return []

    def get_recent_trades(self) -> List[Dict[str, Any]]:
        with self._lock:
            if not self.connected or self.client is None:
                return []
            try:
                out: List[Dict[str, Any]] = []
                for page in self.client.list_account_trades():
                    for t in (getattr(page, "items", None) or ()):
                        mt = getattr(t, "matched_at", None)
                        ts_val = mt.timestamp() if hasattr(mt, "timestamp") else None
                        out.append({
                            "id": str(getattr(t, "id", "")),
                            "asset_id": str(getattr(t, "asset_id", "")),
                            "side": str(getattr(t, "side", "")).upper(),
                            "timestamp": ts_val,
                            "price": float(getattr(t, "price", 0)),
                            "size": float(getattr(t, "size", 0)),
                            "status": str(getattr(t, "status", "")),
                        })
                    if len(out) >= 50:
                        break
                return out
            except Exception as exc:
                self.last_error = f"Gagal tarik trades: {str(exc)[:150]}"
                return []

    def get_portfolio_snapshot(self) -> Dict[str, Any]:
        """
        Tarik seluruh posisi aktif (dengan PnL sementara), posisi tertutup (PnL terealisasi),
        open orders CLOB, dan riwayat aktivitas akun langsung dari Polymarket Data API v2.
        """
        with self._lock:
            if not self.connected or self.client is None:
                return {
                    "connected": False,
                    "active_positions": [],
                    "closed_positions": [],
                    "clob_open_orders": [],
                    "activities": [],
                    "pnl_summary": {
                        "unrealized_pnl_usd": 0.0,
                        "unrealized_pnl_pct": 0.0,
                        "realized_pnl_usd": 0.0,
                        "cumulative_pnl_usd": 0.0,
                        "cumulative_pnl_pct": 0.0,
                        "active_cost_usd": 0.0,
                        "active_value_usd": 0.0,
                        "total_cost_all_usd": 0.0,
                        "cash_balance_usd": 0.0,
                        "total_equity_usd": 0.0,
                        "active_count": 0,
                        "closed_count": 0,
                        "redeemable_count": 0,
                    },
                    "updated_at_wib": _wib_now_str(),
                }

            self._refresh_balance_unlocked()
            user_addr = self._funder_address or None

            active_positions: List[Dict[str, Any]] = []
            closed_positions: List[Dict[str, Any]] = []
            try:
                for page in self.client.list_positions(user=user_addr, full_history=True, page_size=100):
                    for p in (getattr(page, "items", None) or ()):
                        st_raw = getattr(p, "status", "OPEN")
                        st_str = str(getattr(st_raw, "value", st_raw)).upper()
                        cur_sz = float(getattr(p, "current_size", 0) or 0)
                        tot_sz = float(getattr(p, "total_size", 0) or 0)
                        avg_px = float(getattr(p, "avg_price", 0) or 0)
                        cur_px = float(getattr(p, "current_price", 0) or 0)
                        cost_u = float(getattr(p, "total_cost_usdc", 0) or getattr(p, "entry_cost_usdc", 0) or 0)
                        cur_val = float(getattr(p, "current_value", 0) or 0)
                        unr = float(getattr(p, "unrealized_pnl", 0) or 0)
                        real = float(getattr(p, "realized_pnl", 0) or 0)
                        tot_pnl = float(getattr(p, "total_pnl", 0) or (unr + real))
                        pct_pnl = float(getattr(p, "percent_pnl", 0) or 0)
                        ev_slug = str(getattr(p, "event_slug", "") or getattr(p, "slug", "") or "")
                        fe = getattr(p, "first_entry_at", None)
                        fe_wib = (
                            (fe.astimezone(dt.timezone.utc) + dt.timedelta(hours=7)).strftime("%Y-%m-%d %H:%M WIB")
                            if hasattr(fe, "astimezone") else "-"
                        )
                        row = {
                            "title": str(getattr(p, "title", "") or "Unknown Market"),
                            "outcome": str(getattr(p, "outcome", "") or "-"),
                            "status": st_str,
                            "redeemable": bool(getattr(p, "redeemable", False)),
                            "url": f"https://polymarket.com/event/{ev_slug}" if ev_slug else "https://polymarket.com",
                            "asset_id": str(getattr(p, "asset_id", "") or ""),
                            "current_size": round(cur_sz, 4),
                            "total_size": round(tot_sz, 4),
                            "avg_price": round(avg_px, 4),
                            "current_price": round(cur_px, 4),
                            "cost_usd": round(cost_u, 4),
                            "current_value_usd": round(cur_val, 4),
                            "unrealized_pnl_usd": round(unr, 4),
                            "realized_pnl_usd": round(real, 4),
                            "total_pnl_usd": round(tot_pnl, 4),
                            "percent_pnl": round(pct_pnl, 2),
                            "end_date": str(getattr(p, "end_date", "") or ""),
                            "entry_at_wib": fe_wib,
                        }
                        if st_str in ("OPEN", "REDEEMABLE", "MERGEABLE") and cur_sz > 0.0001:
                            active_positions.append(row)
                        else:
                            closed_positions.append(row)
                    if len(active_positions) + len(closed_positions) >= 200:
                        break
            except Exception as exc:
                self.last_error = f"Gagal tarik posisi: {str(exc)[:140]}"

            activities: List[Dict[str, Any]] = []
            try:
                for page in self.client.list_activity(user=user_addr, page_size=100):
                    for a in (getattr(page, "items", None) or ()):
                        tp_raw = getattr(a, "type", "ACTIVITY")
                        tp_str = str(getattr(tp_raw, "value", tp_raw)).upper()
                        ts_obj = getattr(a, "timestamp", None)
                        ts_utc = (
                            ts_obj.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                            if hasattr(ts_obj, "astimezone") else ""
                        )
                        ts_wib = (
                            (ts_obj.astimezone(dt.timezone.utc) + dt.timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S WIB")
                            if hasattr(ts_obj, "astimezone") else "-"
                        )
                        ev_slug = str(getattr(a, "event_slug", "") or getattr(a, "slug", "") or "")
                        txh = str(getattr(a, "transaction_hash", "") or "")
                        activities.append({
                            "type": tp_str,
                            "side": str(getattr(a, "side", "") or "-"),
                            "title": str(getattr(a, "title", "") or tp_str),
                            "outcome": str(getattr(a, "outcome", "") or "-"),
                            "shares": round(float(getattr(a, "shares", 0) or 0), 4),
                            "price": round(float(getattr(a, "price", 0) or 0), 4),
                            "amount_usd": round(float(getattr(a, "amount", 0) or 0), 4),
                            "ts_utc": ts_utc,
                            "ts_wib": ts_wib,
                            "url": f"https://polymarket.com/event/{ev_slug}" if ev_slug else "",
                            "tx_hash": txh,
                            "tx_url": f"https://polygonscan.com/tx/{txh}" if txh else "",
                        })
                    if len(activities) >= 200:
                        break
            except Exception as exc:
                self.last_error = f"Gagal tarik riwayat aktivitas: {str(exc)[:140]}"

            # Tarik seluruh riwayat DEPOSIT & WITHDRAWAL (full_history=True) agar ROI Kumulatif Akun akurat terhadap Setoran Bersih
            total_deposited = 0.0
            total_withdrawn = 0.0
            try:
                dep_pages = 0
                for page in self.client.list_activity(
                    user=user_addr,
                    activity_types=["DEPOSIT", "WITHDRAWAL"],
                    full_history=True,
                    page_size=100,
                ):
                    for a in (getattr(page, "items", None) or ()):
                        tp_raw = getattr(a, "type", "")
                        tp_str = str(getattr(tp_raw, "value", tp_raw)).upper()
                        amt = float(getattr(a, "amount", 0) or 0)
                        if tp_str == "DEPOSIT":
                            total_deposited += amt
                        elif tp_str in ("WITHDRAWAL", "WITHDRAW"):
                            total_withdrawn += amt
                    dep_pages += 1
                    if dep_pages >= 20:
                        break
            except Exception:
                # Fallback: hitung dari daftar activities terbaru jika filter gagal
                for a in activities:
                    tp_str = str(a.get("type") or "").upper()
                    amt = float(a.get("amount_usd") or 0.0)
                    if tp_str == "DEPOSIT":
                        total_deposited += amt
                    elif tp_str in ("WITHDRAWAL", "WITHDRAW"):
                        total_withdrawn += amt

            total_deposited = round(total_deposited, 4)
            total_withdrawn = round(total_withdrawn, 4)
            net_deposit = round(total_deposited - total_withdrawn, 4)

            # Tarik open orders langsung tanpa deadlock (akses self.client langsung di dalam self._lock)
            clob_open: List[Dict[str, Any]] = []
            try:
                for page in self.client.list_open_orders():
                    for o in (getattr(page, "items", None) or ()):
                        ct = getattr(o, "created_at", None)
                        ct_wib = (
                            (ct.astimezone(dt.timezone.utc) + dt.timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S WIB")
                            if hasattr(ct, "astimezone") else "-"
                        )
                        orig_sz = float(getattr(o, "original_size", 0))
                        matched_sz = float(getattr(o, "size_matched", 0))
                        px = float(getattr(o, "price", 0))
                        clob_open.append({
                            "id": str(getattr(o, "id", "")),
                            "order_id": str(getattr(o, "id", "")),
                            "asset_id": str(getattr(o, "asset_id", "")),
                            "status": str(getattr(o, "status", "LIVE")).upper(),
                            "side": str(getattr(o, "side", "")),
                            "outcome": str(getattr(o, "outcome", "")),
                            "order_type": str(getattr(o, "order_type", "GTC")),
                            "price": round(px, 4),
                            "original_size": round(orig_sz, 4),
                            "size_matched": round(matched_sz, 4),
                            "remaining_usd": round(max(0.0, orig_sz - matched_sz) * px, 2),
                            "created_ts": ct.timestamp() if hasattr(ct, "timestamp") else 0.0,
                            "created_at_wib": ct_wib,
                            "source": "CLOB_LIVE",
                        })
                    if len(clob_open) >= 100:
                        break
            except Exception:
                pass

            # Normalisasi closed_positions dari list_positions & rekonstruksi posisi yang sudah TP / SL / Redeem dari activities
            active_keys = {
                (str(x.get("title") or "").strip().lower(), str(x.get("outcome") or "").strip().lower())
                for x in active_positions
            }
            existing_closed_keys: Set[Tuple[str, str]] = set()
            norm_closed: List[Dict[str, Any]] = []
            for c in closed_positions:
                ck = (str(c.get("title") or "").strip().lower(), str(c.get("outcome") or "").strip().lower())
                existing_closed_keys.add(ck)
                cost_u = float(c.get("cost_usd") or 0.0)
                real_u = float(c.get("realized_pnl_usd") or 0.0)
                proc_u = round(max(0.0, cost_u + real_u), 4)
                tot_sz = float(c.get("total_size") or 0.0)
                exit_px = round(proc_u / tot_sz, 4) if tot_sz > 0 else 0.0
                roi_pct = round((real_u / cost_u) * 100.0, 2) if cost_u > 0 else 0.0
                is_win = real_u >= 0.0
                norm_closed.append({
                    **c,
                    "exit_type": "SETTLED_WIN" if is_win else "SETTLED_LOSS",
                    "status": "SELESAI (WIN)" if is_win else "SELESAI (LOSS)",
                    "proceeds_usd": proc_u,
                    "exit_price": exit_px,
                    "roi_pct": roi_pct,
                    "closed_at_wib": c.get("end_date") or c.get("entry_at_wib") or "-",
                    "closed_ts_utc": str(c.get("end_date") or ""),
                    "buy_count": 1,
                    "sell_count": 1,
                    "tx_hash": "",
                    "tx_url": "",
                })

            # Rekonstruksi posisi yang ditutup lewat TP / SL / REDEEM dari riwayat aktivitas Polymarket
            act_groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for a in activities:
                tp = str(a.get("type") or "").upper()
                if tp not in ("TRADE", "REDEEM"):
                    continue
                ttl = str(a.get("title") or "").strip()
                outc = str(a.get("outcome") or "-").strip()
                if not ttl:
                    continue
                gk = (ttl.lower(), outc.lower())
                g = act_groups.setdefault(gk, {
                    "title": ttl,
                    "outcome": outc,
                    "url": a.get("url") or "https://polymarket.com",
                    "buy_shares": 0.0,
                    "buy_cost": 0.0,
                    "buy_count": 0,
                    "sell_shares": 0.0,
                    "sell_proceeds": 0.0,
                    "sell_count": 0,
                    "redeem_usd": 0.0,
                    "first_buy_utc": "",
                    "first_buy_wib": "-",
                    "last_exit_utc": "",
                    "last_exit_wib": "-",
                    "exit_tx_hash": "",
                    "exit_tx_url": "",
                })
                if a.get("url") and (not g["url"] or g["url"] == "https://polymarket.com"):
                    g["url"] = a["url"]
                ts_u = str(a.get("ts_utc") or "")
                ts_w = str(a.get("ts_wib") or "-")
                side = str(a.get("side") or "").upper()
                sh = float(a.get("shares") or 0.0)
                amt = float(a.get("amount_usd") or 0.0)
                if tp == "TRADE" and side == "BUY":
                    g["buy_shares"] += sh
                    g["buy_cost"] += amt
                    g["buy_count"] += 1
                    if not g["first_buy_utc"] or (ts_u and ts_u < g["first_buy_utc"]):
                        g["first_buy_utc"] = ts_u
                        g["first_buy_wib"] = ts_w
                elif tp == "TRADE" and side == "SELL":
                    g["sell_shares"] += sh
                    g["sell_proceeds"] += amt
                    g["sell_count"] += 1
                    if not g["last_exit_utc"] or (ts_u and ts_u > g["last_exit_utc"]):
                        g["last_exit_utc"] = ts_u
                        g["last_exit_wib"] = ts_w
                        g["exit_tx_hash"] = a.get("tx_hash") or ""
                        g["exit_tx_url"] = a.get("tx_url") or ""
                elif tp == "REDEEM":
                    g["redeem_usd"] += amt
                    if not g["last_exit_utc"] or (ts_u and ts_u > g["last_exit_utc"]):
                        g["last_exit_utc"] = ts_u
                        g["last_exit_wib"] = ts_w
                        g["exit_tx_hash"] = a.get("tx_hash") or ""
                        g["exit_tx_url"] = a.get("tx_url") or ""

            for gk, g in act_groups.items():
                if gk in active_keys or gk in existing_closed_keys:
                    continue
                if g["sell_shares"] <= 0.0001 and g["redeem_usd"] <= 0.0001:
                    continue
                buy_sh = round(g["buy_shares"], 4)
                sell_sh = round(g["sell_shares"], 4)
                tot_sh = buy_sh if buy_sh > 0 else sell_sh
                cost_u = round(g["buy_cost"], 4)
                proc_u = round(g["sell_proceeds"] + g["redeem_usd"], 4)
                real_u = round(proc_u - cost_u, 4)
                avg_buy = round(cost_u / buy_sh, 4) if buy_sh > 0 else 0.0
                avg_exit = round(proc_u / (sell_sh if sell_sh > 0 else tot_sh), 4) if tot_sh > 0 else 0.0
                roi_pct = round((real_u / cost_u) * 100.0, 2) if cost_u > 0 else 0.0
                if g["redeem_usd"] > 0.0001:
                    exit_tp = "SETTLED_WIN" if real_u >= 0 else "SETTLED_LOSS"
                    st_lbl = "SELESAI (WIN)" if real_u >= 0 else "SELESAI (LOSS)"
                elif real_u >= 0.0:
                    exit_tp = "TAKE_PROFIT"
                    st_lbl = "TAKE PROFIT"
                else:
                    exit_tp = "STOP_LOSS"
                    st_lbl = "STOP LOSS"

                norm_closed.append({
                    "title": g["title"],
                    "outcome": g["outcome"],
                    "status": st_lbl,
                    "exit_type": exit_tp,
                    "redeemable": False,
                    "url": g["url"],
                    "asset_id": "",
                    "current_size": 0.0,
                    "total_size": tot_sh,
                    "avg_price": avg_buy,
                    "exit_price": avg_exit,
                    "current_price": avg_exit,
                    "cost_usd": cost_u,
                    "proceeds_usd": proc_u,
                    "current_value_usd": 0.0,
                    "unrealized_pnl_usd": 0.0,
                    "realized_pnl_usd": real_u,
                    "total_pnl_usd": real_u,
                    "percent_pnl": roi_pct,
                    "roi_pct": roi_pct,
                    "entry_at_wib": g["first_buy_wib"],
                    "closed_at_wib": g["last_exit_wib"],
                    "closed_ts_utc": g["last_exit_utc"],
                    "buy_count": g["buy_count"],
                    "sell_count": g["sell_count"] + (1 if g["redeem_usd"] > 0 else 0),
                    "tx_hash": g["exit_tx_hash"],
                    "tx_url": g["exit_tx_url"],
                })

            norm_closed.sort(key=lambda x: str(x.get("closed_ts_utc") or ""), reverse=True)
            closed_positions = norm_closed

            active_cost = round(sum(x["cost_usd"] for x in active_positions), 4)
            active_val = round(sum(x["current_value_usd"] for x in active_positions), 4)
            unr_total = round(sum(x["unrealized_pnl_usd"] for x in active_positions), 4)
            real_total = round(
                sum(x["realized_pnl_usd"] for x in active_positions)
                + sum(x["realized_pnl_usd"] for x in closed_positions),
                4,
            )
            closed_cost = round(sum(x["cost_usd"] for x in closed_positions), 4)
            closed_proc = round(sum(float(x.get("proceeds_usd") or 0.0) for x in closed_positions), 4)
            win_cnt = sum(1 for x in closed_positions if float(x.get("realized_pnl_usd") or 0.0) >= 0.0)
            loss_cnt = len(closed_positions) - win_cnt
            win_rate = round((win_cnt / len(closed_positions)) * 100.0, 1) if closed_positions else 0.0

            pos_pnl = round(unr_total + real_total, 4)
            tot_cost_all = round(active_cost + closed_cost, 4)
            unr_pct = round((unr_total / active_cost) * 100.0, 2) if active_cost > 0 else 0.0
            cash_bal = round(float(self.usdc_balance or 0.0), 4)
            tot_eq = round(cash_bal + active_val, 4)
            redeem_cnt = sum(1 for x in active_positions if x["redeemable"])

            # PnL Kumulatif Akun = Total Ekuitas - Setoran Bersih (Deposit - Withdraw), ROI vs Setoran Bersih
            if total_deposited > 0.0:
                cum_pnl = round(tot_eq - net_deposit, 4)
                roi_basis = round(net_deposit if net_deposit > 0.0 else total_deposited, 4)
                cum_pct = round((cum_pnl / roi_basis) * 100.0, 2) if roi_basis > 0.0 else 0.0
                pnl_basis_mode = "net_deposit"
            else:
                cum_pnl = pos_pnl
                roi_basis = tot_cost_all
                cum_pct = round((cum_pnl / tot_cost_all) * 100.0, 2) if tot_cost_all > 0.0 else 0.0
                pnl_basis_mode = "position_cost"

            return {
                "connected": True,
                "active_positions": active_positions,
                "closed_positions": closed_positions,
                "clob_open_orders": clob_open,
                "activities": activities[:80],
                "pnl_summary": {
                    "unrealized_pnl_usd": unr_total,
                    "unrealized_pnl_pct": unr_pct,
                    "realized_pnl_usd": real_total,
                    "position_pnl_usd": pos_pnl,
                    "cumulative_pnl_usd": cum_pnl,
                    "cumulative_pnl_pct": cum_pct,
                    "total_deposited_usd": total_deposited,
                    "total_withdrawn_usd": total_withdrawn,
                    "net_deposit_usd": net_deposit,
                    "roi_basis_usd": roi_basis,
                    "pnl_basis_mode": pnl_basis_mode,
                    "active_cost_usd": active_cost,
                    "active_value_usd": active_val,
                    "closed_cost_usd": closed_cost,
                    "closed_proceeds_usd": closed_proc,
                    "win_count": win_cnt,
                    "loss_count": loss_cnt,
                    "win_rate_pct": win_rate,
                    "total_cost_all_usd": tot_cost_all,
                    "cash_balance_usd": cash_bal,
                    "total_equity_usd": tot_eq,
                    "active_count": len(active_positions),
                    "closed_count": len(closed_positions),
                    "redeemable_count": redeem_cnt,
                },
                "updated_at_wib": _wib_now_str(),
            }

    def place_buy_order(
        self,
        token_id: str,
        price: float,
        size: float,
        neg_risk: bool = True,
        post_only: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            if not self.connected or self.client is None:
                raise RuntimeError("Polymarket V2 client belum terhubung.")
            resp = self.client.place_limit_order(
                asset_id=str(token_id),
                price=float(price),
                size=float(size),
                side="BUY",
                post_only=bool(post_only),
            )
            if not getattr(resp, "ok", False):
                code = getattr(resp, "code", "unknown")
                msg = getattr(resp, "message", str(resp))
                raise RuntimeError(f"Order ditolak CLOB ({code}): {msg}")
            oid = str(getattr(resp, "order_id", "") or f"clob-{int(time.time())}")
            status = str(getattr(resp, "status", "live")).upper()
            return {"order_id": oid, "status": status, "raw": str(resp)}

    def place_sell_order(
        self,
        token_id: str,
        price: float,
        size: float,
        post_only: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            if not self.connected or self.client is None:
                raise RuntimeError("Polymarket V2 client belum terhubung.")
            resp = self.client.place_limit_order(
                asset_id=str(token_id),
                price=float(price),
                size=float(size),
                side="SELL",
                post_only=bool(post_only),
            )
            if not getattr(resp, "ok", False):
                code = getattr(resp, "code", "unknown")
                msg = getattr(resp, "message", str(resp))
                raise RuntimeError(f"Order SELL ditolak CLOB ({code}): {msg}")
            oid = str(getattr(resp, "order_id", "") or f"clob-sell-{int(time.time())}")
            status = str(getattr(resp, "status", "live")).upper()
            return {"order_id": oid, "status": status, "raw": str(resp)}

    def cancel_order(self, order_id: str) -> Tuple[bool, str]:
        with self._lock:
            if not self.connected or self.client is None:
                return False, "Polymarket client belum terhubung"
            try:
                self.client.cancel_order(order_id=str(order_id))
                return True, f"Order {order_id} dibatalkan di Polymarket CLOB"
            except Exception as exc:
                return False, f"Gagal cancel {order_id}: {str(exc)[:140]}"

    def cancel_all(self) -> Tuple[bool, str]:
        with self._lock:
            if not self.connected or self.client is None:
                return False, "Polymarket client belum terhubung"
            try:
                self.client.cancel_all()
                return True, "Semua open order dibatalkan di Polymarket CLOB"
            except Exception as exc:
                return False, f"Gagal cancel_all: {str(exc)[:140]}"


class _GcsStateStore:
    """
    Penyimpanan permanen state & audit log ke Google Cloud Storage via JSON REST API murni
    (Python stdlib + Cloud Run Metadata Server token — 0 dependensi tambahan).
    """

    def __init__(self) -> None:
        self.bucket: str = os.environ.get("BOT_STATE_GCS_BUCKET", "").strip()
        self.object_name: str = os.environ.get("BOT_STATE_GCS_OBJECT", "bot_state.json").strip() or "bot_state.json"
        self.enabled: bool = bool(self.bucket)
        self.loaded_from_gcs: bool = False
        self.last_sync_wib: Optional[str] = None
        self.last_error: Optional[str] = None

        self._tok_lock = threading.Lock()
        self._access_token: Optional[str] = None
        self._token_expiry: float = 0.0

        self._up_lock = threading.Lock()
        self._pending_bytes: Optional[bytes] = None
        self._uploader_running: bool = False

    def _get_access_token(self) -> Optional[str]:
        with self._tok_lock:
            now = time.time()
            if self._access_token and now < (self._token_expiry - 60.0):
                return self._access_token
            # 1. Coba token dari env (berguna saat pengujian lokal eksplisit)
            env_tok = os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN", "").strip()
            if env_tok:
                self._access_token = env_tok
                self._token_expiry = now + 300.0
                return env_tok
            # 2. Metadata Server bawaan Google Cloud Run
            try:
                req = urllib.request.Request(
                    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
                    headers={"Metadata-Flavor": "Google"},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    obj = json.loads(resp.read().decode("utf-8"))
                tok = str(obj.get("access_token") or "")
                exp = float(obj.get("expires_in") or 300.0)
                if tok:
                    self._access_token = tok
                    self._token_expiry = now + exp
                    return tok
            except Exception as exc:
                self.last_error = f"Metadata token gagal: {str(exc)[:120]}"
            return None

    def download_json(self) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        tok = self._get_access_token()
        if not tok:
            return None
        obj_q = urllib.parse.quote(self.object_name, safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{self.bucket}/o/{obj_q}?alt=media"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                self.loaded_from_gcs = True
                self.last_sync_wib = _wib_now_str()
                self.last_error = None
                return parsed
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                self.last_error = None  # Boot pertama: file belum ada di bucket
            else:
                self.last_error = f"GCS download HTTP {exc.code}"
        except Exception as exc:
            self.last_error = f"GCS download error: {str(exc)[:120]}"
        return None

    def upload_sync(self, raw_bytes: bytes) -> bool:
        if not self.enabled:
            return False
        tok = self._get_access_token()
        if not tok:
            return False
        obj_q = urllib.parse.quote(self.object_name, safe="")
        url = f"https://storage.googleapis.com/upload/storage/v1/b/{self.bucket}/o?uploadType=media&name={obj_q}"
        req = urllib.request.Request(
            url,
            data=raw_bytes,
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json; charset=utf-8",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                resp.read()
            self.last_sync_wib = _wib_now_str()
            self.last_error = None
            return True
        except Exception as exc:
            self.last_error = f"GCS upload error: {str(exc)[:120]}"
            return False

    def upload_async(self, raw_bytes: bytes) -> None:
        if not self.enabled:
            return
        with self._up_lock:
            self._pending_bytes = raw_bytes
            if self._uploader_running:
                return
            self._uploader_running = True
        t = threading.Thread(target=self._flush_loop, name="gcs-state-sync", daemon=True)
        t.start()

    def _flush_loop(self) -> None:
        while True:
            with self._up_lock:
                payload = self._pending_bytes
                self._pending_bytes = None
                if payload is None:
                    self._uploader_running = False
                    return
            self.upload_sync(payload)

    def status(self) -> Dict[str, Any]:
        return {
            "gcs_enabled": self.enabled,
            "bucket": self.bucket or None,
            "object": self.object_name if self.enabled else None,
            "loaded_from_gcs": self.loaded_from_gcs,
            "last_sync_wib": self.last_sync_wib,
            "last_error": self.last_error,
        }


class WeatherAutoTrader:
    """
    Mesin Auto-Trader Cuaca 24/7 (Thread-Safe) dengan kontrol manual dari dashboard web.
    """

    def __init__(
        self,
        on_scan_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
        state_file: str = STATE_FILE,
    ) -> None:
        self._lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._watchdog_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None
        self._on_scan_complete = on_scan_complete
        self.state_file = state_file
        self._gcs_store = _GcsStateStore()

        # Konfigurasi default aman
        env_mode = os.environ.get("BOT_DEFAULT_MODE", "paper").strip().lower()
        if env_mode not in VALID_MODES:
            env_mode = "paper"
        env_auto = os.environ.get("BOT_AUTO_START", "true").strip().lower() in ("1", "true", "yes", "on")
        env_comp = os.environ.get("BOT_AUTO_COMPOUNDING", "true").strip().lower() in ("1", "true", "yes", "on")

        self.config: Dict[str, Any] = {
            "mode": "paper",  # Selalu mulai PAPER kecuali wallet siap & env/user aktifkan LIVE
            "auto_enabled": env_auto,
            "auto_manage_positions": True,  # Auto-eksekusi TP / SL / ADD_POSITION dari Gemini + Rem Besi
            "auto_compounding": env_comp,  # Default ON: dasar modal % otomatis mengikuti Total Ekuitas Live ($100 -> $120 -> ...)
            "order_style": "limit_instant",  # "limit_instant" | "maker_post_only"
            "capital_usd": float(os.environ.get("BOT_CAPITAL_USD", "100")),
            "max_events": int(os.environ.get("BOT_MAX_EVENTS", "0")),  # 0 = SEMUA KOTA AKTIF
            "model": os.environ.get("GEMINI_MODEL", "gemini-4-carbon"),
            "scan_interval_sec": int(os.environ.get("BOT_SCAN_INTERVAL_SEC", "300")),
            "max_exposure_pct": 80.0,
            "max_position_pct": wb.clamp_max_position_pct(os.environ.get("BOT_MAX_POSITION_PCT", "10")),  # Default 10% dari TOTAL PORTOFOLIO (ekuitas = kas + posisi aktif)
            "max_daily_trades": int(os.environ.get("BOT_MAX_DAILY_TRADES", "0")),  # 0 = Tanpa Batas (Unlimited)
            "order_ttl_sec": 900,  # 15 menit auto-cancel order Limit Instant menggantung
            "maker_sniper_ttl_sec": 2700,  # 45 menit auto-cancel khusus antrian pasif Maker Sniper 0% Fee
            "position_cooldown_sec": 900,  # 15 menit anti-churning untuk TP/ADD (SL darurat melewati cooldown)
            "watchdog_enabled": True,  # Fast Position Watchdog 30 detik (Instant TP >= $0.988 & Emergency SL drop >= 6¢)
            "watchdog_interval_sec": max(15, min(120, int(os.environ.get("BOT_WATCHDOG_INTERVAL_SEC", "30")))),
            "watchdog_tp_bid_threshold": max(0.95, min(0.998, float(os.environ.get("BOT_WATCHDOG_TP_BID", "0.988")))),
            "watchdog_sl_drop_cents": max(0.03, min(0.25, float(os.environ.get("BOT_WATCHDOG_SL_DROP", "0.06")))),
            "watchdog_sl_throttle_sec": max(60, min(900, int(os.environ.get("BOT_WATCHDOG_SL_THROTTLE_SEC", "180")))),
            "smart_gemini_trigger": os.environ.get("BOT_SMART_GEMINI_TRIGGER", "false").strip().lower() in ("1", "true", "yes", "on"),  # Default OFF (mode penuh seperti sekarang); ON = hemat ~90% API
            "risk_profile": os.environ.get("BOT_RISK_PROFILE", "strict").strip().lower() if os.environ.get("BOT_RISK_PROFILE", "strict").strip().lower() in VALID_RISK_PROFILES else "strict",  # "strict" | "aggressive" | "bold" | "turbo"
            "kill_switch": False,
        }

        self.paper_balance_usd: float = float(self.config["capital_usd"])
        self.open_orders: List[Dict[str, Any]] = []
        self.trade_history: List[Dict[str, Any]] = []
        self.purchased_keys_by_day: Dict[str, List[str]] = {}
        self.purchased_tokens_by_day: Dict[str, List[str]] = {}
        self.position_action_cooldowns: Dict[str, float] = {}
        self._recent_closed_sell_ts: Dict[str, float] = {}
        self._last_pos_audit_ts: float = 0.0
        self._last_pos_prices: Dict[str, float] = {}
        self._watchdog_peak_bid: Dict[str, float] = {}
        self._watchdog_sl_audit_ts: Dict[str, float] = {}
        self._watchdog_sl_audit_bid: Dict[str, float] = {}
        self._watchdog_checks: int = 0
        self._watchdog_monitored_count: int = 0
        self._watchdog_last_check_wib: Optional[str] = None
        self._watchdog_tp_count: int = 0
        self._watchdog_sl_audits: int = 0
        self._watchdog_sl_execs: int = 0
        self._watchdog_last_event: Optional[str] = None
        self.logs: List[Dict[str, Any]] = []
        self._log_seq: int = 0
        self.audit_log_file: str = os.environ.get("BOT_AUDIT_LOG_FILE", "/tmp/poly_audit_logs.jsonl")

        self.is_ticking: bool = False
        self.tick_count: int = 0
        self.last_tick_utc: Optional[str] = None
        self.last_tick_wib: Optional[str] = None
        self.last_tick_duration_sec: float = 0.0
        self.next_tick_epoch: float = 0.0
        self.last_scan_summary: Dict[str, Any] = {}
        self.last_dataset_result: Optional[Dict[str, Any]] = None

        self.live_client = LivePolymarketClient()
        self.geoblock: Dict[str, Any] = {"checked": False, "blocked": False, "country": "UNKNOWN", "ip_ok": True}

        self._load_state()
        self._init_wallet_and_geo()
        if env_mode == "live" and os.environ.get("BOT_CONFIRM_LIVE", "").strip().upper() == "YES":
            if self.live_client.connected and not self.geoblock.get("blocked"):
                self.config["mode"] = "live"

    @staticmethod
    def _scrub_detail(obj: Any) -> Any:
        """Pastikan tidak ada kunci rahasia yang pernah tercatat di audit log."""
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                kl = str(k).lower()
                if any(s in kl for s in ("private_key", "secret", "password", "api_key", "passphrase", "token_secret")):
                    out[k] = "[REDACTED]"
                else:
                    out[k] = WeatherAutoTrader._scrub_detail(v)
            return out
        if isinstance(obj, list):
            return [WeatherAutoTrader._scrub_detail(x) for x in obj[:50]]
        if isinstance(obj, str) and len(obj) > 2000:
            return obj[:2000] + "...[truncated]"
        return obj

    def _log(
        self,
        level: str,
        msg: str,
        category: str = "SYSTEM",
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        lvl = level.upper()
        cat = category.upper()
        clean_detail = self._scrub_detail(detail) if detail is not None else None
        with self._lock:
            self._log_seq += 1
            entry: Dict[str, Any] = {
                "id": self._log_seq,
                "ts_utc": _utc_now_iso(),
                "ts_wib": _wib_now_str(),
                "level": lvl,
                "category": cat,
                "msg": msg,
            }
            if clean_detail is not None:
                entry["detail"] = clean_detail
            self.logs.insert(0, entry)
            self.logs = self.logs[:500]
            logs_snap = list(self.logs)
        # Simpan JSON Lines di disk lokal dengan rotasi otomatis > 2 MB agar RAM-disk /tmp Cloud Run tidak OOM saat 24/7
        try:
            if os.path.exists(self.audit_log_file) and os.path.getsize(self.audit_log_file) > (2 * 1024 * 1024):
                tmp_log = self.audit_log_file + ".rot"
                with open(tmp_log, "w", encoding="utf-8") as f:
                    for it in reversed(logs_snap):
                        f.write(json.dumps(it, ensure_ascii=False) + "\n")
                os.replace(tmp_log, self.audit_log_file)
            else:
                with open(self.audit_log_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass
        # Cetak terstruktur ke stdout agar otomatis terindeks Google Cloud Logging
        gcp_sev = "ERROR" if lvl == "ERROR" else ("WARNING" if lvl == "WARN" else "INFO")
        try:
            print(
                json.dumps(
                    {
                        "severity": gcp_sev,
                        "bot_level": lvl,
                        "category": cat,
                        "message": msg,
                        "detail": clean_detail,
                        "ts_wib": entry["ts_wib"],
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
        except Exception:
            print(f"[bot:{lvl.lower()}:{cat.lower()}] {msg}", flush=True)

    def _build_state_bytes(self) -> bytes:
        now_ts = time.time()
        with self._lock:
            # Bersihkan cooldown & anti-double-sell lama (> 24 jam) agar state & RAM tetap ramping 24/7
            self.position_action_cooldowns = {
                k: v for k, v in self.position_action_cooldowns.items()
                if (now_ts - float(v or 0.0)) < 86400.0
            }
            self._recent_closed_sell_ts = {
                k: v for k, v in self._recent_closed_sell_ts.items()
                if (now_ts - float(v or 0.0)) < 86400.0
            }
            payload = {
                "state_version": 2,
                "saved_at_utc": _utc_now_iso(),
                "config": dict(self.config),
                "paper_balance_usd": round(self.paper_balance_usd, 4),
                "tick_count": int(self.tick_count),
                "last_tick_utc": self.last_tick_utc,
                "last_tick_wib": self.last_tick_wib,
                "last_scan_summary": dict(self.last_scan_summary),
                "open_orders": list(self.open_orders),
                "trade_history": list(self.trade_history[:300]),
                "purchased_keys_by_day": dict(self.purchased_keys_by_day),
                "purchased_tokens_by_day": dict(self.purchased_tokens_by_day),
                "position_action_cooldowns": dict(self.position_action_cooldowns),
                "log_seq": int(self._log_seq),
                "logs": list(self.logs[:500]),
            }
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

    def _save_state(self) -> None:
        raw_bytes = self._build_state_bytes()
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw_bytes)
            os.replace(tmp, self.state_file)
        except Exception:
            pass
        if self._gcs_store.enabled:
            self._gcs_store.upload_async(raw_bytes)

    def flush_state_sync(self) -> None:
        """Simpan state sinkron ke disk + GCS saat container menerima SIGTERM (0 kehilangan data)."""
        raw_bytes = self._build_state_bytes()
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw_bytes)
            os.replace(tmp, self.state_file)
        except Exception:
            pass
        if self._gcs_store.enabled:
            self._gcs_store.upload_sync(raw_bytes)

    def _load_state(self) -> None:
        data: Optional[Dict[str, Any]] = None
        if self._gcs_store.enabled:
            remote_data = self._gcs_store.download_json()
            if isinstance(remote_data, dict):
                data = remote_data
                try:
                    tmp = self.state_file + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, indent=2)
                    os.replace(tmp, self.state_file)
                except Exception:
                    pass

        if data is None and os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = None

        if not isinstance(data, dict):
            return

        try:
            if isinstance(data.get("config"), dict):
                for k in self.config:
                    if k in data["config"]:
                        self.config[k] = data["config"][k]
                # Migrasi 1x dari default lama (6 tx/hari) ke default baru (0 = Tanpa Batas)
                if int(data.get("state_version") or 1) < 2 and int(self.config.get("max_daily_trades") or 0) == 6:
                    self.config["max_daily_trades"] = 0
            if data.get("paper_balance_usd") is not None:
                self.paper_balance_usd = float(data["paper_balance_usd"])
            if data.get("tick_count") is not None:
                self.tick_count = int(data["tick_count"])
            if data.get("last_tick_utc"):
                self.last_tick_utc = str(data["last_tick_utc"])
            if data.get("last_tick_wib"):
                self.last_tick_wib = str(data["last_tick_wib"])
            if isinstance(data.get("last_scan_summary"), dict):
                self.last_scan_summary = data["last_scan_summary"]
            if isinstance(data.get("open_orders"), list):
                self.open_orders = data["open_orders"]
            if isinstance(data.get("trade_history"), list):
                self.trade_history = data["trade_history"][:300]
            if isinstance(data.get("purchased_keys_by_day"), dict):
                self.purchased_keys_by_day = data["purchased_keys_by_day"]
            if isinstance(data.get("purchased_tokens_by_day"), dict):
                self.purchased_tokens_by_day = data["purchased_tokens_by_day"]
            if isinstance(data.get("position_action_cooldowns"), dict):
                self.position_action_cooldowns = {
                    str(k): float(v) for k, v in data["position_action_cooldowns"].items()
                }
            if isinstance(data.get("logs"), list):
                self.logs = data["logs"][:500]
                max_id = max((int(x.get("id") or 0) for x in self.logs), default=0)
                self._log_seq = max(int(data.get("log_seq") or 0), max_id)
                # Pulihkan juga audit_log_file lokal dari riwayat log yang tersimpan
                try:
                    with open(self.audit_log_file, "w", encoding="utf-8") as f:
                        for entry in reversed(self.logs):
                            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                except Exception:
                    pass
        except Exception:
            pass

    def _backfill_live_trade_history(self) -> int:
        """
        Sinkronisasi & rekonsiliasi transaksi LIVE dari Polymarket Data API v2 ke `trade_history` lokal:
        - Jika sudah ada catatan bot lokal pada hari & sisi (BUY/SELL) yang sama dalam selisih <= 120 detik
          untuk kota/market yang sama, GABUNGKAN (update dengan harga/nominal fill aktual & tx_hash) tanpa duplikat!
        - Juga membersihkan duplikat lama antara `polymarket_sync` dan catatan bot lokal.
        """
        port = getattr(self, "_portfolio_cache", None) or {}
        acts = port.get("activities") or []

        def _parse_wib_epoch(s: str) -> float:
            try:
                clean = str(s or "").replace(" WIB", "").strip()
                fmt = "%Y-%m-%d %H:%M:%S" if len(clean) >= 19 else "%Y-%m-%d %H:%M"
                return dt.datetime.strptime(clean[:19], fmt).timestamp()
            except Exception:
                return 0.0

        def _is_sell_act(act_str: str) -> bool:
            return str(act_str or "").upper().startswith("SELL")

        def _same_market_words(t1: str, t2: str) -> bool:
            w1 = {w for w in str(t1 or "").lower().replace("?", "").split() if len(w) >= 4}
            w2 = {w for w in str(t2 or "").lower().replace("?", "").split() if len(w) >= 4}
            stop = {"will", "highest", "lowest", "temperature", "between", "december", "january", "february", "march", "april", "june", "july", "august", "september", "october", "november"}
            c1 = w1 - stop
            c2 = w2 - stop
            return bool(c1 and c2 and (c1 & c2))

        added = 0
        merged = 0
        with self._lock:
            # 1. Bersihkan duplikat lama antara baris bot lokal & polymarket_sync (selisih <= 120d, kota & sisi sama)
            bot_live = [t for t in self.trade_history if t.get("mode") == "live" and t.get("source") != "polymarket_sync"]
            cleaned_hist: List[Dict[str, Any]] = []
            for t in self.trade_history:
                if t.get("mode") == "live" and t.get("source") == "polymarket_sync":
                    t_ep = _parse_wib_epoch(t.get("filled_at_wib") or t.get("created_at_wib") or "")
                    t_sell = _is_sell_act(t.get("action") or "")
                    dup_bot = None
                    for b in bot_live:
                        b_ep = _parse_wib_epoch(b.get("filled_at_wib") or b.get("created_at_wib") or "")
                        if (
                            b.get("day_utc") == t.get("day_utc")
                            and _is_sell_act(b.get("action") or "") == t_sell
                            and _same_market_words(b.get("event_title") or "", t.get("event_title") or "")
                            and t_ep > 0 and b_ep > 0 and abs(t_ep - b_ep) <= 120.0
                        ):
                            dup_bot = b
                            break
                    if dup_bot is not None:
                        # Perbarui catatan bot dengan angka fill on-chain aktual lalu buang duplikat sync
                        if t.get("tx_hash"):
                            dup_bot["tx_hash"] = t["tx_hash"]
                        dup_bot["event_title"] = t.get("event_title") or dup_bot.get("event_title")
                        dup_bot["price"] = t.get("price") or dup_bot.get("price")
                        dup_bot["shares"] = t.get("shares") or dup_bot.get("shares")
                        dup_bot["cost_usd"] = t.get("cost_usd") or dup_bot.get("cost_usd")
                        merged += 1
                        continue
                cleaned_hist.append(t)
            self.trade_history = cleaned_hist

            existing_txs = {str(t.get("tx_hash") or "") for t in self.trade_history if t.get("tx_hash")}
            new_rows: List[Dict[str, Any]] = []
            for a in acts:
                if str(a.get("type") or "").upper() != "TRADE":
                    continue
                txh = str(a.get("tx_hash") or "")
                if txh and txh in existing_txs:
                    continue
                ts_utc = str(a.get("ts_utc") or "")
                day_utc = ts_utc[:10] if len(ts_utc) >= 10 else _today_utc()
                title = str(a.get("title") or "Polymarket Trade")
                outcome = str(a.get("outcome") or "-")
                side = str(a.get("side") or "BUY").upper()
                amt = round(float(a.get("amount_usd") or 0.0), 2)
                sh = round(float(a.get("shares") or 0.0), 2)
                px = round(float(a.get("price") or 0.0), 4)
                a_ep = _parse_wib_epoch(a.get("ts_wib") or "")
                a_sell = (side == "SELL")

                # Cek apakah cocok dengan order bot lokal yang baru tereksekusi (selisih <= 120 detik)
                matched_local = None
                for t in self.trade_history:
                    if t.get("mode") != "live":
                        continue
                    t_ep = _parse_wib_epoch(t.get("filled_at_wib") or t.get("created_at_wib") or "")
                    if (
                        t.get("day_utc") == day_utc
                        and _is_sell_act(t.get("action") or "") == a_sell
                        and _same_market_words(t.get("event_title") or "", title)
                        and a_ep > 0 and t_ep > 0 and abs(a_ep - t_ep) <= 120.0
                    ):
                        matched_local = t
                        break

                if matched_local is not None:
                    if txh:
                        matched_local["tx_hash"] = txh
                        existing_txs.add(txh)
                    matched_local["event_title"] = title
                    matched_local["price"] = px
                    matched_local["shares"] = sh
                    matched_local["cost_usd"] = amt
                    merged += 1
                    continue

                if txh:
                    existing_txs.add(txh)
                action_lbl = f"BUY {outcome.upper()}" if side == "BUY" else f"SELL ({outcome.upper()})"
                est_prof = round(sh * (1.0 - px), 2) if (side == "BUY" and 0.0 < px < 1.0) else 0.0
                new_rows.append({
                    "order_id": f"poly-{txh[:12]}" if txh else f"poly-{int(time.time() * 1000)}-{added}",
                    "tx_hash": txh,
                    "mode": "live",
                    "source": "polymarket_sync",
                    "order_style": "limit_instant",
                    "post_only": False,
                    "day_utc": day_utc,
                    "created_ts": a_ep or time.time(),
                    "created_at_wib": a.get("ts_wib") or _wib_now_str(),
                    "filled_at_wib": a.get("ts_wib") or _wib_now_str(),
                    "event_title": title,
                    "url": a.get("url") or "",
                    "icao": "-",
                    "bracket": outcome,
                    "action": action_lbl,
                    "price": px,
                    "shares": sh,
                    "cost_usd": amt,
                    "est_profit_usd": est_prof,
                    "status": "FILLED",
                })
                added += 1
            if new_rows:
                self.trade_history = (new_rows + self.trade_history)[:300]
        if added > 0 or merged > 0:
            if added > 0:
                self._log(
                    "INFO",
                    f"Backfill otomatis {added} transaksi LIVE dari Polymarket Data API v2 ke riwayat permanen bot.",
                    category="WALLET",
                )
            self._save_state()
        return added

    def _init_wallet_and_geo(self) -> None:
        self.geoblock = check_polymarket_geoblock()
        creds = load_wallet_credentials()
        if creds["configured"]:
            ok, msg = self.live_client.connect()
            self._log("INFO" if ok else "WARN", msg, category="WALLET")
            if ok:
                self._sync_clob_anti_double_buy()
                self.get_portfolio(force=True)
                self._backfill_live_trade_history()
        else:
            self._log(
                "INFO",
                "Bot siap di mode PAPER (simulasi 24/7). Pasang secret Polymarket untuk mengaktifkan transaksi LIVE.",
                category="SYSTEM",
            )

        # Validasi keamanan jika state yang dipulihkan dari GCS berada di mode LIVE
        if self.config.get("mode") == "live":
            if not self.live_client.connected or self.geoblock.get("blocked"):
                self.config["mode"] = "paper"
                self._log(
                    "WARN",
                    "State sebelumnya di mode LIVE diturunkan ke PAPER karena wallet belum siap atau IP geo-blocked.",
                    category="SYSTEM",
                )
            else:
                self._log(
                    "INFO",
                    f"State permanen dipulihkan (Mode LIVE dipertahankan · Siklus #{self.tick_count} · {len(self.trade_history)} riwayat transaksi · {len(self.logs)} log).",
                    category="SYSTEM",
                )

    def _sync_clob_anti_double_buy(self) -> None:
        """
        Tarik HANYA transaksi BUY yang benar-benar TERISI (FILLED) hari ini dari Polymarket CLOB
        agar anti-double-buy akurat tanpa pernah memblokir permanen order Maker Sniper yang batal TTL!
        """
        if not self.live_client.connected:
            return
        today = _today_utc()
        toks: Set[str] = set()

        recent_trades = self.live_client.get_recent_trades()
        now_ts = time.time()
        for t in recent_trades:
            aid = str(t.get("asset_id") or t.get("token_id") or "")
            side_u = str(t.get("side") or "").upper()
            if side_u == "SELL":
                continue
            ts_raw = t.get("match_time") or t.get("timestamp") or t.get("created_at")
            is_today = False
            if ts_raw is not None:
                try:
                    tval = float(ts_raw)
                    if tval > 1e12:
                        tval /= 1000.0
                    t_day = dt.datetime.fromtimestamp(tval, tz=dt.timezone.utc).strftime("%Y-%m-%d")
                    is_today = (t_day == today) or ((now_ts - tval) <= 72000 and t_day == today)
                except (ValueError, TypeError):
                    is_today = today in str(ts_raw)
            if aid and is_today:
                toks.add(aid)

        with self._lock:
            # Sertakan juga transaksi LIVE FILLED hari ini dari trade_history lokal (bukan CANCELED_TTL/OPEN!)
            for h in self.trade_history:
                if (
                    h.get("mode") == "live"
                    and h.get("day_utc") == today
                    and h.get("status") == "FILLED"
                    and not str(h.get("action") or "").upper().startswith("SELL")
                ):
                    tid = str(h.get("token_id") or "")
                    if tid:
                        toks.add(tid)

            prev_toks = set(self.purchased_tokens_by_day.get(today, []))
            purged = len(prev_toks - toks)
            self.purchased_tokens_by_day[today] = sorted(toks)
            # Bersihkan key hari-hari lama (> 3 hari)
            cutoff_days = sorted(self.purchased_tokens_by_day.keys())[-3:]
            self.purchased_tokens_by_day = {d: self.purchased_tokens_by_day[d] for d in cutoff_days}
            if purged > 0:
                self._log(
                    "INFO",
                    f"Sinkronisasi Anti-Double-Buy: {purged} token dari order batal/belum terisi dibersihkan otomatis ({len(toks)} token terisi hari ini tetap terlindungi).",
                    category="SYSTEM",
                )
        if purged > 0:
            self._save_state()

    def start_daemon(self) -> None:
        self._stop_event.clear()
        started_main = False
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._daemon_loop, name="PolyWeather24x7Daemon", daemon=True)
            self._thread.start()
            started_main = True
        started_wd = False
        if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
            self._watchdog_thread = threading.Thread(
                target=self._position_watchdog_loop,
                name="PolyFastPositionWatchdog",
                daemon=True,
            )
            self._watchdog_thread.start()
            started_wd = True
        if started_main or started_wd:
            wd_int = int(self.config.get("watchdog_interval_sec") or 30)
            wd_tp = float(self.config.get("watchdog_tp_bid_threshold") or 0.988)
            wd_sl = float(self.config.get("watchdog_sl_drop_cents") or 0.06) * 100.0
            self._log(
                "INFO",
                f"Daemon Auto-Trader 24/7 dimulai (Mode: {self.config['mode'].upper()}, Scan: {self.config['scan_interval_sec']}d, "
                f"Watchdog Posisi: {wd_int}d · Instant TP >= ${wd_tp:.3f} · Audit SL Darurat >= {wd_sl:.0f}¢).",
                category="SYSTEM",
            )

    def stop_daemon(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def trigger_tick_now(self) -> Dict[str, Any]:
        """Picu 1 siklus scan + evaluasi + eksekusi segera (dipanggil tombol manual di web)."""
        return self.run_single_tick(trigger="manual")

    def _daemon_loop(self) -> None:
        # Tunggu sebentar 4 detik saat container boot agar /healthz Cloud Run cepat siap
        if self._stop_event.wait(4.0):
            return
        while not self._stop_event.is_set():
            interval = max(120, min(1800, int(self.config.get("scan_interval_sec") or 300)))
            try:
                if self.config.get("auto_enabled") and not self.config.get("kill_switch"):
                    self.run_single_tick(trigger="daemon_24x7")
                else:
                    # Tetap kelola TTL cancel open order meski auto_enabled sedang paused
                    self._reconcile_open_orders(live_books_by_token={})
            except Exception as exc:
                self._log("ERROR", f"Error siklus daemon 24/7: {exc}")

            self.next_tick_epoch = time.time() + interval
            self._wake_event.clear()
            self._wake_event.wait(timeout=interval)

    def _position_watchdog_loop(self) -> None:
        """
        Loop Watchdog Posisi Cepat (setiap 30 detik):
        - Hanya berjalan aktif di Mode LIVE + Auto ON + Auto TP/SL ON + ada posisi aktif.
        - 0 beban Open-Meteo / Gamma saat normal; hanya cek orderbook CLOB posisi aktif (<0.5s).
        """
        if self._stop_event.wait(12.0):
            return
        while not self._stop_event.is_set():
            wd_interval = max(15, min(120, int(self.config.get("watchdog_interval_sec") or 30)))
            try:
                self.run_watchdog_sweep()
            except Exception as exc:
                self._log("ERROR", f"Error Fast Position Watchdog 30d: {exc}", category="WATCHDOG")
            if self._stop_event.wait(float(wd_interval)):
                break

    def run_watchdog_sweep(self) -> Dict[str, Any]:
        """
        1 sapuan Watchdog Posisi Cepat (30 detik):
          - Jalur A (Instant Auto-TP, 0 detik tunggu Gemini):
            Jika posisi LIVE profit (`best_bid > avg_price`) DAN `best_bid >= $0.988` dengan likuiditas bid nyata,
            langsung jual 100% Limit Instant agar profit terkunci dan saldo segera bebas untuk kota berikutnya.
          - Jalur B (Emergency SL Audit, ~10 detik khusus 1 kota):
            Jika `best_bid` jatuh >= 6¢ (dari `avg_price` atau `peak_bid`) dan sedang rugi (`best_bid < avg_price`,
            `best_bid >= $0.03`, bukan Math-Lock menang), tarik METAR terbaru khusus 1 bandara ICAO tersebut (<0.5s)
            lalu audit darurat 1 posisi lewat Gemini 4 + Risk Firewall; jika cuaca terbukti berbalik, eksekusi SL segera!
        """
        if not self._watchdog_lock.acquire(blocking=False):
            return {"ok": False, "skipped": True, "reason": "Watchdog sedang berjalan."}

        try:
            with self._lock:
                if not self.config.get("watchdog_enabled", True):
                    return {"ok": True, "skipped": True, "reason": "Watchdog dinonaktifkan."}
                if self.config.get("kill_switch") or not self.config.get("auto_enabled"):
                    return {"ok": True, "skipped": True, "reason": "Auto-trade sedang jeda / Kill Switch aktif."}
                if not self.config.get("auto_manage_positions", True):
                    return {"ok": True, "skipped": True, "reason": "Auto TP/SL/Add sedang OFF."}
                if self.config.get("mode", "paper") != "live":
                    return {"ok": True, "skipped": True, "reason": "Mode PAPER — Watchdog standby."}
                if not self.live_client.connected or self.geoblock.get("blocked"):
                    return {"ok": True, "skipped": True, "reason": "Wallet LIVE belum siap / geo-blocked."}

                tp_thresh = max(0.95, min(0.998, float(self.config.get("watchdog_tp_bid_threshold") or 0.988)))
                sl_drop = max(0.03, min(0.25, float(self.config.get("watchdog_sl_drop_cents") or 0.06)))
                sl_throttle = max(60, min(900, int(self.config.get("watchdog_sl_throttle_sec") or 180)))
                cooldown = int(self.config.get("position_cooldown_sec") or 900)
                model = str(self.config.get("model") or "gemini-4-carbon")
                cached_ds = self.last_dataset_result

            port = self.get_portfolio(force=False)
            raw_positions = list(port.get("active_positions") or [])
            monitored = [
                p for p in raw_positions
                if p.get("asset_id")
                and not bool(p.get("redeemable"))
                and float(p.get("current_size") or 0.0) >= 1.0
                and float(p.get("avg_price") or 0.0) > 0.0
            ]
            now_ts = time.time()
            active_aids = [str(p["asset_id"]) for p in monitored]
            active_aid_set = set(active_aids)

            with self._lock:
                self._watchdog_checks += 1
                self._watchdog_monitored_count = len(monitored)
                self._watchdog_last_check_wib = _wib_now_str()
                # Bersihkan tracking untuk posisi yang sudah tutup
                for k in list(self._watchdog_peak_bid.keys()):
                    if k not in active_aid_set:
                        self._watchdog_peak_bid.pop(k, None)
                for k in list(self._watchdog_sl_audit_ts.keys()):
                    if k not in active_aid_set:
                        self._watchdog_sl_audit_ts.pop(k, None)
                        self._watchdog_sl_audit_bid.pop(k, None)

            if not monitored:
                return {"ok": True, "monitored": 0, "tp_executed": 0, "sl_audits": 0, "sl_executed": 0}

            # Tarik orderbook CLOB HANYA untuk token posisi aktif (< 0.5 detik)
            books = wb.fetch_clob_books(active_aids)

            # Indeks metadata cuaca & bracket dari hasil scan 5 menit terakhir (0 panggilan Gamma/Open-Meteo)
            ev_by_token: Dict[str, Tuple[Dict[str, Any], Dict[str, Any], str]] = {}
            if isinstance(cached_ds, dict):
                for ev in (cached_ds.get("events") or []):
                    for b in (ev.get("brackets") or []):
                        if b.get("yes_token_id"):
                            ev_by_token[str(b["yes_token_id"])] = (ev, b, "yes")
                        if b.get("no_token_id"):
                            ev_by_token[str(b["no_token_id"])] = (ev, b, "no")

            tp_exec_cnt = 0
            sl_audit_cnt = 0
            sl_exec_cnt = 0
            pnl_sum = port.get("pnl_summary") or {}
            gemini_enabled = bool(os.environ.get("GEMINI_API_KEY", "").strip())

            for p in monitored:
                aid = str(p["asset_id"])
                title = str(p.get("title") or "Unknown Position")
                outcome = str(p.get("outcome") or "-")
                cur_size = float(p.get("current_size") or 0.0)
                avg_px = float(p.get("avg_price") or 0.0)
                cur_cost = float(p.get("cost_usd") or round(cur_size * avg_px, 2))

                bk = books.get(aid)
                if not isinstance(bk, dict):
                    continue
                bids_raw = bk.get("bids") or []
                asks_raw = bk.get("asks") or []
                bid_levels = sorted(
                    [(float(x["price"]), float(x["size"])) for x in bids_raw if float(x.get("price") or 0) > 0 and float(x.get("size") or 0) > 0],
                    key=lambda z: z[0],
                    reverse=True,
                )
                ask_levels = sorted(
                    [(float(x["price"]), float(x["size"])) for x in asks_raw if float(x.get("price") or 0) > 0 and float(x.get("size") or 0) > 0],
                    key=lambda z: z[0],
                )
                if not bid_levels:
                    continue

                best_bid = bid_levels[0][0]
                best_ask = ask_levels[0][0] if ask_levels else float(p.get("current_price") or best_bid)
                spread = round(max(0.0, best_ask - best_bid), 4)
                bid_depth_5c = round(sum(px * sz for px, sz in bid_levels if px >= best_bid - 0.05 - 1e-9), 2)
                tp_floor = max(0.985, tp_thresh - 0.003)
                bid_depth_tp = round(sum(px * sz for px, sz in bid_levels if px >= tp_floor - 1e-9), 2)

                ev_info = ev_by_token.get(aid)
                cached_ev = ev_info[0] if ev_info else None
                cached_br = ev_info[1] if ev_info else None
                cached_pfx = ev_info[2] if ev_info else ("no" if outcome.strip().lower() == "no" else "yes")

                # Baca tick_size aktual langsung dari CLOB book (penting saat harga >= $0.96 karena tick bisa 0.001!)
                tick_sz = float((cached_br or {}).get("tick_size") or 0.01)
                if bk.get("tick_size") is not None:
                    try:
                        bt = float(bk["tick_size"])
                        if 0.001 <= bt <= 0.05:
                            tick_sz = bt
                    except (TypeError, ValueError):
                        pass
                neg_risk = bool(bk.get("neg_risk")) if bk.get("neg_risk") is not None else bool((cached_br or {}).get("neg_risk", True))
                icao = str((cached_ev or {}).get("icao") or "-")

                # Perbarui peak bid untuk deteksi penurunan mendadak
                with self._lock:
                    prev_peak = self._watchdog_peak_bid.get(aid)
                    peak_bid = max(prev_peak if prev_peak is not None else max(avg_px, best_bid), best_bid)
                    self._watchdog_peak_bid[aid] = peak_bid
                    last_act_ts = float(self.position_action_cooldowns.get(aid) or 0.0)
                    last_sell_ts = float(self._recent_closed_sell_ts.get(aid) or 0.0)
                    last_sl_audit_ts = float(self._watchdog_sl_audit_ts.get(aid) or 0.0)
                    last_sl_audit_bid = self._watchdog_sl_audit_bid.get(aid)

                # Jangan lakukan aksi apa pun jika baru saja eksekusi SELL < 90 detik lalu
                if (now_ts - last_sell_ts) < 90.0:
                    continue

                # ================= JALUR A: INSTANT AUTO-TP (0 DETIK TUNGGU GEMINI · BYPASS COOLDOWN ADD) =================
                # Cooldown 15m pasca-ADD tidak boleh menghalangi TP instan >= $0.988 (tetap dipagari anti-double-SELL 90d & cek open SELL CLOB)
                min_tp_liq = min(2.0, round(cur_size * best_bid * 0.25, 2))
                if (
                    best_bid >= tp_thresh
                    and best_bid > avg_px
                    and bid_depth_tp >= min_tp_liq
                ):
                    est_realized = round((best_bid - avg_px) * cur_size, 2)
                    tp_act = {
                        "asset_id": aid,
                        "title": title,
                        "outcome": outcome,
                        "url": p.get("url") or "",
                        "icao": icao,
                        "action": "TAKE_PROFIT",
                        "urgency": "HIGH",
                        "current_size": round(cur_size, 4),
                        "avg_price": round(avg_px, 4),
                        "best_bid": round(best_bid, 4),
                        "best_ask": round(best_ask, 4),
                        "sell_pct": 100.0,
                        "sell_shares": math.floor(cur_size * 100.0) / 100.0,
                        "target_price": round(best_bid, 4),
                        "post_only": False,
                        "tick_size": tick_sz,
                        "neg_risk": neg_risk,
                        "est_realized_pnl_usd": est_realized,
                        "reasoning_id": (
                            f"Watchdog 30d Instant Auto-TP: best_bid ${best_bid:.3f} >= ambang ${tp_thresh:.3f} "
                            f"(avg ${avg_px:.3f}, bid depth ${bid_depth_tp:.2f}). Kunci profit segera & bebaskan modal."
                        ),
                    }
                    # Re-check mode & auto flag tepat sebelum eksekusi
                    with self._lock:
                        still_ok = (
                            self.config.get("mode") == "live"
                            and self.config.get("auto_enabled")
                            and self.config.get("auto_manage_positions", True)
                            and not self.config.get("kill_switch")
                        )
                    if not still_ok:
                        break
                    ok_tp, msg_tp, _ = self.execute_position_action(tp_act, source="watchdog")
                    if ok_tp:
                        tp_exec_cnt += 1
                        with self._lock:
                            self._watchdog_tp_count += 1
                            self._watchdog_last_event = f"Instant TP {title[:36]} @ ${best_bid:.3f} ({est_realized:+.2f})"
                        self._log(
                            "ORDER",
                            f"[WATCHDOG 30d INSTANT TP] {title} ({outcome}) @ ${best_bid:.3f} (avg ${avg_px:.3f}, est {est_realized:+.2f})",
                            category="WATCHDOG",
                            detail={"asset_id": aid, "best_bid": best_bid, "avg_price": avg_px, "bid_depth_tp_usd": bid_depth_tp, "result": msg_tp},
                        )
                        continue
                    else:
                        self._log(
                            "WARN",
                            f"[WATCHDOG 30d TP SKIP] {title} @ ${best_bid:.3f}: {msg_tp}",
                            category="WATCHDOG",
                            detail={"asset_id": aid, "best_bid": best_bid, "reason": msg_tp},
                        )
                        continue

                # ================= JALUR B: EMERGENCY SL AUDIT (~10 DETIK, 1 KOTA) =================
                drop_from_avg = round(avg_px - best_bid, 4)
                drop_from_peak = round(peak_bid - best_bid, 4)
                triggered_drop = (drop_from_avg >= sl_drop) or (drop_from_peak >= sl_drop)
                if not (triggered_drop and best_bid < avg_px and best_bid >= 0.03):
                    continue
                if not gemini_enabled:
                    continue

                # Throttle 3 menit per posisi KECUALI harga jatuh lagi >= 6¢ dari harga audit SL terakhir
                in_throttle = (now_ts - last_sl_audit_ts) < sl_throttle
                second_leg_down = (last_sl_audit_bid is not None) and ((last_sl_audit_bid - best_bid) >= sl_drop)
                if in_throttle and not second_leg_down:
                    continue

                # Wajib punya konteks meteorologi kota agar Gemini tidak menilai buta
                if cached_ev is None or cached_br is None:
                    continue

                kind = str(cached_ev.get("kind") or "highest")
                unit = str(cached_ev.get("unit") or "C")
                target_date = str(cached_ev.get("target_date") or "")
                utc_off = int(cached_ev.get("utc_offset_seconds") or 0)
                lo = float(cached_br["lo"]) if cached_br.get("lo") is not None else -9999.0
                hi = float(cached_br["hi"]) if cached_br.get("hi") is not None else 9999.0

                # Tarik METAR TERBARU khusus 1 bandara ICAO ini (< 0.5 detik)
                fresh_metar = wb.refresh_single_icao_metar_summary(
                    icao=icao,
                    target_date=target_date,
                    unit=unit,
                    utc_offset_sec=utc_off,
                )
                obs_max_r = (fresh_metar or {}).get("metar_obs_max_rounded")
                if obs_max_r is None:
                    obs_max_r = cached_ev.get("metar_obs_max_rounded")
                obs_min_r = (fresh_metar or {}).get("metar_obs_min_rounded")
                if obs_min_r is None:
                    obs_min_r = cached_ev.get("metar_obs_min_rounded")

                is_math_won = False
                if cached_pfx == "no":
                    is_math_won = (
                        (kind == "highest" and obs_max_r is not None and obs_max_r > hi)
                        or (kind == "lowest" and obs_min_r is not None and obs_min_r < lo)
                    )

                if is_math_won:
                    with self._lock:
                        self._watchdog_sl_audit_ts[aid] = now_ts
                        self._watchdog_sl_audit_bid[aid] = best_bid
                        self._watchdog_last_event = f"SL Dibatalkan (Math Lock Menang): {title[:34]}"
                    self._log(
                        "INFO",
                        f"[WATCHDOG 30d] Bid {title} turun ke ${best_bid:.3f}, tapi METAR terbaru {icao} konfirmasi LOCK MATEMATIS MENANG — tahan posisi (0 panggilan Gemini).",
                        category="WATCHDOG",
                        detail={"asset_id": aid, "icao": icao, "best_bid": best_bid, "obs_max_rounded": obs_max_r, "obs_min_rounded": obs_min_r},
                    )
                    continue

                weather_live = {
                    "icao": icao,
                    "kind": kind,
                    "unit": unit,
                    "bracket_label": cached_br.get("label"),
                    "bracket_lo": lo,
                    "bracket_hi": hi,
                    "local_now": (fresh_metar or {}).get("local_now") or cached_ev.get("local_now"),
                    "sunset_local": cached_ev.get("sunset_local"),
                    "is_after_sunset": bool(cached_ev.get("is_after_sunset")),
                    "hours_remaining": cached_ev.get("hours_remaining"),
                    "metar_obs_max": (fresh_metar or {}).get("metar_obs_max") if fresh_metar else cached_ev.get("metar_obs_max"),
                    "metar_obs_min": (fresh_metar or {}).get("metar_obs_min") if fresh_metar else cached_ev.get("metar_obs_min"),
                    "metar_obs_max_rounded": obs_max_r,
                    "metar_obs_min_rounded": obs_min_r,
                    "latest_temp": (fresh_metar or {}).get("latest_temp") if fresh_metar else cached_ev.get("latest_temp"),
                    "metar_age_min": (fresh_metar or {}).get("metar_age_min") if fresh_metar else cached_ev.get("metar_age_min"),
                    "trend_3h": (fresh_metar or {}).get("trend_3h") if fresh_metar else cached_ev.get("trend_3h"),
                    "metar_raw_last3": (fresh_metar or {}).get("metar_raw_last3") if fresh_metar else cached_ev.get("metar_raw_last3"),
                    "fc_rem_max_worst": cached_ev.get("fc_rem_max_worst"),
                    "fc_rem_min_worst": cached_ev.get("fc_rem_min_worst"),
                    "model_spread_c": cached_ev.get("model_spread_c"),
                    "cloud_rem_min_pct": cached_ev.get("cloud_rem_min_pct"),
                    "cloud_rem_max_pct": cached_ev.get("cloud_rem_max_pct"),
                    "wind_dir_rem_shift_deg": cached_ev.get("wind_dir_rem_shift_deg"),
                    "pressure_change_rem_hpa": cached_ev.get("pressure_change_rem_hpa"),
                    "fresh_metar_fetched": bool(fresh_metar),
                }
                prof_cap_pct = round(((best_bid - avg_px) / max(0.001, 1.0 - avg_px)) * 100.0, 1) if avg_px < 0.999 else 0.0
                pos_enriched = {
                    "asset_id": aid,
                    "title": title,
                    "outcome": outcome,
                    "url": p.get("url") or "",
                    "icao": icao,
                    "kind": kind,
                    "local_hour": float(cached_ev.get("local_hour") or 0.0),
                    "is_after_sunset": bool(cached_ev.get("is_after_sunset")),
                    "is_math_lock_won": False,
                    "current_size": round(cur_size, 4),
                    "avg_price": round(avg_px, 4),
                    "current_price": round(best_bid, 4),
                    "best_bid": round(best_bid, 4),
                    "best_ask": round(best_ask, 4),
                    "bid_ask_spread": spread,
                    "bid_depth_5c_usd": bid_depth_5c,
                    "tick_size": tick_sz,
                    "neg_risk": neg_risk,
                    "cost_usd": round(cur_cost, 2),
                    "current_value_usd": round(cur_size * best_bid, 2),
                    "unrealized_pnl_usd": round((best_bid - avg_px) * cur_size, 4),
                    "profit_captured_pct": prof_cap_pct,
                    "weather_live": weather_live,
                }
                drop_reason = (
                    f"best_bid turun ke ${best_bid:.3f} (turun {drop_from_avg*100:.1f}¢ dari avg ${avg_px:.3f}, "
                    f"turun {drop_from_peak*100:.1f}¢ dari puncak ${peak_bid:.3f})"
                )
                acct_sum = {
                    "mode": "live",
                    "cash_balance_usd": pnl_sum.get("cash_balance_usd", 0.0),
                    "total_equity_usd": pnl_sum.get("total_equity_usd", self._effective_bankroll(refresh_live=False)),
                }

                self._log(
                    "WARN",
                    f"[WATCHDOG 30d ALERT] {title} ({outcome}) — {drop_reason}. Memicu Audit SL Darurat 1-kota ({icao})...",
                    category="WATCHDOG",
                    detail={"asset_id": aid, "icao": icao, "best_bid": best_bid, "avg_price": avg_px, "peak_bid": peak_bid, "fresh_metar": bool(fresh_metar)},
                )
                with self._lock:
                    self._watchdog_sl_audit_ts[aid] = now_ts
                    self._watchdog_sl_audit_bid[aid] = best_bid
                    self._watchdog_sl_audits += 1
                sl_audit_cnt += 1

                g_res = wb.call_gemini_emergency_sl_audit(
                    pos_enriched=pos_enriched,
                    account_summary=acct_sum,
                    model=model,
                    drop_reason=drop_reason,
                )
                if not g_res or g_res.get("error"):
                    self._log(
                        "ERROR",
                        f"[WATCHDOG 30d SL AUDIT GAGAL] {title}: {(g_res or {}).get('error', 'no response')}",
                        category="WATCHDOG",
                    )
                    continue

                verified_acts = g_res.get("position_actions") or []
                sl_act = next((a for a in verified_acts if str(a.get("action") or "").upper() == "STOP_LOSS"), None)
                if sl_act is not None:
                    with self._lock:
                        still_ok = (
                            self.config.get("mode") == "live"
                            and self.config.get("auto_enabled")
                            and self.config.get("auto_manage_positions", True)
                            and not self.config.get("kill_switch")
                        )
                    if not still_ok:
                        break
                    ok_sl, msg_sl, _ = self.execute_position_action(sl_act, source="watchdog")
                    if ok_sl:
                        sl_exec_cnt += 1
                        with self._lock:
                            self._watchdog_sl_execs += 1
                            self._watchdog_last_event = f"SL Darurat {title[:34]} @ ${sl_act.get('target_price', best_bid):.3f}"
                        self._log(
                            "ORDER",
                            f"[WATCHDOG 30d STOP LOSS DIEKSEKUSI] {title} ({outcome}): {msg_sl} | Alasan: {sl_act.get('reasoning_id', '-')}",
                            category="WATCHDOG",
                            detail={"action": sl_act, "model_used": g_res.get("model_used")},
                        )
                    else:
                        self._log(
                            "WARN",
                            f"[WATCHDOG 30d SL GAGAL EKSEKUSI] {title}: {msg_sl}",
                            category="WATCHDOG",
                            detail={"action": sl_act, "reason": msg_sl},
                        )
                else:
                    hold_rec = verified_acts[0] if verified_acts else {}
                    hold_reason = hold_rec.get("reasoning_id") or g_res.get("summary_id") or "Cuaca METAR masih aman."
                    with self._lock:
                        self._watchdog_last_event = f"Audit SL -> HOLD: {title[:36]}"
                    self._log(
                        "DECISION",
                        f"[WATCHDOG 30d AUDIT SL -> HOLD] {title} ({outcome}, bid ${best_bid:.3f}): {hold_reason}",
                        category="WATCHDOG",
                        detail={"asset_id": aid, "model_used": g_res.get("model_used"), "best_bid": best_bid, "reasoning_id": hold_reason},
                    )

            return {
                "ok": True,
                "monitored": len(monitored),
                "tp_executed": tp_exec_cnt,
                "sl_audits": sl_audit_cnt,
                "sl_executed": sl_exec_cnt,
            }
        finally:
            self._watchdog_lock.release()

    def _effective_bankroll(self, refresh_live: bool = False) -> float:
        """
        Dasar modal (%) untuk sizing posisi & cap per posisi/kota — berbasis **TOTAL PORTOFOLIO** (bukan hanya saldo tersedia):
          - Auto-Compounding ON (default): mengikuti 100% Total Portofolio Live (pUSD kas + nilai pasar posisi aktif;
            catatan: di Polymarket CLOB open order BUY belum memotong pUSD on-chain sehingga tidak dihitung ganda)
            atau Total Portofolio Paper (saldo paper + eksposur aktif), sehingga saat menang ($100 -> $120 -> $200)
            ukuran posisi otomatis membesar proporsional (dan mengecil otomatis jika rugi).
          - Auto-Compounding OFF: dibatasi plafon tetap `capital_usd` (`min(capital_usd, total_portofolio)`).
        """
        cfg_cap = max(10.0, float(self.config.get("capital_usd") or 100.0))
        auto_comp = bool(self.config.get("auto_compounding", True))

        if self.config.get("mode") == "live" and self.live_client.connected:
            if refresh_live:
                self.live_client.refresh_balance()
            bal = self.live_client.usdc_balance
            if bal is not None:
                port = getattr(self, "_portfolio_cache", None) or {}
                pnl_s = port.get("pnl_summary") or {}
                pos_val = float(pnl_s.get("active_value_usd") or 0.0)
                if pos_val <= 0.0 and self.live_client.portfolio_value:
                    pos_val = float(self.live_client.portfolio_value or 0.0)
                if pos_val <= 0.0:
                    # Fallback ke modal posisi aktif saja (JANGAN tambah open order BUY karena di Polymarket pUSD belum terpotong!)
                    pos_val = float(pnl_s.get("active_cost_usd") or 0.0)
                live_equity = round(max(0.0, float(bal) + max(0.0, pos_val)), 2)
                if live_equity >= 10.0:
                    return live_equity if auto_comp else round(min(cfg_cap, live_equity), 2)
            return cfg_cap

        paper_equity = round(max(0.0, float(self.paper_balance_usd) + self._current_open_exposure_usd()), 2)
        if auto_comp:
            return max(10.0, paper_equity)
        return round(min(cfg_cap, max(10.0, paper_equity)), 2)

    def _current_open_exposure_usd(self) -> float:
        mode = self.config.get("mode", "paper")
        today = _today_utc()
        local_total = 0.0
        with self._lock:
            for o in self.open_orders:
                if o.get("mode") == mode and o.get("status") == "OPEN":
                    act_u = str(o.get("action") or "").upper()
                    if not act_u.startswith("SELL"):
                        local_total += float(o.get("cost_usd") or 0.0)
            for t in self.trade_history:
                if t.get("mode") == mode and t.get("day_utc") == today and t.get("status") == "FILLED":
                    act_u = str(t.get("action") or "").upper()
                    if act_u.startswith("SELL"):
                        local_total -= float(t.get("cost_usd") or 0.0)
                    else:
                        local_total += float(t.get("cost_usd") or 0.0)
        local_total = max(0.0, local_total)
        if mode == "live":
            port = getattr(self, "_portfolio_cache", None) or {}
            live_active_cost = float((port.get("pnl_summary") or {}).get("active_cost_usd") or 0.0)
            live_open_buy = sum(
                float(o.get("remaining_usd") or 0.0)
                for o in (port.get("clob_open_orders") or [])
                if str(o.get("side") or "").upper() == "BUY"
            )
            return round(max(local_total, live_active_cost + live_open_buy), 2)
        return round(local_total, 2)

    def _today_trade_count(self) -> int:
        mode = self.config.get("mode", "paper")
        today = _today_utc()
        if mode == "live":
            port = getattr(self, "_portfolio_cache", None)
            if isinstance(port, dict) and port.get("connected"):
                return sum(
                    1 for a in (port.get("activities") or [])
                    if str(a.get("type") or "").upper() == "TRADE"
                    and str(a.get("side") or "").upper() == "BUY"
                    and str(a.get("ts_utc") or "").startswith(today)
                )
        with self._lock:
            return sum(
                1 for t in self.trade_history
                if t.get("mode") == mode
                and t.get("day_utc") == today
                and t.get("status") in ("FILLED", "OPEN")
                and not str(t.get("action") or "").upper().startswith("SELL")
            )

    def _is_already_bought(self, order_key: str, token_id: str) -> bool:
        today = _today_utc()
        mode = self.config.get("mode", "paper")
        with self._lock:
            if order_key and order_key in self.purchased_keys_by_day.get(today, []):
                return True
            if token_id and token_id in self.purchased_tokens_by_day.get(today, []):
                return True
            for o in self.open_orders:
                if o.get("status") == "OPEN" and (
                    (order_key and o.get("order_key") == order_key)
                    or (token_id and o.get("token_id") == token_id)
                ):
                    return True
            if mode == "live" and token_id:
                port = getattr(self, "_portfolio_cache", None) or {}
                for co in (port.get("clob_open_orders") or []):
                    if (
                        str(co.get("side") or "").upper() == "BUY"
                        and str(co.get("status") or "LIVE").upper() in ("LIVE", "OPEN", "ACTIVE", "")
                        and str(co.get("asset_id") or co.get("token_id") or "") == token_id
                    ):
                        return True
        return False

    def _mark_bought(self, order_key: str, token_id: str) -> None:
        today = _today_utc()
        with self._lock:
            keys = set(self.purchased_keys_by_day.get(today, []))
            if order_key:
                keys.add(order_key)
            self.purchased_keys_by_day[today] = sorted(keys)

            toks = set(self.purchased_tokens_by_day.get(today, []))
            if token_id:
                toks.add(token_id)
            self.purchased_tokens_by_day[today] = sorted(toks)

    def _reconcile_open_orders(
        self,
        live_books_by_token: Dict[str, float],
        live_bids_by_token: Optional[Dict[str, float]] = None,
        requote_allowed_tokens: Optional[Set[str]] = None,
    ) -> None:
        """
        Cek status open orders:
        - Order terisi (FILLED) -> catat di trade_history & tandai purchased.
        - Khusus Maker Sniper 0% Fee: TTL 45 menit (2700s) + AUTO RE-QUOTE jika bid kita tersalip bid lebih tinggi
          DAN token tersebut ada di `requote_allowed_tokens` (`top_picks` siklus ini) agar dijamin langsung antre ulang!
        - Order Limit Instant menggantung -> auto-cancel 15 menit (900s).
        """
        now = time.time()
        ttl = max(120, int(self.config.get("order_ttl_sec") or 900))
        sniper_ttl = max(ttl, int(self.config.get("maker_sniper_ttl_sec") or 2700))
        mode = self.config.get("mode", "paper")
        bids_map = live_bids_by_token or {}

        live_open_ids: Optional[Set[str]] = None
        clob_open: List[Dict[str, Any]] = []
        canceled_clob_any = False
        if mode == "live" and self.live_client.connected:
            try:
                clob_open = self.live_client.get_open_orders()
                live_open_ids = {
                    str(o.get("id") or o.get("orderID") or "")
                    for o in clob_open
                    if str(o.get("status") or "LIVE").upper() in ("LIVE", "OPEN", "ACTIVE", "")
                }
            except Exception:
                live_open_ids = None

        changed = False
        handled_live_ids: Set[str] = set()
        with self._lock:
            still_open: List[Dict[str, Any]] = []
            for o in self.open_orders:
                if o.get("status") != "OPEN":
                    continue
                oid = str(o.get("order_id") or "")
                omode = o.get("mode", "paper")
                age = now - float(o.get("created_ts") or now)
                is_sniper = (o.get("order_style") == "maker_sniper")
                order_ttl = sniper_ttl if is_sniper else ttl
                tid = str(o.get("token_id") or "")
                old_px = float(o.get("price") or 0.0)
                mkt_bid = float(bids_map.get(tid) or 0.0)
                mkt_ask = float(live_books_by_token.get(tid) or 0.0)

                # Cek Auto Re-Quote untuk Maker Sniper HANYA jika token ada di top_picks siklus ini (mencegah batal sia-sia!)
                should_requote = False
                if (
                    is_sniper
                    and age >= 90
                    and requote_allowed_tokens is not None
                    and tid in requote_allowed_tokens
                    and mkt_bid > (old_px + 0.0005)
                ):
                    tick = float(o.get("tick_size") or 0.01)
                    cand_px = round_to_tick(mkt_bid + tick, tick)
                    wprob = float(o.get("win_probability_pct") or 98.0)
                    if (
                        cand_px <= 0.965
                        and (mkt_ask <= 0.0 or cand_px < mkt_ask)
                        and (wprob - cand_px * 100.0) >= 1.5
                    ):
                        should_requote = True

                if omode == "live":
                    handled_live_ids.add(oid)
                    if live_open_ids is not None and oid and oid not in live_open_ids:
                        o["status"] = "FILLED"
                        o["filled_at_wib"] = _wib_now_str()
                        self._mark_bought(str(o.get("order_key") or ""), tid)
                        self.trade_history.insert(0, dict(o))
                        self._log("INFO", f"[LIVE TERISI] {o['event_title']} | {o['bracket']} {o['action']} @ ${old_px:.3f} (${o['cost_usd']:.2f})", category="ORDER")
                        changed = True
                        continue
                    if should_requote:
                        ok, msg = self.live_client.cancel_order(oid)
                        if ok:
                            canceled_clob_any = True
                            o["status"] = "CANCELED_REQUOTE"
                            o["canceled_at_wib"] = _wib_now_str()
                            self.trade_history.insert(0, dict(o))
                            self._log(
                                "INFO",
                                f"[LIVE MAKER SNIPER RE-QUOTE] {o['event_title']} ({o['bracket']}): Bid ${old_px:.3f} tersalip bid pasar ${mkt_bid:.3f} — batal agar langsung antre ulang di atasnya.",
                                category="ORDER",
                            )
                            changed = True
                            continue
                    if age >= order_ttl:
                        ok, msg = self.live_client.cancel_order(oid)
                        if ok:
                            canceled_clob_any = True
                        o["status"] = "CANCELED_TTL"
                        o["canceled_at_wib"] = _wib_now_str()
                        self.trade_history.insert(0, dict(o))
                        self._log("WARN", f"[LIVE AUTO-CANCEL {int(order_ttl/60)}m] {o['event_title']} ({o['bracket']}): {msg}", category="ORDER")
                        changed = True
                        continue
                    still_open.append(o)
                else:
                    # Mode PAPER: cek apakah best_ask pasar menyentuh harga limit Maker kita
                    if mkt_ask > 0 and mkt_ask <= old_px:
                        o["status"] = "FILLED"
                        o["filled_at_wib"] = _wib_now_str()
                        self._mark_bought(str(o.get("order_key") or ""), tid)
                        self.trade_history.insert(0, dict(o))
                        self._log("INFO", f"[PAPER MAKER TERISI] {o['event_title']} | {o['bracket']} {o['action']} @ ${old_px:.3f} (${o['cost_usd']:.2f})", category="ORDER")
                        changed = True
                        continue
                    if should_requote:
                        self.paper_balance_usd = round(self.paper_balance_usd + float(o.get("cost_usd") or 0.0), 4)
                        o["status"] = "CANCELED_REQUOTE"
                        o["canceled_at_wib"] = _wib_now_str()
                        self.trade_history.insert(0, dict(o))
                        self._log(
                            "INFO",
                            f"[PAPER MAKER SNIPER RE-QUOTE] {o['event_title']} ({o['bracket']}): Bid ${old_px:.3f} tersalip bid pasar ${mkt_bid:.3f} — batal & siap antre ulang.",
                            category="ORDER",
                        )
                        changed = True
                        continue
                    if age >= order_ttl:
                        # Kembalikan saldo paper yang tertahan
                        self.paper_balance_usd = round(self.paper_balance_usd + float(o.get("cost_usd") or 0.0), 4)
                        o["status"] = "CANCELED_TTL"
                        o["canceled_at_wib"] = _wib_now_str()
                        self.trade_history.insert(0, dict(o))
                        self._log("WARN", f"[PAPER AUTO-CANCEL {int(order_ttl/60)}m] {o['event_title']} ({o['bracket']}) tidak terisi — dana ${o['cost_usd']:.2f} dikembalikan.", category="ORDER")
                        changed = True
                        continue
                    still_open.append(o)

            self.open_orders = still_open
            self.trade_history = self.trade_history[:300]

        # Sapu bersih order BUY menggantung langsung di Polymarket CLOB (>= sniper_ttl 45m) yang belum tercatat lokal
        if mode == "live" and self.live_client.connected and clob_open:
            for co in clob_open:
                coid = str(co.get("order_id") or co.get("id") or "")
                if not coid or coid in handled_live_ids:
                    continue
                if str(co.get("side") or "").upper() != "BUY":
                    continue
                c_ts = float(co.get("created_ts") or 0.0)
                if c_ts > 0 and (now - c_ts) >= sniper_ttl:
                    age_min = int((now - c_ts) / 60.0)
                    ok_c, msg_c = self.live_client.cancel_order(coid)
                    if ok_c:
                        canceled_clob_any = True
                        changed = True
                    self._log(
                        "WARN" if ok_c else "ERROR",
                        f"[LIVE CLOB AUTO-CANCEL {age_min}m] Order BUY menggantung (${co.get('remaining_usd', 0):.2f} @ ${co.get('price', 0):.3f}, {co.get('outcome', '-')}) dibatalkan agar dana bebas: {msg_c}",
                        category="ORDER",
                        detail={"order_id": coid, "remaining_usd": co.get("remaining_usd"), "price": co.get("price"), "age_min": age_min},
                    )

        if canceled_clob_any and self.live_client.connected:
            self.live_client.refresh_balance()
            self.get_portfolio(force=True)

        if changed:
            self._save_state()

    def _current_city_exposure_usd(self, event_title: str, slug: str = "", url: str = "") -> float:
        """Hitung total modal aktif (posisi LIVE + open order BUY) yang sudah terpasang di 1 kota."""
        mode = self.config.get("mode", "paper")
        t_norm = (event_title or "").strip().lower()
        s_norm = (slug or "").strip().lower()
        u_norm = (url or "").strip().lower()
        total = 0.0
        with self._lock:
            for o in self.open_orders:
                if o.get("status") != "OPEN" or o.get("mode", "paper") != mode:
                    continue
                if str(o.get("action") or "").upper().startswith("SELL"):
                    continue
                ot = str(o.get("event_title") or "").strip().lower()
                ou = str(o.get("url") or "").strip().lower()
                ok_slug = str(o.get("order_key") or "").split("|")[0].strip().lower()
                if (t_norm and ot == t_norm) or (s_norm and ok_slug == s_norm) or (u_norm and ou == u_norm):
                    total += float(o.get("cost_usd") or 0.0)
            if mode == "live":
                port = getattr(self, "_portfolio_cache", None)
                if isinstance(port, dict):
                    for ap in (port.get("active_positions") or []):
                        if bool(ap.get("redeemable")):
                            continue
                        apt = str(ap.get("title") or "").strip().lower()
                        apu = str(ap.get("url") or "").strip().lower()
                        if (t_norm and apt == t_norm) or (u_norm and apu == u_norm) or (s_norm and s_norm in apu):
                            total += float(ap.get("cost_usd") or 0.0)
        return round(total, 2)

    def execute_pick(self, pick: Dict[str, Any], source: str = "auto") -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """
        Eksekusi 1 rekomendasi yang sudah lolos 8-Gate Firewall (baik auto 24/7 maupun klik manual dari web).
        Mendukung Limit Instant, Maker Post-Only, Maker Sniper 0% Fee, dan Multi-Bracket Ladder City Cap.
        """
        with self._lock:
            if self.config.get("kill_switch"):
                return False, "Kill Switch sedang AKTIF. Nonaktifkan Kill Switch dulu untuk transaksi.", None

            mode = self.config.get("mode", "paper")
            post_only_forced = bool(pick.get("post_only_forced")) or (str(pick.get("execution_mode") or "") == "maker_sniper")
            order_style = "maker_sniper" if post_only_forced else self.config.get("order_style", "limit_instant")
            max_exp_pct = float(self.config.get("max_exposure_pct") or 80.0)
            max_daily = int(self.config.get("max_daily_trades") or 0)

            token_id = str(pick.get("token_id") or "").strip()
            ev_slug = str(pick.get("slug") or "")
            order_key = str(pick.get("order_key") or f"{ev_slug}|{pick.get('target_date')}|{pick.get('bracket')}|{pick.get('action')}")
            event_title = str(pick.get("event_title") or "Unknown Event")
            bracket = str(pick.get("bracket") or "")
            action = str(pick.get("action") or "BUY YES")
            neg_risk = bool(pick.get("neg_risk", True))
            tick_size = float(pick.get("tick_size") or 0.01)
            min_order_size = max(5.0, float(pick.get("min_order_size") or 5.0))
            max_limit = float(pick.get("max_limit_price") or 0.0)
            best_ask = float(pick.get("best_ask") or pick.get("vwap_price") or 0.0)
            vwap_price = float(pick.get("vwap_price") or best_ask)
            rec_usd = float(pick.get("recommended_buy_usd") or 0.0)
            win_prob = float(pick.get("win_probability_pct") or 0.0)

            rp = wb.get_risk_profile(self.config.get("risk_profile", "strict"))
            min_prob_req = float(rp["min_win_prob_pct"])
            if not token_id:
                return False, "Token ID CLOB tidak tersedia untuk market ini.", None
            if post_only_forced:
                if max_limit < 0.50 or max_limit > 0.965 or (best_ask > 0 and max_limit >= best_ask):
                    return False, f"Harga Maker Sniper tidak aman (maker ${max_limit:.3f}, ask ${best_ask:.3f}).", None
                # Batas keamanan soft 10 antrian pasif bersamaan; pembatasan utama berbasis 80% kas bebas (di bawah)
                open_snipers = sum(
                    1 for o in self.open_orders
                    if o.get("status") == "OPEN" and o.get("mode", "paper") == mode and o.get("order_style") == "maker_sniper"
                )
                if source != "manual" and open_snipers >= 10:
                    return False, "Batas pengaman 10 antrian pasif Maker Sniper bersamaan tercapai.", None
            else:
                if max_limit <= 0.05 or max_limit > 0.985 or best_ask <= 0.05 or best_ask > 0.985:
                    return False, f"Harga tidak aman (best_ask ${best_ask:.3f}, max_limit ${max_limit:.3f}).", None
            if win_prob < min_prob_req:
                return False, f"Probabilitas {win_prob:.1f}% di bawah ambang {rp['label']} ({min_prob_req:.1f}%).", None

            # Cek Anti-Double-Buy
            if self._is_already_bought(order_key, token_id):
                return False, f"Anti-Double-Buy: '{bracket}' di event ini sudah dibeli/open hari ini.", None

            # Cek Max Daily Trades (0 = Tanpa Batas / Unlimited)
            if max_daily > 0 and self._today_trade_count() >= max_daily:
                return False, f"Batas maksimum transaksi harian tercapai ({max_daily} transaksi/hari).", None

            # Cek Saldo & Global Exposure Cap (mengikuti Auto-Compounding Ekuitas)
            if mode == "live":
                if not self.live_client.connected:
                    ok_c, msg_c = self.live_client.connect()
                    if not ok_c:
                        return False, f"Wallet LIVE belum terhubung: {msg_c}", None
                if self.geoblock.get("blocked"):
                    return False, f"Geo-blocked oleh Polymarket ({self.geoblock.get('country')}).", None
                self.live_client.refresh_balance()
                avail_bal = float(self.live_client.usdc_balance or 0.0)
            else:
                avail_bal = float(self.paper_balance_usd)
            bankroll_base = self._effective_bankroll(refresh_live=False)
            max_pos_pct = wb.clamp_max_position_pct(self.config.get("max_position_pct", 10.0))
            pos_cap_frac = max_pos_pct / 100.0
            max_pos_usd = round(bankroll_base * pos_cap_frac, 2)

            # Cek Multi-Bracket Ladder City Exposure Cap real-time (proporsional terhadap cap per posisi & profil)
            lock_tag = str(pick.get("lock_verified") or "")
            is_pre_sunset = (lock_tag == "LATE_AFTERNOON_COOLING_LOCK")
            raw_city_cap = float(rp["city_cap_pre_pct"] if is_pre_sunset else rp["city_cap_high_pct"])
            city_cap_pct = min(raw_city_cap, pos_cap_frac * (1.5 if is_pre_sunset else 2.0))
            city_cap_usd = round(bankroll_base * city_cap_pct, 2)
            city_used_usd = self._current_city_exposure_usd(event_title, slug=ev_slug, url=str(pick.get("url") or ""))
            rem_city_usd = max(0.0, round(city_cap_usd - city_used_usd, 2))
            if rem_city_usd < 5.0:
                return (
                    False,
                    f"Batas kumulatif kota ({int(round(city_cap_pct*100))}% portofolio = ${city_cap_usd:.2f}, terpakai ${city_used_usd:.2f}) sudah penuh.",
                    None,
                )

            current_exp = self._current_open_exposure_usd()
            max_exp_usd = round(bankroll_base * (max_exp_pct / 100.0), 2)
            rem_exp_usd = max(0.0, round(max_exp_usd - current_exp, 2))

            # Kuota kas Maker Sniper berbasis 80% kas bebas (sisakan 20% untuk Taker instan, cegah 'not enough balance' di CLOB)
            open_sniper_usd = round(
                sum(
                    float(o.get("cost_usd") or 0.0)
                    for o in self.open_orders
                    if o.get("status") == "OPEN"
                    and o.get("mode", "paper") == mode
                    and o.get("order_style") == "maker_sniper"
                ),
                2,
            )
            open_other_buy_usd = round(
                sum(
                    float(o.get("cost_usd") or 0.0)
                    for o in self.open_orders
                    if o.get("status") == "OPEN"
                    and o.get("mode", "paper") == mode
                    and o.get("order_style") != "maker_sniper"
                    and not str(o.get("action") or "").upper().startswith("SELL")
                ),
                2,
            )
            if mode == "live":
                free_clob_cash = max(0.0, round(avail_bal - open_sniper_usd - open_other_buy_usd, 2))
                sniper_pool_base = max(0.0, round(avail_bal - open_other_buy_usd, 2))
            else:
                free_clob_cash = avail_bal
                sniper_pool_base = round(avail_bal + open_sniper_usd, 2)

            sniper_cap_usd = round(sniper_pool_base * 0.80, 2)
            rem_sniper_usd = max(0.0, round(sniper_cap_usd - open_sniper_usd, 2))
            if post_only_forced and source != "manual":
                if rem_sniper_usd < 5.0:
                    return (
                        False,
                        f"Kuota kas antrian pasif Maker Sniper penuh (80% kas = ${sniper_cap_usd:.2f}, terpakai ${open_sniper_usd:.2f}; 20% disisakan untuk Taker instan).",
                        None,
                    )
                buy_usd = min(rec_usd, max_pos_usd, free_clob_cash, rem_exp_usd, rem_city_usd, rem_sniper_usd)
            else:
                buy_usd = min(rec_usd, max_pos_usd, free_clob_cash, rem_exp_usd, rem_city_usd)
            if buy_usd < 5.0:
                return (
                    False,
                    f"Dana/kuota eksposur tidak cukup (tersisa ${buy_usd:.2f}; kas bebas ${free_clob_cash:.2f}, eksposur ${current_exp:.2f}/${max_exp_usd:.2f}).",
                    None,
                )

            # Tentukan harga & gaya order
            post_only = post_only_forced or (order_style == "maker_post_only")
            if post_only:
                if best_ask > 0:
                    raw_price = min(max_limit, max(0.05, best_ask - tick_size))
                else:
                    raw_price = max_limit
                exec_price = round_to_tick(raw_price, tick_size)
                if best_ask > 0 and exec_price >= best_ask:
                    exec_price = round_to_tick(max(0.05, best_ask - tick_size), tick_size)
            else:
                raw_price = min(max_limit, 0.985, max(best_ask, vwap_price))
                exec_price = round_to_tick(raw_price, tick_size)

            shares = math.floor((buy_usd / exec_price) * 100.0) / 100.0
            if shares < min_order_size:
                needed_usd = round(min_order_size * exec_price, 2)
                max_bump = min(free_clob_cash, rem_exp_usd, rem_city_usd, float(pick.get("alloc_cap_usd") or rec_usd))
                if post_only_forced and source != "manual":
                    max_bump = min(max_bump, rem_sniper_usd)
                if needed_usd <= max_bump:
                    shares = round(min_order_size, 2)
                    buy_usd = needed_usd
                else:
                    return False, f"Ukuran {shares:.2f} shares < minimum Polymarket ({min_order_size:.0f} shares).", None

            actual_cost = round(shares * exec_price, 2)
            est_profit = round(shares * (1.0 - exec_price), 2)

            if mode == "live":
                try:
                    resp = self.live_client.place_buy_order(
                        token_id=token_id,
                        price=exec_price,
                        size=shares,
                        neg_risk=neg_risk,
                        post_only=post_only,
                    )
                    oid = resp["order_id"]
                    clob_status = resp.get("status", "OPEN")
                    is_filled_now = clob_status in ("MATCHED", "FILLED")
                except Exception as exc:
                    self._log("ERROR", f"[LIVE GAGAL] {event_title} ({bracket} {action}): {exc}")
                    return False, f"Gagal kirim order ke Polymarket CLOB: {exc}", None
            else:
                oid = f"paper-{int(time.time() * 1000)}"
                # Di PAPER mode: limit_instant dianggap langsung terisi pada VWAP/exec_price; maker masuk antrian OPEN
                is_filled_now = not post_only
                self.paper_balance_usd = round(max(0.0, self.paper_balance_usd - actual_cost), 4)

            order_rec: Dict[str, Any] = {
                "order_id": oid,
                "mode": mode,
                "source": source,
                "order_style": order_style,
                "post_only": post_only,
                "day_utc": _today_utc(),
                "created_ts": time.time(),
                "created_at_wib": _wib_now_str(),
                "event_title": event_title,
                "url": pick.get("url") or "",
                "icao": pick.get("icao") or "",
                "bracket": bracket,
                "action": action,
                "token_id": token_id,
                "order_key": order_key,
                "lock_verified": lock_tag,
                "win_probability_pct": win_prob,
                "price": exec_price,
                "tick_size": tick_size,
                "shares": shares,
                "cost_usd": actual_cost,
                "est_profit_usd": est_profit,
                "status": "FILLED" if is_filled_now else "OPEN",
            }

            if is_filled_now:
                self._mark_bought(order_key, token_id)
                order_rec["filled_at_wib"] = _wib_now_str()
                self.trade_history.insert(0, order_rec)
                self.trade_history = self.trade_history[:300]
            else:
                # Saat OPEN, anti-double-buy dilindungi oleh self.open_orders; jika batal TTL 15m tanpa terisi, bracket tidak terkunci permanen!
                self.open_orders.insert(0, order_rec)

            style_lbl = "MAKER SNIPER 0% FEE" if post_only_forced else ("MAKER 0% FEE" if post_only else "LIMIT INSTANT")
            state_lbl = "TERISI" if is_filled_now else "OPEN ANTRIAN"
            msg = (
                f"[{mode.upper()} {source.upper()} · {style_lbl} · {state_lbl}] "
                f"{event_title} | {bracket} ({action}) | {shares:.2f} sh @ ${exec_price:.3f} "
                f"(Modal ${actual_cost:.2f}, Est. Profit +${est_profit:.2f})"
            )
            self._log(
                "ORDER",
                msg,
                category="ORDER",
                detail={
                    "order_id": oid,
                    "mode": mode,
                    "source": source,
                    "order_style": order_style,
                    "post_only": post_only,
                    "event_title": event_title,
                    "bracket": bracket,
                    "action": action,
                    "price": exec_price,
                    "shares": shares,
                    "cost_usd": actual_cost,
                    "est_profit_usd": est_profit,
                    "status": order_rec["status"],
                },
            )
            if mode == "live":
                self.live_client.refresh_balance()
            self._save_state()
            return True, msg, order_rec

    def build_portfolio_context_for_gemini(
        self,
        dataset: Dict[str, Any],
        force_audit: bool = False,
    ) -> Dict[str, Any]:
        """
        Kumpulkan posisi aktif + open orders + PnL dari akun Polymarket dan perkaya tiap posisi
        dengan telemetri cuaca live (METAR terbaru, ECMWF/GFS, sunset, orderbook Bid/Ask) agar
        Gemini 4 Carbon bisa memutuskan HOLD / TAKE_PROFIT / STOP_LOSS / ADD_POSITION secara objektif.
        """
        port = self.get_portfolio(force=True)
        pnl = port.get("pnl_summary") or {}
        raw_positions = list(port.get("active_positions") or [])
        open_orders = list(port.get("combined_open_orders") or [])

        # Index event & bracket dari dataset live berdasarkan token_id
        ev_by_token: Dict[str, Tuple[Dict[str, Any], Dict[str, Any], str]] = {}
        for ev in (dataset.get("events") or []):
            for b in (ev.get("brackets") or []):
                if b.get("yes_token_id"):
                    ev_by_token[str(b["yes_token_id"])] = (ev, b, "yes")
                if b.get("no_token_id"):
                    ev_by_token[str(b["no_token_id"])] = (ev, b, "no")

        # Tarik orderbook CLOB langsung untuk posisi aktif yang belum tercakup di dataset
        missing_aids = [str(p["asset_id"]) for p in raw_positions if p.get("asset_id") and str(p["asset_id"]) not in ev_by_token]
        extra_books = wb.fetch_clob_books(missing_aids) if missing_aids else {}

        enriched_positions: List[Dict[str, Any]] = []
        price_moved = False
        now_ts = time.time()
        new_prices: Dict[str, float] = {}

        for p in raw_positions:
            aid = str(p.get("asset_id") or "")
            avg_px = float(p.get("avg_price") or 0.0)
            cur_px = float(p.get("current_price") or 0.0)
            best_bid = cur_px
            best_ask = cur_px
            spread = 0.0
            bid_depth_5c = 0.0
            ask_safe_liq = 0.0
            ask_safe_limit = min(0.985, cur_px + 0.02)
            tick_sz = 0.01
            neg_risk = True
            weather_info: Dict[str, Any] = {}
            is_math_won = False
            is_after_ss = False
            kind = "highest"
            local_hr = 0.0
            icao = "-"

            if aid in ev_by_token:
                ev, b, pfx = ev_by_token[aid]
                best_bid = float(b.get(f"{pfx}_best_bid") or cur_px)
                best_ask = float(b.get(f"{pfx}_ask") or cur_px)
                spread = float(b.get(f"{pfx}_spread") if b.get(f"{pfx}_spread") is not None else max(0.0, best_ask - best_bid))
                bid_depth_5c = float(b.get(f"{pfx}_bid_depth_5c_usd") or 0.0)
                ask_safe_liq = float(b.get(f"{pfx}_safe_liq_usd") or 0.0)
                ask_safe_limit = float(b.get(f"{pfx}_safe_limit") or min(0.985, best_ask + 0.02))
                tick_sz = float(b.get("tick_size") or 0.01)
                neg_risk = bool(b.get("neg_risk", True))
                kind = str(ev.get("kind") or "highest")
                is_after_ss = bool(ev.get("is_after_sunset"))
                local_hr = float(ev.get("local_hour") or 0.0)
                icao = str(ev.get("icao") or "-")

                lo = float(b["lo"]) if b.get("lo") is not None else -9999.0
                hi = float(b["hi"]) if b.get("hi") is not None else 9999.0
                obs_max_r = ev.get("metar_obs_max_rounded")
                obs_min_r = ev.get("metar_obs_min_rounded")
                if pfx == "no":
                    is_math_won = (
                        (kind == "highest" and obs_max_r is not None and obs_max_r > hi)
                        or (kind == "lowest" and obs_min_r is not None and obs_min_r < lo)
                    )
                weather_info = {
                    "icao": icao,
                    "kind": kind,
                    "unit": ev.get("unit"),
                    "bracket_label": b.get("label"),
                    "local_now": ev.get("local_now"),
                    "sunset_local": ev.get("sunset_local"),
                    "is_after_sunset": is_after_ss,
                    "hours_remaining": ev.get("hours_remaining"),
                    "metar_obs_max": ev.get("metar_obs_max"),
                    "metar_obs_min": ev.get("metar_obs_min"),
                    "latest_temp": ev.get("latest_temp"),
                    "metar_age_min": ev.get("metar_age_min"),
                    "trend_3h": ev.get("trend_3h"),
                    "fc_rem_max_worst": ev.get("fc_rem_max_worst"),
                    "fc_rem_min_worst": ev.get("fc_rem_min_worst"),
                    "model_spread_c": ev.get("model_spread_c"),
                    "cloud_rem_min_pct": ev.get("cloud_rem_min_pct"),
                    "cloud_rem_max_pct": ev.get("cloud_rem_max_pct"),
                    "wind_dir_rem_shift_deg": ev.get("wind_dir_rem_shift_deg"),
                    "pressure_change_rem_hpa": ev.get("pressure_change_rem_hpa"),
                    "metar_raw_last3": ev.get("metar_raw_last3"),
                }
            elif aid in extra_books:
                bk = extra_books[aid]
                sim_bk = wb.simulate_buy_100(bk.get("asks") or [], {}, budget=float(self.config.get("capital_usd") or 100.0), bids_raw=bk.get("bids") or [])
                best_bid = float(sim_bk.get("best_bid") or cur_px)
                best_ask = float(sim_bk.get("best_ask") or cur_px)
                spread = float(sim_bk.get("bid_ask_spread") or 0.0)
                bid_depth_5c = float(sim_bk.get("bid_depth_5c_usd") or 0.0)
                ask_safe_liq = float(sim_bk.get("safe_total_liquidity_usd") or 0.0)
                ask_safe_limit = float(sim_bk.get("safe_limit_price") or min(0.985, best_ask + 0.02))

            smart_mode = bool(self.config.get("smart_gemini_trigger", False))
            move_thresh = 0.03 if smart_mode else 0.015
            prof_cap_pct = round(((best_bid - avg_px) / max(0.001, 1.0 - avg_px)) * 100.0, 1) if avg_px < 0.999 else 0.0
            prev_p = self._last_pos_prices.get(aid)
            if prev_p is None or abs(best_bid - prev_p) >= move_thresh or best_bid >= 0.985 or prof_cap_pct >= 75.0:
                price_moved = True
            new_prices[aid] = best_bid

            enriched_positions.append({
                "asset_id": aid,
                "title": p.get("title"),
                "outcome": p.get("outcome"),
                "status": p.get("status"),
                "redeemable": bool(p.get("redeemable")),
                "url": p.get("url"),
                "icao": icao,
                "kind": kind,
                "local_hour": local_hr,
                "is_after_sunset": is_after_ss,
                "is_math_lock_won": is_math_won,
                "current_size": p.get("current_size"),
                "avg_price": avg_px,
                "current_price": cur_px,
                "best_bid": round(best_bid, 4),
                "best_ask": round(best_ask, 4),
                "bid_ask_spread": round(spread, 4),
                "bid_depth_5c_usd": round(bid_depth_5c, 2),
                "ask_safe_liq_usd": round(ask_safe_liq, 2),
                "ask_safe_limit": round(ask_safe_limit, 4),
                "tick_size": tick_sz,
                "neg_risk": neg_risk,
                "cost_usd": p.get("cost_usd"),
                "current_value_usd": p.get("current_value_usd"),
                "unrealized_pnl_usd": p.get("unrealized_pnl_usd"),
                "percent_pnl": p.get("percent_pnl"),
                "profit_captured_pct": prof_cap_pct,
                "weather_live": weather_info,
            })

        # Smart Cost Saver untuk audit posisi: mode default >= 1.5¢ / 15m; mode Smart Pre-Trigger >= 3¢ / 30m (karena Watchdog 30d aktif)
        audit_period_sec = 1800.0 if bool(self.config.get("smart_gemini_trigger", False)) else 900.0
        should_audit = bool(enriched_positions) and (
            force_audit or price_moved or (now_ts - self._last_pos_audit_ts) >= audit_period_sec
        )
        if should_audit:
            self._last_pos_audit_ts = now_ts
            self._last_pos_prices = new_prices

        eff_cap = float(dataset.get("budget_usd") or self.config.get("capital_usd") or 100.0)
        return {
            "total_bankroll_usd": eff_cap,
            "should_audit_positions": should_audit,
            "account_summary": {
                "mode": self.config.get("mode", "paper"),
                "cash_balance_usd": pnl.get("cash_balance_usd", self.paper_balance_usd),
                "total_equity_usd": pnl.get("total_equity_usd", eff_cap),
                "unrealized_pnl_usd": pnl.get("unrealized_pnl_usd", 0.0),
                "realized_pnl_usd": pnl.get("realized_pnl_usd", 0.0),
                "cumulative_pnl_usd": pnl.get("cumulative_pnl_usd", 0.0),
                "current_exposure_usd": self._current_open_exposure_usd(),
                "max_exposure_pct": self.config.get("max_exposure_pct", 80.0),
            },
            "active_positions": enriched_positions,
            "open_orders": [
                {
                    "order_id": o.get("order_id") or o.get("id"),
                    "side": o.get("side") or o.get("action"),
                    "price": o.get("price"),
                    "remaining_usd": o.get("remaining_usd") or o.get("cost_usd"),
                    "created_at_wib": o.get("created_at_wib"),
                    "source": o.get("source"),
                }
                for o in open_orders
            ],
        }

    def execute_position_action(
        self,
        act_obj: Dict[str, Any],
        source: str = "auto",
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """
        Eksekusi keputusan Manajer Posisi Gemini yang sudah lolos Rem Besi:
          - TAKE_PROFIT  : jual sebagian/penuh untuk kunci profit & percepat putaran modal.
          - STOP_LOSS    : jual darurat 100% di bid agresif (melewati cooldown!) bila cuaca berbalik.
          - ADD_POSITION : tambah posisi (scale-in) hingga total kumulatif maks 50% per kota.
        """
        with self._lock:
            if self.config.get("kill_switch"):
                return False, "Kill Switch sedang AKTIF. Nonaktifkan dulu untuk eksekusi posisi.", None

            act = str(act_obj.get("action") or "HOLD").upper()
            aid = str(act_obj.get("asset_id") or "").strip()
            title = str(act_obj.get("title") or "Unknown Position")
            outcome = str(act_obj.get("outcome") or "-")
            mode = self.config.get("mode", "paper")
            tick_sz = float(act_obj.get("tick_size") or 0.01)

            if act == "HOLD":
                return True, f"HOLD dipertahankan untuk {title} ({outcome}).", None
            if not aid:
                return False, "asset_id posisi tidak ditemukan.", None
            if mode != "live" and not bool(act_obj.get("is_paper_position")):
                return (
                    False,
                    f"Bot sedang di MODE PAPER: aksi {act} pada posisi LIVE '{title}' tidak dieksekusi simulasi agar saldo PAPER tidak tercampur. Aktifkan Mode LIVE terlebih dahulu.",
                    None,
                )

            # Cooldown anti-churning 15 menit untuk ADD & TP dini (STOP_LOSS darurat, TP instan >= $0.988, Capital Recycling >= $0.975, & klik manual LEWATI cooldown!)
            cooldown = int(self.config.get("position_cooldown_sec") or 900)
            tp_bypass_thresh = float(self.config.get("watchdog_tp_bid_threshold") or 0.988)
            raw_bid_or_tgt = max(float(act_obj.get("best_bid") or 0.0), float(act_obj.get("target_price") or 0.0))
            is_instant_tp_bypass = (
                act == "TAKE_PROFIT"
                and (
                    raw_bid_or_tgt >= tp_bypass_thresh
                    or (source == "capital_recycle" and raw_bid_or_tgt >= 0.975)
                )
            )
            last_act_ts = float(self.position_action_cooldowns.get(aid) or 0.0)
            if source != "manual" and act != "STOP_LOSS" and not is_instant_tp_bypass and (time.time() - last_act_ts) < cooldown:
                rem = int(cooldown - (time.time() - last_act_ts))
                return False, f"Cooldown anti-churning aktif untuk {title} ({rem}d tersisa).", None

            if act in ("TAKE_PROFIT", "STOP_LOSS"):
                # Anti-double-SELL 90 detik antara Watchdog 30d & Daemon 5m (termasuk STOP_LOSS)
                last_sell_ts = float(self._recent_closed_sell_ts.get(aid) or 0.0)
                if source != "manual" and (time.time() - last_sell_ts) < 90.0:
                    rem_s = int(90.0 - (time.time() - last_sell_ts))
                    return False, f"Anti-Double-SELL aktif untuk {title} (baru saja dijual, {rem_s}d tersisa).", None

                raw_sell_sz = float(act_obj.get("sell_shares") or act_obj.get("current_size") or 0.0)
                sell_shares = math.floor(max(0.0, raw_sell_sz) * 100.0) / 100.0
                if sell_shares < 1.0:
                    return False, f"Jumlah shares jual terlalu kecil ({sell_shares}).", None
                raw_px = float(act_obj.get("target_price") or act_obj.get("best_bid") or 0.0)
                px_ceil = 0.999 if tick_sz <= 0.0015 else 0.99
                sell_px = round_to_tick(max(0.02, min(px_ceil, raw_px)), tick_sz)
                post_only = bool(act_obj.get("post_only", False)) if act == "TAKE_PROFIT" else False
                proceeds = round(sell_shares * sell_px, 2)
                est_pnl = round((sell_px - float(act_obj.get("avg_price") or 0.0)) * sell_shares, 2)

                if mode == "live":
                    if not self.live_client.connected:
                        ok_c, msg_c = self.live_client.connect()
                        if not ok_c:
                            return False, f"Wallet LIVE belum terhubung: {msg_c}", None
                    if self.geoblock.get("blocked"):
                        return False, f"Geo-blocked oleh Polymarket ({self.geoblock.get('country')}).", None
                    # 1. Cegah double-SELL jika sudah ada open SELL di CLOB untuk token yang sama
                    # 2. Bebaskan saldo tertahan: batalkan dulu semua open BUY order di token yang sama sebelum TP/SL!
                    try:
                        for co in self.live_client.get_open_orders():
                            if str(co.get("asset_id") or "") != aid:
                                continue
                            co_side = str(co.get("side") or "").upper()
                            if co_side == "SELL" and source != "manual":
                                return False, f"Sudah ada open SELL order aktif di Polymarket CLOB untuk {title}.", None
                            if co_side == "BUY":
                                co_id = str(co.get("order_id") or co.get("id") or "")
                                if co_id:
                                    ok_x, msg_x = self.live_client.cancel_order(co_id)
                                    self._log(
                                        "INFO" if ok_x else "WARN",
                                        f"[PRE-{act} AUTO-CANCEL BUY] Batalkan open BUY tersisa (${co.get('remaining_usd', 0):.2f} @ ${co.get('price', 0):.3f}): {msg_x}",
                                        category="ORDER",
                                    )
                    except Exception:
                        pass
                    try:
                        resp = self.live_client.place_sell_order(
                            token_id=aid,
                            price=sell_px,
                            size=sell_shares,
                            post_only=post_only,
                        )
                        oid = resp["order_id"]
                        clob_st = resp.get("status", "OPEN")
                        is_filled = clob_st in ("MATCHED", "FILLED")
                    except Exception as exc:
                        self._log("ERROR", f"[LIVE {act} GAGAL] {title}: {exc}", category="ORDER", detail={"asset_id": aid, "error": str(exc)})
                        return False, f"Gagal kirim order SELL ({act}): {exc}", None
                else:
                    oid = f"paper-sell-{int(time.time() * 1000)}"
                    is_filled = not post_only
                    if is_filled:
                        self.paper_balance_usd = round(self.paper_balance_usd + proceeds, 4)

                rec = {
                    "order_id": oid,
                    "mode": mode,
                    "source": f"{source}_{act.lower()}",
                    "order_style": "maker_post_only" if post_only else "limit_instant",
                    "post_only": post_only,
                    "day_utc": _today_utc(),
                    "created_ts": time.time(),
                    "created_at_wib": _wib_now_str(),
                    "event_title": title,
                    "url": act_obj.get("url") or "",
                    "icao": act_obj.get("icao") or "-",
                    "bracket": outcome,
                    "action": f"SELL ({act})",
                    "token_id": aid,
                    "price": sell_px,
                    "shares": sell_shares,
                    "cost_usd": proceeds,
                    "est_profit_usd": est_pnl,
                    "status": "FILLED" if is_filled else "OPEN",
                }
                if is_filled:
                    rec["filled_at_wib"] = _wib_now_str()
                    self.trade_history.insert(0, rec)
                    self.trade_history = self.trade_history[:300]
                else:
                    self.open_orders.insert(0, rec)
                now_exec = time.time()
                self.position_action_cooldowns[aid] = now_exec
                self._recent_closed_sell_ts[aid] = now_exec
                msg = (
                    f"[{mode.upper()} {act} · {'TERISI' if is_filled else 'OPEN MAKER'}] "
                    f"{title} ({outcome}) | Jual {sell_shares:.2f} sh @ ${sell_px:.3f} (Nilai ${proceeds:.2f}, Est. Realized PnL {est_pnl:+.2f})"
                )
                self._log("ORDER", msg, category="ORDER", detail=rec)
                if mode == "live":
                    self.live_client.refresh_balance()
                    self.get_portfolio(force=True)
                self._save_state()
                return True, msg, rec

            if act == "ADD_POSITION":
                add_usd = float(act_obj.get("add_usd") or 0.0)
                max_limit = float(act_obj.get("max_limit_price") or act_obj.get("best_ask") or 0.0)
                best_ask = float(act_obj.get("best_ask") or max_limit)
                if add_usd < 5.0 or best_ask <= 0.05 or best_ask > 0.985:
                    return False, f"ADD_POSITION tidak valid (add_usd=${add_usd:.2f}, ask=${best_ask:.3f}).", None

                # Cek Saldo & Global Exposure Cap 80% (mengikuti Auto-Compounding Ekuitas)
                if mode == "live":
                    if not self.live_client.connected:
                        ok_c, msg_c = self.live_client.connect()
                        if not ok_c:
                            return False, f"Wallet LIVE belum terhubung: {msg_c}", None
                    if self.geoblock.get("blocked"):
                        return False, f"Geo-blocked oleh Polymarket ({self.geoblock.get('country')}).", None
                    self.live_client.refresh_balance()
                    avail_bal = float(self.live_client.usdc_balance or 0.0)
                else:
                    avail_bal = float(self.paper_balance_usd)
                bankroll_base = self._effective_bankroll(refresh_live=False)
                max_pos_pct = wb.clamp_max_position_pct(self.config.get("max_position_pct", 10.0))
                max_pos_usd = round(bankroll_base * (max_pos_pct / 100.0), 2)
                cur_pos_cost = float(
                    act_obj.get("cost_usd")
                    or act_obj.get("current_cost_usd")
                    or act_obj.get("initial_value_usd")
                    or 0.0
                )
                if cur_pos_cost <= 0.0 and aid:
                    port_c = getattr(self, "_portfolio_cache", None) or {}
                    for ap in (port_c.get("active_positions") or []):
                        if str(ap.get("asset_id") or "") == str(aid):
                            cur_pos_cost = float(ap.get("initial_value_usd") or ap.get("current_value_usd") or 0.0)
                            break
                rem_pos_usd = max(0.0, round(max_pos_usd - cur_pos_cost, 2))

                max_exp_pct = float(self.config.get("max_exposure_pct") or 80.0)
                cur_exp = self._current_open_exposure_usd()
                rem_exp = max(0.0, round(bankroll_base * (max_exp_pct / 100.0) - cur_exp, 2))
                buy_usd = round(min(add_usd, rem_pos_usd, avail_bal, rem_exp), 2)
                if buy_usd < 5.0:
                    return False, f"Dana/cap posisi ({max_pos_pct:.0f}% portofolio = ${max_pos_usd:.2f}, terpakai ${cur_pos_cost:.2f}) tidak cukup untuk ADD (${buy_usd:.2f} < $5).", None

                order_style = self.config.get("order_style", "limit_instant")
                post_only = (order_style == "maker_post_only")
                exec_px = round_to_tick(
                    min(max_limit, max(0.05, best_ask - tick_sz)) if post_only else min(max_limit, 0.985, best_ask),
                    tick_sz,
                )
                shares = math.floor((buy_usd / exec_px) * 100.0) / 100.0
                if shares < 5.0:
                    return False, f"Ukuran ADD {shares:.2f} shares < minimum Polymarket (5 shares).", None
                actual_cost = round(shares * exec_px, 2)
                est_profit = round(shares * (1.0 - exec_px), 2)

                if mode == "live":
                    try:
                        resp = self.live_client.place_buy_order(
                            token_id=aid,
                            price=exec_px,
                            size=shares,
                            neg_risk=bool(act_obj.get("neg_risk", True)),
                            post_only=post_only,
                        )
                        oid = resp["order_id"]
                        clob_st = resp.get("status", "OPEN")
                        is_filled = clob_st in ("MATCHED", "FILLED")
                    except Exception as exc:
                        self._log("ERROR", f"[LIVE ADD GAGAL] {title}: {exc}", category="ORDER", detail={"asset_id": aid, "error": str(exc)})
                        return False, f"Gagal kirim order ADD_POSITION: {exc}", None
                else:
                    oid = f"paper-add-{int(time.time() * 1000)}"
                    is_filled = not post_only
                    self.paper_balance_usd = round(max(0.0, self.paper_balance_usd - actual_cost), 4)

                rec = {
                    "order_id": oid,
                    "mode": mode,
                    "source": f"{source}_add",
                    "order_style": order_style,
                    "post_only": post_only,
                    "day_utc": _today_utc(),
                    "created_ts": time.time(),
                    "created_at_wib": _wib_now_str(),
                    "event_title": title,
                    "url": act_obj.get("url") or "",
                    "icao": act_obj.get("icao") or "-",
                    "bracket": outcome,
                    "action": "ADD BUY",
                    "token_id": aid,
                    "price": exec_px,
                    "shares": shares,
                    "cost_usd": actual_cost,
                    "est_profit_usd": est_profit,
                    "status": "FILLED" if is_filled else "OPEN",
                }
                if is_filled:
                    rec["filled_at_wib"] = _wib_now_str()
                    self.trade_history.insert(0, rec)
                    self.trade_history = self.trade_history[:300]
                else:
                    self.open_orders.insert(0, rec)
                self.position_action_cooldowns[aid] = time.time()
                msg = (
                    f"[{mode.upper()} ADD_POSITION · {'TERISI' if is_filled else 'OPEN'}] "
                    f"{title} ({outcome}) | Tambah {shares:.2f} sh @ ${exec_px:.3f} (Modal +${actual_cost:.2f}, Est. Profit +${est_profit:.2f})"
                )
                self._log("ORDER", msg, category="ORDER", detail=rec)
                if mode == "live":
                    self.live_client.refresh_balance()
                    self.get_portfolio(force=True)
                self._save_state()
                return True, msg, rec

            return False, f"Aksi posisi tidak dikenal: {act}", None

    def _maybe_recycle_capital_for_picks(
        self,
        top_picks: List[Dict[str, Any]],
        dataset: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """
        Upgrade #3 — Smart Capital Recycling (Putar Modal Dinamis):
        HANYA aktif saat:
          1. Mode LIVE, auto_enabled=True, auto_manage_positions=True, wallet terkoneksi, tidak geo-blocked.
          2. Ada minimal 1 pick baru di `top_picks` yang belum dibeli, ber-upside kuat (>= 4% ROI),
             DAN kas bebas saat ini < 25% total ekuitas (atau kurang untuk mengeksekusi pick baru).
          3. Ada posisi LIVE lama yang SUDAH PROFIT (`best_bid > avg_price`), `best_bid >= $0.975`,
             `profit_captured >= 80%`, memiliki likuiditas bid nyata, dan berbeda token/kota dengan pick baru.
        Mencairkan posisi lama terdekat ke $1.00 (maks 2 posisi per siklus) agar kas segera bebas untuk kota baru!
        """
        recycled_recs: List[Dict[str, Any]] = []
        if not top_picks:
            return recycled_recs
        if (
            self.config.get("mode") != "live"
            or not self.config.get("auto_enabled")
            or not self.config.get("auto_manage_positions", True)
            or self.config.get("kill_switch")
            or not self.live_client.connected
            or self.geoblock.get("blocked")
        ):
            return recycled_recs

        # Saring pick baru yang belum dibeli & punya potensi ROI kuat (>= 4% -> jelas lebih tinggi dari sisa ~2% posisi >= $0.975)
        waiting_picks: List[Dict[str, Any]] = []
        for p in top_picks:
            tid = str(p.get("token_id") or "")
            okey = str(p.get("order_key") or "")
            if not tid or self._is_already_bought(okey, tid):
                continue
            px = float(p.get("max_limit_price") or p.get("vwap_price") or 0.99)
            if px <= 0.05 or px >= 0.962:
                continue
            upside_roi = (1.0 - px) / px
            if upside_roi >= 0.04:
                waiting_picks.append(p)
        if not waiting_picks:
            return recycled_recs

        self.live_client.refresh_balance()
        avail_bal = float(self.live_client.usdc_balance or 0.0)
        bankroll = max(1.0, self._effective_bankroll(refresh_live=False))
        free_cash_ratio = avail_bal / bankroll
        total_needed_usd = sum(float(p.get("recommended_buy_usd") or 0.0) for p in waiting_picks)
        max_exp_usd = round(bankroll * (float(self.config.get("max_exposure_pct") or 80.0) / 100.0), 2)
        rem_exp_usd = max(0.0, round(max_exp_usd - self._current_open_exposure_usd(), 2))

        # Jika kas masih leluasa (>= 25% ekuitas) DAN cukup untuk seluruh waiting_picks & exposure, TIDAK perlu recycle!
        if free_cash_ratio >= 0.25 and avail_bal >= total_needed_usd and rem_exp_usd >= min(total_needed_usd, 10.0):
            return recycled_recs

        port = self.get_portfolio(force=True)
        active_positions = list(port.get("active_positions") or [])
        if not active_positions:
            return recycled_recs

        waiting_tids = {str(p.get("token_id") or "") for p in waiting_picks}
        waiting_titles = {str(p.get("event_title") or "").strip().lower() for p in waiting_picks}
        open_sell_aids = {
            str(o.get("asset_id") or o.get("token_id") or "")
            for o in (port.get("clob_open_orders") or [])
            if str(o.get("side") or "").upper() == "SELL"
        }

        now_ts = time.time()
        cand_pos = []
        for pos in active_positions:
            aid = str(pos.get("asset_id") or "")
            title_l = str(pos.get("title") or "").strip().lower()
            cur_size = float(pos.get("current_size") or 0.0)
            avg_px = float(pos.get("avg_price") or 0.0)
            if (
                not aid
                or bool(pos.get("redeemable"))
                or cur_size < 1.0
                or avg_px <= 0.0
                or aid in waiting_tids
                or title_l in waiting_titles
                or aid in open_sell_aids
            ):
                continue
            if (now_ts - float(self._recent_closed_sell_ts.get(aid) or 0.0)) < 90.0:
                continue
            cand_pos.append(pos)
        if not cand_pos:
            return recycled_recs

        books = wb.fetch_clob_books([str(p["asset_id"]) for p in cand_pos])
        recycle_ready: List[Tuple[float, Dict[str, Any]]] = []
        for pos in cand_pos:
            aid = str(pos["asset_id"])
            bk = books.get(aid)
            if not isinstance(bk, dict):
                continue
            bid_lvls = sorted(
                [(float(x["price"]), float(x["size"])) for x in (bk.get("bids") or []) if float(x.get("price") or 0) > 0 and float(x.get("size") or 0) > 0],
                key=lambda z: z[0],
                reverse=True,
            )
            if not bid_lvls:
                continue
            best_bid = bid_lvls[0][0]
            avg_px = float(pos.get("avg_price") or 0.0)
            cur_size = float(pos.get("current_size") or 0.0)
            if best_bid < 0.975 or best_bid <= avg_px:
                continue
            prof_cap_pct = ((best_bid - avg_px) / max(0.001, 1.0 - avg_px)) * 100.0 if avg_px < 0.999 else 0.0
            if prof_cap_pct < 80.0:
                continue
            bid_depth_1c = round(sum(px * sz for px, sz in bid_lvls if px >= best_bid - 0.01 - 1e-9), 2)
            min_liq = min(2.0, round(cur_size * best_bid * 0.25, 2))
            if bid_depth_1c < min_liq:
                continue
            tick_sz = 0.001 if best_bid >= 0.96 else 0.01
            if bk.get("tick_size") is not None:
                try:
                    bt = float(bk["tick_size"])
                    if 0.001 <= bt <= 0.05:
                        tick_sz = bt
                except (TypeError, ValueError):
                    pass
            neg_risk = bool(bk.get("neg_risk")) if bk.get("neg_risk") is not None else True
            est_realized = round((best_bid - avg_px) * cur_size, 2)
            recycle_ready.append((
                best_bid,
                {
                    "asset_id": aid,
                    "title": str(pos.get("title") or "Unknown Position"),
                    "outcome": str(pos.get("outcome") or "-"),
                    "url": pos.get("url") or "",
                    "icao": "-",
                    "action": "TAKE_PROFIT",
                    "urgency": "HIGH",
                    "sell_pct": 100.0,
                    "sell_shares": math.floor(cur_size * 100.0) / 100.0,
                    "current_size": cur_size,
                    "avg_price": avg_px,
                    "best_bid": best_bid,
                    "target_price": best_bid,
                    "tick_size": tick_sz,
                    "neg_risk": neg_risk,
                    "post_only": False,
                    "profit_captured_pct": round(prof_cap_pct, 1),
                    "est_realized_pnl_usd": est_realized,
                    "reasoning_id": (
                        f"Smart Capital Recycling: kas tipis (${avail_bal:.2f}, {free_cash_ratio*100:.0f}% ekuitas) saat "
                        f"{len(waiting_picks)} peluang +EV baru menunggu. Cairkan profit @ ${best_bid:.3f} ({prof_cap_pct:.1f}% terkunci)."
                    ),
                },
            ))

        # Urutkan dari best_bid TERTINGGI dulu (sisa upside paling tipis -> paling ideal dicairkan)
        recycle_ready.sort(key=lambda z: z[0], reverse=True)
        for _bid, tp_act in recycle_ready[:2]:
            ok_r, msg_r, rec_r = self.execute_position_action(tp_act, source="capital_recycle")
            if ok_r and rec_r:
                recycled_recs.append(rec_r)
                self._log(
                    "ORDER",
                    f"[CAPITAL RECYCLING] Kas tipis (${avail_bal:.2f}) saat peluang baru +EV menunggu — cairkan profit "
                    f"{tp_act['title']} ({tp_act['outcome']}) @ ${tp_act['best_bid']:.3f} ({tp_act['profit_captured_pct']:.1f}% terkunci): {msg_r}",
                    category="ORDER",
                    detail={"recycled": tp_act, "waiting_picks_count": len(waiting_picks)},
                )
                self.live_client.refresh_balance()
                avail_bal = float(self.live_client.usdc_balance or 0.0)
                if avail_bal >= total_needed_usd:
                    break
        return recycled_recs

    def run_single_tick(self, trigger: str = "daemon_24x7") -> Dict[str, Any]:
        """
        Jalankan 1 siklus lengkap:
          1. Scan live SEMUA kota aktif (METAR + Ensemble ECMWF/GFS + CLOB Orderbook)
          2. Kumpulkan Posisi Aktif + Open Orders + PnL & perkaya dengan telemetri cuaca live
          3. Audit Gemini 4 Carbon sebagai Portfolio Manager (top_picks baru + position_actions TP/SL/ADD/HOLD)
          4. Reconcile open orders (cek fill / auto-cancel TTL 15 menit)
          5. Eksekusi otomatis pick baru & aksi TP/SL/ADD yang lolos Rem Besi
          6. Rekam audit log terstruktur (SCAN, GEMINI, PORTFOLIO_AI, FIREWALL, DECISION, ORDER, ERROR)
        """
        if not self._tick_lock.acquire(blocking=False):
            return {"ok": False, "skipped": True, "reason": "Siklus scan sedang berjalan."}

        t0 = time.time()
        self.is_ticking = True
        try:
            mode = self.config.get("mode", "paper")
            if mode == "live" and self.live_client.connected:
                self.live_client.refresh_balance()
                self.get_portfolio(force=True)
                self._sync_clob_anti_double_buy()

            eff_cap = self._effective_bankroll(refresh_live=False)
            max_pos_pct = wb.clamp_max_position_pct(self.config.get("max_position_pct", 10.0))

            max_events = int(self.config.get("max_events") if self.config.get("max_events") is not None else 0)
            model = str(self.config.get("model") or "gemini-4-carbon")
            risk_profile = str(self.config.get("risk_profile") or "strict").strip().lower()
            if risk_profile not in VALID_RISK_PROFILES:
                risk_profile = "strict"

            keep_pos_keys: Set[str] = set()
            port_snap = getattr(self, "_portfolio_cache", None) or {}
            for ap in (port_snap.get("active_positions") or []):
                t_ap = str(ap.get("title") or "").strip().lower()
                if t_ap:
                    keep_pos_keys.add(t_ap)
                u_ap = str(ap.get("url") or "").strip().rstrip("/")
                if "/event/" in u_ap:
                    keep_pos_keys.add(u_ap.split("/event/")[-1].strip().lower())
                s_ap = str(ap.get("event_slug") or ap.get("slug") or "").strip().lower()
                if s_ap:
                    keep_pos_keys.add(s_ap)

            dataset = wb.collect_weather_intelligence(
                max_events=max_events,
                budget_usd=eff_cap,
                risk_profile=risk_profile,
                keep_event_slugs=keep_pos_keys,
                max_position_pct=max_pos_pct,
            )
            portfolio_ctx = self.build_portfolio_context_for_gemini(dataset, force_audit=(trigger != "daemon_24x7"))
            gemini_enabled = bool(os.environ.get("GEMINI_API_KEY", "").strip())
            use_smart_trigger = bool(self.config.get("smart_gemini_trigger", False)) and (trigger == "daemon_24x7")
            gemini_res = (
                wb.call_gemini_analyzer(
                    dataset,
                    model=model,
                    portfolio_context=portfolio_ctx,
                    smart_trigger=use_smart_trigger,
                    risk_profile=risk_profile,
                    max_position_pct=max_pos_pct,
                )
                if gemini_enabled else None
            )

            # Audit log hasil Gemini, penolakan 8-Gate, dan keputusan Manajer Posisi
            if gemini_res and gemini_res.get("error"):
                self._log(
                    "ERROR",
                    f"Gemini API gagal pada siklus #{self.tick_count + 1}: {gemini_res.get('error')}",
                    category="GEMINI",
                    detail={"model": model, "error": gemini_res.get("error"), "trigger": trigger},
                )
            elif gemini_res:
                rej_picks = gemini_res.get("rejected_picks") or []
                rej_pos = gemini_res.get("rejected_position_actions") or []
                pos_acts = gemini_res.get("position_actions") or []
                if rej_picks or rej_pos:
                    self._log(
                        "FIREWALL",
                        f"Firewall memblokir {len(rej_picks)} kandidat baru & {len(rej_pos)} aksi posisi pada siklus #{self.tick_count + 1}.",
                        category="FIREWALL",
                        detail={
                            "rejected_picks": rej_picks,
                            "rejected_position_actions": rej_pos,
                            "model_used": gemini_res.get("model_used"),
                            "risk_profile": risk_profile,
                        },
                    )
                if not gemini_res.get("skipped_gemini"):
                    self._log(
                        "DECISION",
                        f"Audit Gemini ({gemini_res.get('model_used', model)} · {risk_profile.upper()}): {len(gemini_res.get('top_picks') or [])} peluang baru, "
                        f"{len(pos_acts)} keputusan posisi aktif ({sum(1 for a in pos_acts if a.get('action') != 'HOLD')} aksi TP/SL/ADD).",
                        category="GEMINI",
                        detail={
                            "model_used": gemini_res.get("model_used"),
                            "risk_profile": risk_profile,
                            "mature_audited_count": gemini_res.get("mature_audited_count"),
                            "positions_audited_count": gemini_res.get("positions_audited_count"),
                            "summary_id": gemini_res.get("summary_id"),
                            "top_picks": [
                                {
                                    "event_title": p.get("event_title"),
                                    "bracket": p.get("bracket"),
                                    "action": p.get("action"),
                                    "win_probability_pct": p.get("win_probability_pct"),
                                    "recommended_buy_usd": p.get("recommended_buy_usd"),
                                    "max_limit_price": p.get("max_limit_price"),
                                    "ev_usd": p.get("ev_usd"),
                                }
                                for p in (gemini_res.get("top_picks") or [])
                            ],
                            "position_actions": pos_acts,
                        },
                    )

            # Kumpulkan harga ask & bid live per token untuk reconcile PAPER fill & Auto Re-Quote Maker Sniper
            live_asks: Dict[str, float] = {}
            live_bids: Dict[str, float] = {}
            for ev in dataset.get("events", []):
                for b in ev.get("brackets", []):
                    if b.get("yes_token_id"):
                        live_asks[str(b["yes_token_id"])] = float(b.get("yes_ask") or 0.0)
                        live_bids[str(b["yes_token_id"])] = float(b.get("yes_best_bid") or 0.0)
                    if b.get("no_token_id"):
                        live_asks[str(b["no_token_id"])] = float(b.get("no_ask") or 0.0)
                        live_bids[str(b["no_token_id"])] = float(b.get("no_best_bid") or 0.0)

            top_picks = (gemini_res or {}).get("top_picks") or []
            pos_actions = (gemini_res or {}).get("position_actions") or []
            requote_tokens: Set[str] = (
                {str(p.get("token_id") or "").strip() for p in top_picks if p.get("token_id")}
                if (self.config.get("auto_enabled") and not self.config.get("kill_switch"))
                else set()
            )
            self._reconcile_open_orders(
                live_asks,
                live_bids,
                requote_allowed_tokens=requote_tokens,
            )

            executed: List[Dict[str, Any]] = []
            skipped_reasons: List[str] = []

            # Baca ulang mode TERBARU tepat sebelum eksekusi (agar perpindahan PAPER -> LIVE di tengah scan langsung berlaku!)
            mode = self.config.get("mode", "paper")
            if self.config.get("auto_enabled") and not self.config.get("kill_switch"):
                # Prioritas 1: Eksekusi Manajemen Posisi Aktif (STOP_LOSS -> TAKE_PROFIT -> ADD_POSITION)
                # PENTING: Posisi aktif berasal dari wallet LIVE Polymarket — JANGAN eksekusi simulasi PAPER
                # pada posisi LIVE agar saldo PAPER tidak ketambahan uang hantu & tidak memicu cooldown LIVE!
                if self.config.get("auto_manage_positions", True):
                    prio_order = {"STOP_LOSS": 0, "TAKE_PROFIT": 1, "ADD_POSITION": 2, "HOLD": 3}
                    for pa in sorted(pos_actions, key=lambda x: prio_order.get(x.get("action", "HOLD"), 9)):
                        if pa.get("action") == "HOLD":
                            continue
                        if mode != "live":
                            info_msg = (
                                f"Mode PAPER: Saran {pa.get('action')} untuk posisi LIVE '{pa.get('title')}' "
                                f"hanya ditampilkan (tidak dieksekusi di PAPER). Aktifkan Mode LIVE untuk eksekusi nyata."
                            )
                            skipped_reasons.append(f"{pa.get('action')} (Mode PAPER — saran saja)")
                            self._log(
                                "INFO",
                                info_msg,
                                category="DECISION",
                                detail={"action": pa.get("action"), "asset_id": pa.get("asset_id"), "mode": mode},
                            )
                            continue
                        ok_pa, msg_pa, rec_pa = self.execute_position_action(pa, source="auto")
                        if ok_pa and rec_pa:
                            executed.append(rec_pa)
                        else:
                            skipped_reasons.append(f"{pa.get('action')} {pa.get('title', '')[:30]}: {msg_pa}")
                            self._log(
                                "WARN",
                                f"Aksi posisi {pa.get('action')} tidak dieksekusi ({pa.get('title')}): {msg_pa}",
                                category="DECISION",
                                detail={"action": pa.get("action"), "asset_id": pa.get("asset_id"), "reason": msg_pa},
                            )

                # Prioritas 1.5 (Upgrade #3 — Smart Capital Recycling): jika kas tipis < 25% & peluang +EV baru menunggu,
                # cairkan posisi lama profit >= $0.975 (profit captured >= 80%) agar modal langsung berputar!
                if top_picks and mode == "live" and self.config.get("auto_manage_positions", True):
                    try:
                        recycled = self._maybe_recycle_capital_for_picks(top_picks, dataset)
                        if recycled:
                            executed.extend(recycled)
                    except Exception as exc_rec:
                        self._log("WARN", f"Smart Capital Recycling dilewati karena error: {exc_rec}", category="ORDER")

                # Prioritas 2: Eksekusi Peluang Baru — Taker Instan SELALU didahulukan sebelum antrian pasif Maker Sniper!
                ordered_picks = sorted(
                    top_picks,
                    key=lambda p: (
                        1 if (bool(p.get("post_only_forced")) or str(p.get("execution_mode") or "") == "maker_sniper") else 0,
                        int(p.get("rank") or 999),
                    ),
                )
                for p in ordered_picks:
                    ok_ex, msg_ex, rec = self.execute_pick(p, source="auto")
                    if ok_ex and rec:
                        executed.append(rec)
                    else:
                        skipped_reasons.append(f"{p.get('bracket')}: {msg_ex}")
                        self._log(
                            "WARN",
                            f"Pick lolos 8-Gate tidak dieksekusi ({p.get('event_title')} · {p.get('bracket')}): {msg_ex}",
                            category="DECISION",
                            detail={"pick": p.get("order_key"), "reason": msg_ex, "mode": mode},
                        )

            clean_result = {
                **dataset,
                "events": [wb._strip_internal_event_fields(e) for e in dataset.get("events", [])],
                "gemini_enabled": gemini_enabled,
                "gemini_model": model,
                "risk_profile": risk_profile,
                "gemini_analysis": gemini_res,
                "total_seconds": round(time.time() - t0, 2),
                "from_cache": False,
                "cache_age_sec": 0.0,
                "trigger": trigger,
            }

            with self._lock:
                self.tick_count += 1
                self.last_tick_utc = _utc_now_iso()
                self.last_tick_wib = _wib_now_str()
                self.last_tick_duration_sec = round(time.time() - t0, 2)
                self.last_dataset_result = clean_result
                self.last_scan_summary = {
                    "trigger": trigger,
                    "risk_profile": risk_profile,
                    "events_analyzed": dataset.get("events_analyzed", 0),
                    "mature_events_count": dataset.get("mature_events_count", 0),
                    "settled_skipped_count": dataset.get("settled_skipped_count", 0),
                    "high_prob_bets_count": dataset.get("high_prob_bets_count", 0),
                    "top_picks_count": len(top_picks),
                    "position_actions_count": len(pos_actions),
                    "executed_count": len(executed),
                    "skipped_reasons": skipped_reasons[:10],
                    "gemini_skipped_cost_saver": bool((gemini_res or {}).get("skipped_gemini")),
                }

            if self._on_scan_complete is not None:
                try:
                    self._on_scan_complete(clean_result)
                except Exception:
                    pass

            mat = dataset.get("mature_events_count", 0)
            ev_n = dataset.get("events_analyzed", 0)
            sk_n = int(dataset.get("settled_skipped_count") or 0)
            sk_txt = f", selesai-skip: {sk_n}" if sk_n > 0 else ""
            self._log(
                "INFO",
                f"Siklus #{self.tick_count} ({trigger} · {risk_profile.upper()}): {ev_n} kota dipindai (matang: {mat}{sk_txt}, posisi diaudit: {len(pos_actions)}), "
                f"lolos 8-Gate: {len(top_picks)}, eksekusi: {len(executed)} ({self.last_tick_duration_sec}s).",
                category="SCAN",
                detail=self.last_scan_summary,
            )
            self._save_state()
            return {"ok": True, "executed": executed, "summary": self.last_scan_summary, "result": clean_result}
        except Exception as exc:
            import traceback
            tb = traceback.format_exc()
            self._log(
                "ERROR",
                f"Gagal menjalankan siklus scan ({trigger}): {exc}",
                category="SCAN",
                detail={"trigger": trigger, "error": str(exc), "traceback": tb[-1500:]},
            )
            return {"ok": False, "reason": str(exc)}
        finally:
            self.is_ticking = False
            self._tick_lock.release()

    def get_logs(self, level: str = "", category: str = "", q: str = "", limit: int = 200) -> List[Dict[str, Any]]:
        lvl_f = (level or "").strip().upper()
        cat_f = (category or "").strip().upper()
        q_f = (q or "").strip().lower()
        lim = max(10, min(500, int(limit or 200)))
        with self._lock:
            rows = list(self.logs)
        out: List[Dict[str, Any]] = []
        for r in rows:
            if lvl_f and lvl_f != "ALL" and r.get("level") != lvl_f:
                continue
            if cat_f and cat_f != "ALL" and r.get("category", "SYSTEM") != cat_f:
                continue
            if q_f:
                hay = (str(r.get("msg", "")) + " " + json.dumps(r.get("detail") or {}, ensure_ascii=False)).lower()
                if q_f not in hay:
                    continue
            out.append(r)
            if len(out) >= lim:
                break
        return out

    def update_config(self, patch: Dict[str, Any]) -> Tuple[bool, str]:
        with self._lock:
            new_mode = str(patch.get("mode") or self.config["mode"]).strip().lower()
            if new_mode not in VALID_MODES:
                return False, "Mode harus 'paper' atau 'live'."

            if new_mode == "live" and self.config["mode"] != "live":
                if not bool(patch.get("confirm_live")):
                    return False, "Wajib konfirmasi eksplisit (confirm_live=true) untuk mengaktifkan mode LIVE uang asli."
                ok_c, msg_c = self.live_client.connect()
                if not ok_c:
                    return False, f"Tidak bisa masuk mode LIVE: {msg_c}"
                self.geoblock = check_polymarket_geoblock()
                if self.geoblock.get("blocked"):
                    return False, f"Tidak bisa masuk mode LIVE: IP server diblokir Polymarket ({self.geoblock.get('country')})."
                self._sync_clob_anti_double_buy()

            self.config["mode"] = new_mode

            if "auto_enabled" in patch:
                self.config["auto_enabled"] = bool(patch["auto_enabled"])
            if "auto_manage_positions" in patch:
                self.config["auto_manage_positions"] = bool(patch["auto_manage_positions"])
            if "auto_compounding" in patch:
                self.config["auto_compounding"] = bool(patch["auto_compounding"])
            if "kill_switch" in patch:
                self.config["kill_switch"] = bool(patch["kill_switch"])
            if "order_style" in patch:
                st = str(patch["order_style"]).strip().lower()
                if st in VALID_ORDER_STYLES:
                    self.config["order_style"] = st
            if "capital_usd" in patch:
                self.config["capital_usd"] = max(10.0, min(10000.0, float(patch["capital_usd"])))
            if "max_exposure_pct" in patch:
                self.config["max_exposure_pct"] = max(10.0, min(95.0, float(patch["max_exposure_pct"])))
            if "max_position_pct" in patch:
                self.config["max_position_pct"] = wb.clamp_max_position_pct(patch["max_position_pct"])
            if "max_daily_trades" in patch:
                md = int(patch["max_daily_trades"])
                self.config["max_daily_trades"] = 0 if md <= 0 else max(1, min(100, md))
            if "scan_interval_sec" in patch:
                self.config["scan_interval_sec"] = max(120, min(1800, int(patch["scan_interval_sec"])))
            if "max_events" in patch:
                mv = int(patch["max_events"])
                self.config["max_events"] = 0 if mv <= 0 else max(10, min(500, mv))
            if "model" in patch and str(patch["model"]).strip():
                self.config["model"] = str(patch["model"]).strip()
            if "watchdog_enabled" in patch:
                self.config["watchdog_enabled"] = bool(patch["watchdog_enabled"])
            if "watchdog_interval_sec" in patch:
                self.config["watchdog_interval_sec"] = max(15, min(120, int(patch["watchdog_interval_sec"])))
            if "watchdog_tp_bid_threshold" in patch:
                self.config["watchdog_tp_bid_threshold"] = round(max(0.95, min(0.998, float(patch["watchdog_tp_bid_threshold"]))), 4)
            if "watchdog_sl_drop_cents" in patch:
                self.config["watchdog_sl_drop_cents"] = round(max(0.03, min(0.25, float(patch["watchdog_sl_drop_cents"]))), 4)
            if "smart_gemini_trigger" in patch:
                self.config["smart_gemini_trigger"] = bool(patch["smart_gemini_trigger"])
            if "risk_profile" in patch:
                rp = str(patch["risk_profile"]).strip().lower()
                if rp in VALID_RISK_PROFILES:
                    self.config["risk_profile"] = rp

            self._save_state()
            ev_lbl = "SEMUA" if self.config["max_events"] == 0 else str(self.config["max_events"])
            tx_lbl = "∞" if int(self.config.get("max_daily_trades") or 0) <= 0 else str(self.config["max_daily_trades"])
            trig_lbl = "SMART_HEMAT" if self.config.get("smart_gemini_trigger") else "PENUH"
            risk_lbl = str(self.config.get("risk_profile") or "strict").upper()
            eff_b = self._effective_bankroll(refresh_live=False)
            pos_pct = wb.clamp_max_position_pct(self.config.get("max_position_pct", 10.0))
            pos_usd = round(eff_b * (pos_pct / 100.0), 2)
            self._log(
                "INFO",
                f"Konfigurasi diperbarui: mode={self.config['mode'].upper()}, auto={self.config['auto_enabled']}, "
                f"risk={risk_lbl}, cap_pos={pos_pct:.0f}% (${pos_usd:.2f} dari portofolio ${eff_b:.2f}), "
                f"manage_pos={self.config['auto_manage_positions']}, compounding={self.config.get('auto_compounding', True)}, "
                f"trigger={trig_lbl}, order={self.config['order_style']}, kota={ev_lbl}, max_tx={tx_lbl}, "
                f"plafon=${self.config['capital_usd']:.0f}, max_exp={self.config['max_exposure_pct']:.0f}%.",
                category="CONFIG",
                detail=dict(self.config),
            )
            return True, "Konfigurasi berhasil disimpan."

    def cancel_single_order(self, order_id: str) -> Tuple[bool, str]:
        with self._lock:
            target = None
            for o in self.open_orders:
                if str(o.get("order_id")) == str(order_id):
                    target = o
                    break
            if target is None:
                if self.config.get("mode") == "live" and self.live_client.connected:
                    return self.live_client.cancel_order(order_id)
                return False, f"Order {order_id} tidak ditemukan."

            if target.get("mode") == "live":
                ok, msg = self.live_client.cancel_order(order_id)
                if not ok:
                    return False, msg
            else:
                self.paper_balance_usd = round(self.paper_balance_usd + float(target.get("cost_usd") or 0.0), 4)
                msg = f"Order PAPER {order_id} dibatalkan dan dana ${target['cost_usd']:.2f} dikembalikan."

            target["status"] = "CANCELED_MANUAL"
            target["canceled_at_wib"] = _wib_now_str()
            self.open_orders = [o for o in self.open_orders if str(o.get("order_id")) != str(order_id)]
            self.trade_history.insert(0, target)
            self.trade_history = self.trade_history[:300]
            self._log("WARN", msg)
            self._save_state()
            return True, msg

    def cancel_all_orders(self, reason: str = "Manual Cancel All") -> Tuple[bool, str]:
        with self._lock:
            live_msg = ""
            if self.live_client.connected:
                ok_l, msg_l = self.live_client.cancel_all()
                live_msg = f" | CLOB: {msg_l}"

            canceled_cnt = 0
            for o in self.open_orders:
                if o.get("status") != "OPEN":
                    continue
                if o.get("mode") == "paper":
                    self.paper_balance_usd = round(self.paper_balance_usd + float(o.get("cost_usd") or 0.0), 4)
                o["status"] = "CANCELED_MANUAL"
                o["canceled_at_wib"] = _wib_now_str()
                self.trade_history.insert(0, o)
                canceled_cnt += 1
            self.trade_history = self.trade_history[:300]
            self.open_orders = []
            msg = f"{reason}: {canceled_cnt} open order lokal dibatalkan{live_msg}."
            self._log("WARN", msg)
            self._save_state()
            return True, msg

    def activate_kill_switch(self) -> Tuple[bool, str]:
        with self._lock:
            self.config["kill_switch"] = True
            self.config["auto_enabled"] = False
        ok, msg = self.cancel_all_orders(reason="KILL SWITCH DARURAT")
        return ok, f"KILL SWITCH AKTIF! Bot dijeda & semua order dibatalkan. {msg}"

    def reset_paper_account(self) -> Tuple[bool, str]:
        with self._lock:
            cap = float(self.config.get("capital_usd") or 100.0)
            self.paper_balance_usd = cap
            self.open_orders = [o for o in self.open_orders if o.get("mode") != "paper"]
            self.trade_history = [t for t in self.trade_history if t.get("mode") != "paper"]
            today = _today_utc()
            if self.config.get("mode") == "paper":
                self.purchased_keys_by_day.pop(today, None)
            self._log("INFO", f"Akun simulasi PAPER di-reset ke saldo ${cap:.2f}.")
            self._save_state()
            return True, f"Saldo PAPER di-reset ke ${cap:.2f}."

    def get_portfolio(self, force: bool = False) -> Dict[str, Any]:
        """Ambil snapshot Posisi Aktif (PnL Sementara), Open Orders, History, dan PnL Kumulatif (cache 20s)."""
        now = time.time()
        cached = getattr(self, "_portfolio_cache", None)
        cached_ts = getattr(self, "_portfolio_cache_ts", 0.0)
        if not force and cached is not None and (now - cached_ts) < 20.0:
            snap = dict(cached)
        else:
            snap = self.live_client.get_portfolio_snapshot()
            self._portfolio_cache = snap
            self._portfolio_cache_ts = time.time()

        # Gabungkan & perkaya open orders CLOB live + lokal (PAPER) agar judul market, bracket, link, & countdown TTL selalu tampil lengkap seperti Polymarket!
        ttl_std = max(120, int(self.config.get("order_ttl_sec") or 900))
        ttl_sniper = max(ttl_std, int(self.config.get("maker_sniper_ttl_sec") or 2700))
        with self._lock:
            local_by_id: Dict[str, Dict[str, Any]] = {}
            local_by_tok: Dict[str, Dict[str, Any]] = {}
            for lo in self.open_orders:
                loid = str(lo.get("order_id") or "")
                ltok = str(lo.get("token_id") or "")
                if loid:
                    local_by_id[loid] = lo
                if ltok and ltok not in local_by_tok:
                    local_by_tok[ltok] = lo
            for th in self.trade_history[:150]:
                toid = str(th.get("order_id") or "")
                ttok = str(th.get("token_id") or "")
                if toid and toid not in local_by_id:
                    local_by_id[toid] = th
                if ttok and ttok not in local_by_tok:
                    local_by_tok[ttok] = th

            scan_by_tok: Dict[str, Dict[str, Any]] = {}
            _ldr = getattr(self, "last_dataset_result", None)
            last_res = _ldr if isinstance(_ldr, dict) else {}
            for ev in (last_res.get("events") or []):
                ev_t = str(ev.get("event_title") or "")
                ev_u = str(ev.get("url") or "")
                ev_i = str(ev.get("icao") or "")
                for br in (ev.get("brackets") or []):
                    b_lbl = str(br.get("label") or "")
                    yt = str(br.get("yes_token_id") or "")
                    nt = str(br.get("no_token_id") or "")
                    if yt:
                        scan_by_tok[yt] = {"event_title": ev_t, "bracket": b_lbl, "url": ev_u, "icao": ev_i, "outcome": "Yes"}
                    if nt:
                        scan_by_tok[nt] = {"event_title": ev_t, "bracket": b_lbl, "url": ev_u, "icao": ev_i, "outcome": "No"}
            for ap in (snap.get("active_positions") or []) + (snap.get("closed_positions") or []):
                at = str(ap.get("asset_id") or "")
                if at and at not in scan_by_tok:
                    scan_by_tok[at] = {
                        "event_title": str(ap.get("title") or ""),
                        "bracket": "",
                        "url": str(ap.get("url") or ""),
                        "icao": "",
                        "outcome": str(ap.get("outcome") or ""),
                    }

            def _enrich_order_row(raw_o: Dict[str, Any], is_clob: bool) -> Dict[str, Any]:
                row = dict(raw_o)
                oid_s = str(row.get("order_id") or row.get("id") or "")
                aid_s = str(row.get("asset_id") or row.get("token_id") or "")
                loc = local_by_id.get(oid_s) or {}
                sc = scan_by_tok.get(aid_s) or {}
                loc_tok = local_by_tok.get(aid_s) or {}

                ev_title = str(row.get("event_title") or loc.get("event_title") or sc.get("event_title") or loc_tok.get("event_title") or "")
                brk = str(row.get("bracket") or loc.get("bracket") or sc.get("bracket") or loc_tok.get("bracket") or "")
                url_v = str(row.get("url") or loc.get("url") or sc.get("url") or loc_tok.get("url") or "")
                icao_v = str(row.get("icao") or loc.get("icao") or sc.get("icao") or loc_tok.get("icao") or "")
                ostyle = str(row.get("order_style") or loc.get("order_style") or ("clob_external" if is_clob else "limit_instant"))
                post_only_v = bool(row.get("post_only") or loc.get("post_only") or ostyle in ("maker_sniper", "maker_post_only"))

                side_raw = str(row.get("side") or "").upper()
                act_raw = str(row.get("action") or loc.get("action") or "").upper()
                if not side_raw:
                    side_raw = "SELL" if act_raw.startswith("SELL") else "BUY"
                side_clean = "Sell" if side_raw.startswith("SELL") else "Buy"

                out_raw = str(row.get("outcome") or sc.get("outcome") or "").strip()
                if not out_raw:
                    if "NO" in act_raw:
                        out_raw = "No"
                    elif "YES" in act_raw:
                        out_raw = "Yes"
                    else:
                        out_raw = "-"
                outcome_clean = "Yes" if out_raw.upper() == "YES" else ("No" if out_raw.upper() == "NO" else out_raw)

                px_v = float(row.get("price") or 0.0)
                orig_sz = float(row.get("original_size") if row.get("original_size") is not None else (row.get("shares") or 0.0))
                match_sz = float(row.get("size_matched") or 0.0)
                tot_usd = round(orig_sz * px_v, 2) if orig_sz > 0 and px_v > 0 else round(float(row.get("cost_usd") or row.get("remaining_usd") or 0.0), 2)
                rem_usd = float(row.get("remaining_usd") if row.get("remaining_usd") is not None else round(max(0.0, orig_sz - match_sz) * px_v, 2))

                c_ts = float(row.get("created_ts") or loc.get("created_ts") or 0.0)
                bot_ttl = ttl_sniper if ostyle in ("maker_sniper", "clob_external") else ttl_std
                exp_in = max(0, int(bot_ttl - (now - c_ts))) if c_ts > 0 else None

                row["order_id"] = oid_s
                row["asset_id"] = aid_s
                row["event_title"] = ev_title
                row["bracket"] = brk
                row["url"] = url_v
                row["icao"] = icao_v
                row["order_style"] = ostyle
                row["post_only"] = post_only_v
                row["side_clean"] = side_clean
                row["outcome_clean"] = outcome_clean
                row["original_size"] = round(orig_sz, 2)
                row["size_matched"] = round(match_sz, 2)
                row["total_usd"] = round(tot_usd, 2)
                row["remaining_usd"] = round(rem_usd, 2)
                row["expiration_label"] = "Until cancelled"
                row["bot_ttl_sec"] = bot_ttl
                row["expires_in_sec"] = exp_in
                if not row.get("created_at_wib") and loc.get("created_at_wib"):
                    row["created_at_wib"] = loc.get("created_at_wib")
                return row

            seen_ids: Set[str] = set()
            combined_open: List[Dict[str, Any]] = []
            for co in (snap.get("clob_open_orders") or []):
                er = _enrich_order_row(co, is_clob=True)
                oid = str(er.get("order_id") or "")
                if oid:
                    seen_ids.add(oid)
                combined_open.append(er)
            for o in self.open_orders:
                oid = str(o.get("order_id") or "")
                if oid and oid not in seen_ids:
                    combined_open.append(_enrich_order_row(o, is_clob=False))
                    seen_ids.add(oid)
            bot_hist = list(self.trade_history[:300])

        # Perkaya closed_positions dengan label sumber eksekusi bot (Auto TP / Auto SL / Manual / On-Chain)
        bot_sell_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for t in bot_hist:
            if t.get("mode") == "live" and str(t.get("action") or "").upper().startswith("SELL"):
                tk = (str(t.get("event_title") or "").strip().lower(), str(t.get("bracket") or "").strip().lower())
                if tk not in bot_sell_by_key:
                    bot_sell_by_key[tk] = t

        enriched_closed: List[Dict[str, Any]] = []
        for c in (snap.get("closed_positions") or []):
            cc = dict(c)
            ck = (str(cc.get("title") or "").strip().lower(), str(cc.get("outcome") or "").strip().lower())
            matched = bot_sell_by_key.get(ck)
            if matched:
                src = str(matched.get("source") or "").lower()
                if "watchdog_take_profit" in src:
                    cc["exec_source"] = "Auto TP Cepat · Watchdog 30d"
                    cc["exit_type"] = "TAKE_PROFIT"
                    cc["status"] = "TAKE PROFIT"
                elif "capital_recycle_take_profit" in src:
                    cc["exec_source"] = "Auto TP Recycle · Putar Modal"
                    cc["exit_type"] = "TAKE_PROFIT"
                    cc["status"] = "TAKE PROFIT"
                elif "auto_take_profit" in src:
                    cc["exec_source"] = "Auto TP · Gemini 4"
                    cc["exit_type"] = "TAKE_PROFIT"
                    cc["status"] = "TAKE PROFIT"
                elif "manual_take_profit" in src:
                    cc["exec_source"] = "Manual TP · Dashboard"
                    cc["exit_type"] = "TAKE_PROFIT"
                    cc["status"] = "TAKE PROFIT"
                elif "watchdog_stop_loss" in src:
                    cc["exec_source"] = "Auto SL Darurat · Watchdog 30d"
                    cc["exit_type"] = "STOP_LOSS"
                    cc["status"] = "STOP LOSS"
                elif "auto_stop_loss" in src:
                    cc["exec_source"] = "Auto SL Darurat · Gemini 4"
                    cc["exit_type"] = "STOP_LOSS"
                    cc["status"] = "STOP LOSS"
                elif "manual_stop_loss" in src:
                    cc["exec_source"] = "Manual SL · Dashboard"
                    cc["exit_type"] = "STOP_LOSS"
                    cc["status"] = "STOP LOSS"
                if matched.get("icao") and matched.get("icao") != "-":
                    cc["icao"] = matched.get("icao")
            if not cc.get("exec_source"):
                et = str(cc.get("exit_type") or "")
                if et in ("SETTLED_WIN", "SETTLED_LOSS"):
                    cc["exec_source"] = "Resolusi Polymarket"
                else:
                    cc["exec_source"] = "Polymarket CLOB"
            enriched_closed.append(cc)

        out = dict(snap)
        out["closed_positions"] = enriched_closed
        out["combined_open_orders"] = combined_open
        out["bot_trade_history"] = bot_hist[:50]
        out["paper_balance_usd"] = round(self.paper_balance_usd, 2)
        out["mode"] = self.config.get("mode", "paper")
        return out

    def sync_wallet_now(self) -> Tuple[bool, str]:
        self.geoblock = check_polymarket_geoblock()
        creds = load_wallet_credentials()
        if not creds["configured"]:
            return False, "Secret wallet Polymarket belum dipasang di Secret Manager."
        ok, msg = self.live_client.connect()
        if ok:
            self._sync_clob_anti_double_buy()
            self.get_portfolio(force=True)
            self._backfill_live_trade_history()
            pv_txt = f" (+ posisi ${self.live_client.portfolio_value:.2f})" if self.live_client.portfolio_value else ""
            self._log("INFO", f"Sync wallet berhasil: saldo ${self.live_client.usdc_balance or 0:.2f} pUSD{pv_txt}")
        else:
            self._log("WARN", msg)
        return ok, msg

    def get_status(self) -> Dict[str, Any]:
        port = getattr(self, "_portfolio_cache", None)
        pnl_sum = (port or {}).get("pnl_summary") or {
            "unrealized_pnl_usd": 0.0,
            "unrealized_pnl_pct": 0.0,
            "realized_pnl_usd": 0.0,
            "cumulative_pnl_usd": 0.0,
            "cumulative_pnl_pct": 0.0,
            "active_cost_usd": 0.0,
            "active_value_usd": float(self.live_client.portfolio_value or 0.0),
            "total_cost_all_usd": 0.0,
            "cash_balance_usd": float(self.live_client.usdc_balance or 0.0),
            "total_equity_usd": float(self.live_client.usdc_balance or 0.0) + float(self.live_client.portfolio_value or 0.0),
            "active_count": 0,
            "closed_count": 0,
            "redeemable_count": 0,
        }
        with self._lock:
            cur_mode = self.config.get("mode", "paper")
            next_in = max(0, int(round(self.next_tick_epoch - time.time()))) if self.next_tick_epoch > 0 else 0
            creds = load_wallet_credentials()
            mode_open = [dict(o) for o in self.open_orders if o.get("mode", "paper") == cur_mode]
            if cur_mode == "live" and isinstance(port, dict):
                seen_oids = {str(o.get("order_id") or o.get("id") or "") for o in mode_open}
                for co in (port.get("clob_open_orders") or []):
                    coid = str(co.get("order_id") or co.get("id") or "")
                    if coid and coid not in seen_oids:
                        seen_oids.add(coid)
                        mode_open.append({
                            "order_id": coid,
                            "mode": "live",
                            "action": f"{co.get('side', 'BUY')} {co.get('outcome', '')}".strip(),
                            "bracket": co.get("outcome") or "-",
                            "icao": "CLOB",
                            "price": co.get("price", 0.0),
                            "cost_usd": co.get("remaining_usd", 0.0),
                            "created_at_wib": co.get("created_at_wib") or "-",
                            "order_style": co.get("order_type") or "GTC",
                            "status": "OPEN",
                        })
            wd_alive = bool(self._watchdog_thread and self._watchdog_thread.is_alive())
            wd_active = bool(
                wd_alive
                and self.config.get("watchdog_enabled", True)
                and cur_mode == "live"
                and self.config.get("auto_enabled")
                and self.config.get("auto_manage_positions", True)
                and not self.config.get("kill_switch")
                and self.live_client.connected
                and not self.geoblock.get("blocked")
            )
            return {
                "daemon_alive": bool(self._thread and self._thread.is_alive()),
                "is_ticking": self.is_ticking,
                "tick_count": self.tick_count,
                "last_tick_utc": self.last_tick_utc,
                "last_tick_wib": self.last_tick_wib,
                "last_tick_duration_sec": self.last_tick_duration_sec,
                "next_tick_in_sec": next_in,
                "config": dict(self.config),
                "watchdog": {
                    "alive": wd_alive,
                    "enabled": bool(self.config.get("watchdog_enabled", True)),
                    "active": wd_active,
                    "interval_sec": int(self.config.get("watchdog_interval_sec") or 30),
                    "tp_bid_threshold": float(self.config.get("watchdog_tp_bid_threshold") or 0.988),
                    "sl_drop_cents": float(self.config.get("watchdog_sl_drop_cents") or 0.06),
                    "checks_count": int(self._watchdog_checks),
                    "monitored_positions": int(self._watchdog_monitored_count),
                    "last_check_wib": self._watchdog_last_check_wib,
                    "instant_tp_count": int(self._watchdog_tp_count),
                    "emergency_sl_audits": int(self._watchdog_sl_audits),
                    "emergency_sl_execs": int(self._watchdog_sl_execs),
                    "last_event": self._watchdog_last_event,
                },
                "wallet": {
                    "configured": creds["configured"],
                    "missing_funder": creds["missing_funder"],
                    "connected": self.live_client.connected,
                    "signature_type": self.live_client.signature_type,
                    "funder_masked": self.live_client.funder_masked,
                    "signer_masked": self.live_client.signer_masked,
                    "usdc_balance": self.live_client.usdc_balance,
                    "portfolio_value": self.live_client.portfolio_value,
                    "usdc_allowance": self.live_client.usdc_allowance,
                    "last_balance_sync_utc": self.live_client.last_balance_sync_utc,
                    "last_error": self.live_client.last_error,
                },
                "persistence": self._gcs_store.status(),
                "pnl_summary": pnl_sum,
                "geoblock": dict(self.geoblock),
                "paper_balance_usd": round(self.paper_balance_usd, 2),
                "effective_bankroll_usd": round(self._effective_bankroll(refresh_live=False), 2),
                "max_position_pct": wb.clamp_max_position_pct(self.config.get("max_position_pct", 10.0)),
                "max_position_usd": round(
                    self._effective_bankroll(refresh_live=False)
                    * (wb.clamp_max_position_pct(self.config.get("max_position_pct", 10.0)) / 100.0),
                    2,
                ),
                "current_exposure_usd": self._current_open_exposure_usd(),
                "today_trades_count": self._today_trade_count(),
                "open_orders": mode_open,
                "trade_history": [t for t in self.trade_history if t.get("mode", "paper") == cur_mode][:40],
                "logs": list(self.logs[:40]),
                "last_scan_summary": dict(self.last_scan_summary),
            }
