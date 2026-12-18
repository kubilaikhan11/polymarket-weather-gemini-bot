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
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import weather_gemini_bot as wb

CLOB_HOST = "https://clob.polymarket.com"
CHAIN_ID = 137  # Polygon Mainnet
STATE_FILE = os.environ.get("BOT_STATE_FILE", "/tmp/poly_weather_autotrader_state.json")

VALID_MODES = ("paper", "live")
VALID_ORDER_STYLES = ("limit_instant", "maker_post_only")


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
    return max(tick, min(0.99, val))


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
    """Cek apakah IP server saat ini diizinkan trading oleh Polymarket CLOB."""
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
        return {
            "checked": False,
            "blocked": False,
            "country": "UNKNOWN",
            "region": "",
            "ip_ok": True,
            "error": str(exc)[:120],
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
        self._lock = threading.Lock()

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
            return bal, allow
        except Exception as exc:
            self.last_error = f"Gagal baca saldo pUSD: {str(exc)[:150]}"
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
                for page in self.client.list_activity(user=user_addr, page_size=50):
                    for a in (getattr(page, "items", None) or ()):
                        tp_raw = getattr(a, "type", "ACTIVITY")
                        tp_str = str(getattr(tp_raw, "value", tp_raw)).upper()
                        ts_obj = getattr(a, "timestamp", None)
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
                            "ts_wib": ts_wib,
                            "url": f"https://polymarket.com/event/{ev_slug}" if ev_slug else "",
                            "tx_hash": txh,
                            "tx_url": f"https://polygonscan.com/tx/{txh}" if txh else "",
                        })
                    if len(activities) >= 50:
                        break
            except Exception as exc:
                self.last_error = f"Gagal tarik riwayat aktivitas: {str(exc)[:140]}"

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
                            "created_at_wib": ct_wib,
                            "source": "CLOB_LIVE",
                        })
                    if len(clob_open) >= 100:
                        break
            except Exception:
                pass

            active_cost = round(sum(x["cost_usd"] for x in active_positions), 4)
            active_val = round(sum(x["current_value_usd"] for x in active_positions), 4)
            unr_total = round(sum(x["unrealized_pnl_usd"] for x in active_positions), 4)
            real_total = round(
                sum(x["realized_pnl_usd"] for x in active_positions)
                + sum(x["realized_pnl_usd"] for x in closed_positions),
                4,
            )
            cum_pnl = round(unr_total + real_total, 4)
            tot_cost_all = round(active_cost + sum(x["cost_usd"] for x in closed_positions), 4)
            unr_pct = round((unr_total / active_cost) * 100.0, 2) if active_cost > 0 else 0.0
            cum_pct = round((cum_pnl / tot_cost_all) * 100.0, 2) if tot_cost_all > 0 else 0.0
            cash_bal = round(float(self.usdc_balance or 0.0), 4)
            tot_eq = round(cash_bal + active_val, 4)
            redeem_cnt = sum(1 for x in active_positions if x["redeemable"])

            return {
                "connected": True,
                "active_positions": active_positions,
                "closed_positions": closed_positions,
                "clob_open_orders": clob_open,
                "activities": activities,
                "pnl_summary": {
                    "unrealized_pnl_usd": unr_total,
                    "unrealized_pnl_pct": unr_pct,
                    "realized_pnl_usd": real_total,
                    "cumulative_pnl_usd": cum_pnl,
                    "cumulative_pnl_pct": cum_pct,
                    "active_cost_usd": active_cost,
                    "active_value_usd": active_val,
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
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._on_scan_complete = on_scan_complete
        self.state_file = state_file

        # Konfigurasi default aman
        env_mode = os.environ.get("BOT_DEFAULT_MODE", "paper").strip().lower()
        if env_mode not in VALID_MODES:
            env_mode = "paper"
        env_auto = os.environ.get("BOT_AUTO_START", "true").strip().lower() in ("1", "true", "yes", "on")

        self.config: Dict[str, Any] = {
            "mode": "paper",  # Selalu mulai PAPER kecuali wallet siap & env/user aktifkan LIVE
            "auto_enabled": env_auto,
            "order_style": "limit_instant",  # "limit_instant" | "maker_post_only"
            "capital_usd": float(os.environ.get("BOT_CAPITAL_USD", "100")),
            "max_events": int(os.environ.get("BOT_MAX_EVENTS", "0")),  # 0 = SEMUA KOTA AKTIF
            "model": os.environ.get("GEMINI_MODEL", "gemini-4-carbon"),
            "scan_interval_sec": int(os.environ.get("BOT_SCAN_INTERVAL_SEC", "300")),
            "max_exposure_pct": 80.0,
            "max_daily_trades": 6,
            "order_ttl_sec": 900,  # 15 menit auto-cancel order menggantung
            "kill_switch": False,
        }

        self.paper_balance_usd: float = float(self.config["capital_usd"])
        self.open_orders: List[Dict[str, Any]] = []
        self.trade_history: List[Dict[str, Any]] = []
        self.purchased_keys_by_day: Dict[str, List[str]] = {}
        self.purchased_tokens_by_day: Dict[str, List[str]] = {}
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
        # Simpan JSON Lines di disk lokal untuk diagnostik
        try:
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

    def _save_state(self) -> None:
        with self._lock:
            payload = {
                "saved_at_utc": _utc_now_iso(),
                "config": self.config,
                "paper_balance_usd": round(self.paper_balance_usd, 4),
                "open_orders": self.open_orders,
                "trade_history": self.trade_history[:100],
                "purchased_keys_by_day": self.purchased_keys_by_day,
                "purchased_tokens_by_day": self.purchased_tokens_by_day,
                "logs": self.logs[:80],
            }
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_file)
        except Exception:
            pass

    def _load_state(self) -> None:
        if not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data.get("config"), dict):
                for k in self.config:
                    if k in data["config"]:
                        self.config[k] = data["config"][k]
            if data.get("paper_balance_usd") is not None:
                self.paper_balance_usd = float(data["paper_balance_usd"])
            if isinstance(data.get("open_orders"), list):
                self.open_orders = data["open_orders"]
            if isinstance(data.get("trade_history"), list):
                self.trade_history = data["trade_history"]
            if isinstance(data.get("purchased_keys_by_day"), dict):
                self.purchased_keys_by_day = data["purchased_keys_by_day"]
            if isinstance(data.get("purchased_tokens_by_day"), dict):
                self.purchased_tokens_by_day = data["purchased_tokens_by_day"]
            if isinstance(data.get("logs"), list):
                self.logs = data["logs"]
        except Exception:
            pass

    def _init_wallet_and_geo(self) -> None:
        self.geoblock = check_polymarket_geoblock()
        creds = load_wallet_credentials()
        if creds["configured"]:
            ok, msg = self.live_client.connect()
            self._log("INFO" if ok else "WARN", msg)
            if ok:
                self._sync_clob_anti_double_buy()
        else:
            self._log(
                "INFO",
                "Bot siap di mode PAPER (simulasi 24/7). Pasang secret Polymarket untuk mengaktifkan transaksi LIVE.",
            )

    def _sync_clob_anti_double_buy(self) -> None:
        """
        Tarik open orders & trades hari ini dari Polymarket CLOB agar state
        anti-double-buy tetap akurat meskipun container Cloud Run baru restart.
        """
        if not self.live_client.connected:
            return
        today = _today_utc()
        toks: Set[str] = set(self.purchased_tokens_by_day.get(today, []))

        live_open = self.live_client.get_open_orders()
        for o in live_open:
            aid = str(o.get("asset_id") or o.get("token_id") or "")
            if aid:
                toks.add(aid)

        recent_trades = self.live_client.get_recent_trades()
        now_ts = time.time()
        for t in recent_trades:
            aid = str(t.get("asset_id") or t.get("token_id") or "")
            ts_raw = t.get("match_time") or t.get("timestamp") or t.get("created_at")
            is_recent = True
            if ts_raw is not None:
                try:
                    tval = float(ts_raw)
                    if tval > 1e12:
                        tval /= 1000.0
                    is_recent = (now_ts - tval) <= 86400
                except (ValueError, TypeError):
                    is_recent = today in str(ts_raw)
            if aid and is_recent:
                toks.add(aid)

        with self._lock:
            self.purchased_tokens_by_day[today] = sorted(toks)
            # Bersihkan key hari-hari lama (> 3 hari)
            cutoff_days = sorted(self.purchased_tokens_by_day.keys())[-3:]
            self.purchased_tokens_by_day = {d: self.purchased_tokens_by_day[d] for d in cutoff_days}

    def start_daemon(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._daemon_loop, name="PolyWeather24x7Daemon", daemon=True)
        self._thread.start()
        self._log("INFO", f"Daemon Auto-Trader 24/7 dimulai (Mode: {self.config['mode'].upper()}, Interval: {self.config['scan_interval_sec']}d).")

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

    def _effective_bankroll(self) -> float:
        cfg_cap = float(self.config.get("capital_usd") or 100.0)
        if self.config.get("mode") == "live" and self.live_client.connected:
            bal = self.live_client.usdc_balance
            if bal is not None:
                return max(0.0, min(cfg_cap, bal))
        return max(0.0, self.paper_balance_usd)

    def _current_open_exposure_usd(self) -> float:
        mode = self.config.get("mode", "paper")
        today = _today_utc()
        total = 0.0
        with self._lock:
            for o in self.open_orders:
                if o.get("mode") == mode and o.get("status") == "OPEN":
                    total += float(o.get("cost_usd") or 0.0)
            for t in self.trade_history:
                if t.get("mode") == mode and t.get("day_utc") == today and t.get("status") == "FILLED":
                    total += float(t.get("cost_usd") or 0.0)
        return round(total, 2)

    def _today_trade_count(self) -> int:
        mode = self.config.get("mode", "paper")
        today = _today_utc()
        with self._lock:
            return sum(
                1 for t in self.trade_history
                if t.get("mode") == mode and t.get("day_utc") == today and t.get("status") in ("FILLED", "OPEN")
            )

    def _is_already_bought(self, order_key: str, token_id: str) -> bool:
        today = _today_utc()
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

    def _reconcile_open_orders(self, live_books_by_token: Dict[str, float]) -> None:
        """
        Cek status open orders (fill / TTL expired -> auto-cancel 15 menit).
        """
        now = time.time()
        ttl = max(120, int(self.config.get("order_ttl_sec") or 900))
        mode = self.config.get("mode", "paper")

        live_open_ids: Optional[Set[str]] = None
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
        with self._lock:
            still_open: List[Dict[str, Any]] = []
            for o in self.open_orders:
                if o.get("status") != "OPEN":
                    continue
                oid = str(o.get("order_id") or "")
                omode = o.get("mode", "paper")
                age = now - float(o.get("created_ts") or now)

                if omode == "live":
                    if live_open_ids is not None and oid and oid not in live_open_ids:
                        o["status"] = "FILLED"
                        o["filled_at_wib"] = _wib_now_str()
                        self.trade_history.insert(0, dict(o))
                        self._log("INFO", f"[LIVE TERISI] {o['event_title']} | {o['bracket']} {o['action']} @ ${o['price']:.3f} (${o['cost_usd']:.2f})")
                        changed = True
                        continue
                    if age >= ttl:
                        ok, msg = self.live_client.cancel_order(oid)
                        o["status"] = "CANCELED_TTL"
                        o["canceled_at_wib"] = _wib_now_str()
                        self.trade_history.insert(0, dict(o))
                        self._log("WARN", f"[LIVE AUTO-CANCEL {int(ttl/60)}m] {o['event_title']} ({o['bracket']}): {msg}")
                        changed = True
                        continue
                    still_open.append(o)
                else:
                    # Mode PAPER: cek apakah best_ask pasar menyentuh harga limit Maker kita
                    tid = str(o.get("token_id") or "")
                    mkt_ask = live_books_by_token.get(tid)
                    if mkt_ask is not None and mkt_ask > 0 and mkt_ask <= float(o["price"]):
                        o["status"] = "FILLED"
                        o["filled_at_wib"] = _wib_now_str()
                        self.trade_history.insert(0, dict(o))
                        self._log("INFO", f"[PAPER MAKER TERISI] {o['event_title']} | {o['bracket']} {o['action']} @ ${o['price']:.3f} (${o['cost_usd']:.2f})")
                        changed = True
                        continue
                    if age >= ttl:
                        # Kembalikan saldo paper yang tertahan
                        self.paper_balance_usd = round(self.paper_balance_usd + float(o.get("cost_usd") or 0.0), 4)
                        o["status"] = "CANCELED_TTL"
                        o["canceled_at_wib"] = _wib_now_str()
                        self.trade_history.insert(0, dict(o))
                        self._log("WARN", f"[PAPER AUTO-CANCEL {int(ttl/60)}m] {o['event_title']} ({o['bracket']}) tidak terisi — dana ${o['cost_usd']:.2f} dikembalikan.")
                        changed = True
                        continue
                    still_open.append(o)

            self.open_orders = still_open
            self.trade_history = self.trade_history[:100]

        if changed:
            self._save_state()

    def execute_pick(self, pick: Dict[str, Any], source: str = "auto") -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """
        Eksekusi 1 rekomendasi yang sudah lolos 8-Gate Firewall (baik auto 24/7 maupun klik manual dari web).
        """
        with self._lock:
            if self.config.get("kill_switch"):
                return False, "Kill Switch sedang AKTIF. Nonaktifkan Kill Switch dulu untuk transaksi.", None

            mode = self.config.get("mode", "paper")
            order_style = self.config.get("order_style", "limit_instant")
            max_exp_pct = float(self.config.get("max_exposure_pct") or 80.0)
            max_daily = int(self.config.get("max_daily_trades") or 6)

            token_id = str(pick.get("token_id") or "").strip()
            order_key = str(pick.get("order_key") or f"{pick.get('slug')}|{pick.get('target_date')}|{pick.get('bracket')}|{pick.get('action')}")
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

            if not token_id:
                return False, "Token ID CLOB tidak tersedia untuk market ini.", None
            if max_limit <= 0.05 or max_limit > 0.985 or best_ask <= 0.05 or best_ask > 0.985:
                return False, f"Harga tidak aman (best_ask ${best_ask:.3f}, max_limit ${max_limit:.3f}).", None
            if win_prob < 98.5:
                return False, f"Probabilitas {win_prob:.1f}% di bawah standar ketat 98.5%.", None

            # Cek Anti-Double-Buy
            if self._is_already_bought(order_key, token_id):
                return False, f"Anti-Double-Buy: '{bracket}' di event ini sudah dibeli/open hari ini.", None

            # Cek Max Daily Trades
            if self._today_trade_count() >= max_daily:
                return False, f"Batas maksimum transaksi harian tercapai ({max_daily} transaksi/hari).", None

            # Cek Saldo & Global Exposure Cap
            if mode == "live":
                if not self.live_client.connected:
                    ok_c, msg_c = self.live_client.connect()
                    if not ok_c:
                        return False, f"Wallet LIVE belum terhubung: {msg_c}", None
                if self.geoblock.get("blocked"):
                    return False, f"Geo-blocked oleh Polymarket ({self.geoblock.get('country')}).", None
                self.live_client.refresh_balance()
                avail_bal = float(self.live_client.usdc_balance or 0.0)
                bankroll_base = min(float(self.config.get("capital_usd") or 100.0), avail_bal + self._current_open_exposure_usd())
            else:
                avail_bal = float(self.paper_balance_usd)
                bankroll_base = float(self.config.get("capital_usd") or 100.0)

            current_exp = self._current_open_exposure_usd()
            max_exp_usd = round(bankroll_base * (max_exp_pct / 100.0), 2)
            rem_exp_usd = max(0.0, round(max_exp_usd - current_exp, 2))

            buy_usd = min(rec_usd, avail_bal, rem_exp_usd)
            if buy_usd < 5.0:
                return (
                    False,
                    f"Dana/kuota eksposur tidak cukup (tersisa ${buy_usd:.2f}; saldo ${avail_bal:.2f}, eksposur ${current_exp:.2f}/${max_exp_usd:.2f}).",
                    None,
                )

            # Tentukan harga & gaya order
            post_only = (order_style == "maker_post_only")
            if post_only:
                raw_price = min(max_limit, max(0.05, best_ask - tick_size))
                exec_price = round_to_tick(raw_price, tick_size)
            else:
                raw_price = min(max_limit, 0.985, max(best_ask, vwap_price))
                exec_price = round_to_tick(raw_price, tick_size)

            shares = round(buy_usd / exec_price, 2)
            if shares < min_order_size:
                needed_usd = round(min_order_size * exec_price, 2)
                if needed_usd <= min(avail_bal, rem_exp_usd, float(pick.get("alloc_cap_usd") or rec_usd)):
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
                # Di PAPER mode: limit_instant dianggap langsung terisi pada VWAP/exec_price; maker_post_only masuk antrian OPEN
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
                "lock_verified": pick.get("lock_verified") or "",
                "win_probability_pct": win_prob,
                "price": exec_price,
                "shares": shares,
                "cost_usd": actual_cost,
                "est_profit_usd": est_profit,
                "status": "FILLED" if is_filled_now else "OPEN",
            }

            self._mark_bought(order_key, token_id)
            if is_filled_now:
                order_rec["filled_at_wib"] = _wib_now_str()
                self.trade_history.insert(0, order_rec)
                self.trade_history = self.trade_history[:100]
            else:
                self.open_orders.insert(0, order_rec)

            style_lbl = "MAKER 0% FEE" if post_only else "LIMIT INSTANT"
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

    def run_single_tick(self, trigger: str = "daemon_24x7") -> Dict[str, Any]:
        """
        Jalankan 1 siklus lengkap:
          1. Scan live SEMUA kota aktif (METAR + Ensemble ECMWF/GFS + CLOB Orderbook + Gemini 4 + 8-Gate Firewall)
          2. Reconcile open orders (cek fill / auto-cancel TTL 15 menit)
          3. Eksekusi otomatis pick yang LOLOS 8-Gate Firewall jika `auto_enabled=True` & `kill_switch=False`
          4. Rekam audit log terstruktur (SCAN, GEMINI, FIREWALL, DECISION, ORDER, ERROR)
        """
        if not self._tick_lock.acquire(blocking=False):
            return {"ok": False, "skipped": True, "reason": "Siklus scan sedang berjalan."}

        t0 = time.time()
        self.is_ticking = True
        try:
            mode = self.config.get("mode", "paper")
            if mode == "live" and self.live_client.connected:
                self.live_client.refresh_balance()
                self._sync_clob_anti_double_buy()

            eff_cap = max(10.0, float(self.config.get("capital_usd") or 100.0))
            if mode == "live" and self.live_client.connected and self.live_client.usdc_balance is not None:
                total_acct = self.live_client.usdc_balance + self._current_open_exposure_usd()
                if total_acct >= 10.0:
                    eff_cap = min(eff_cap, round(total_acct, 2))

            max_events = int(self.config.get("max_events") if self.config.get("max_events") is not None else 0)
            model = str(self.config.get("model") or "gemini-4-carbon")

            dataset = wb.collect_weather_intelligence(max_events=max_events, budget_usd=eff_cap)
            gemini_enabled = bool(os.environ.get("GEMINI_API_KEY", "").strip())
            gemini_res = wb.call_gemini_analyzer(dataset, model=model) if gemini_enabled else None

            # Audit log hasil Gemini & error API (jika ada)
            if gemini_res and gemini_res.get("error"):
                self._log(
                    "ERROR",
                    f"Gemini API gagal pada siklus #{self.tick_count + 1}: {gemini_res.get('error')}",
                    category="GEMINI",
                    detail={"model": model, "error": gemini_res.get("error"), "trigger": trigger},
                )
            elif gemini_res:
                rej_picks = gemini_res.get("rejected_picks") or []
                if rej_picks:
                    self._log(
                        "FIREWALL",
                        f"8-Gate Firewall memblokir {len(rej_picks)} kandidat berisiko pada siklus #{self.tick_count + 1}.",
                        category="FIREWALL",
                        detail={"rejected_picks": rej_picks, "model_used": gemini_res.get("model_used")},
                    )
                if not gemini_res.get("skipped_gemini"):
                    self._log(
                        "DECISION",
                        f"Audit Gemini ({gemini_res.get('model_used', model)}): {len(gemini_res.get('top_picks') or [])} lolos 8-Gate, {len(rej_picks)} ditolak.",
                        category="GEMINI",
                        detail={
                            "model_used": gemini_res.get("model_used"),
                            "mature_audited_count": gemini_res.get("mature_audited_count"),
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
                        },
                    )

            # Kumpulkan harga ask live per token untuk reconcile PAPER Maker order
            live_asks: Dict[str, float] = {}
            for ev in dataset.get("events", []):
                for b in ev.get("brackets", []):
                    if b.get("yes_token_id"):
                        live_asks[str(b["yes_token_id"])] = float(b.get("yes_ask") or 0.0)
                    if b.get("no_token_id"):
                        live_asks[str(b["no_token_id"])] = float(b.get("no_ask") or 0.0)

            self._reconcile_open_orders(live_asks)

            top_picks = (gemini_res or {}).get("top_picks") or []
            executed: List[Dict[str, Any]] = []
            skipped_reasons: List[str] = []

            if self.config.get("auto_enabled") and not self.config.get("kill_switch"):
                for p in top_picks:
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
                    "events_analyzed": dataset.get("events_analyzed", 0),
                    "mature_events_count": dataset.get("mature_events_count", 0),
                    "high_prob_bets_count": dataset.get("high_prob_bets_count", 0),
                    "top_picks_count": len(top_picks),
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
            self._log(
                "INFO",
                f"Siklus #{self.tick_count} ({trigger}): {ev_n} kota dipindai (matang: {mat}, detektor: {dataset.get('high_prob_bets_count', 0)}), "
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
            if "max_daily_trades" in patch:
                self.config["max_daily_trades"] = max(1, min(20, int(patch["max_daily_trades"])))
            if "scan_interval_sec" in patch:
                self.config["scan_interval_sec"] = max(120, min(1800, int(patch["scan_interval_sec"])))
            if "max_events" in patch:
                mv = int(patch["max_events"])
                self.config["max_events"] = 0 if mv <= 0 else max(10, min(500, mv))
            if "model" in patch and str(patch["model"]).strip():
                self.config["model"] = str(patch["model"]).strip()

            self._save_state()
            ev_lbl = "SEMUA" if self.config["max_events"] == 0 else str(self.config["max_events"])
            self._log(
                "INFO",
                f"Konfigurasi diperbarui: mode={self.config['mode'].upper()}, auto={self.config['auto_enabled']}, "
                f"order={self.config['order_style']}, kota={ev_lbl}, modal=${self.config['capital_usd']:.0f}, "
                f"max_exp={self.config['max_exposure_pct']:.0f}%, interval={int(self.config['scan_interval_sec']/60)}m.",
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

        # Gabungkan open orders CLOB live + open orders lokal (PAPER) tanpa duplikat ID
        with self._lock:
            seen_ids = {str(o.get("order_id") or o.get("id")) for o in snap.get("clob_open_orders", [])}
            combined_open = list(snap.get("clob_open_orders", []))
            for o in self.open_orders:
                oid = str(o.get("order_id") or "")
                if oid and oid not in seen_ids:
                    combined_open.append(dict(o))
                    seen_ids.add(oid)
            bot_hist = list(self.trade_history[:50])

        out = dict(snap)
        out["combined_open_orders"] = combined_open
        out["bot_trade_history"] = bot_hist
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
            next_in = max(0, int(round(self.next_tick_epoch - time.time()))) if self.next_tick_epoch > 0 else 0
            creds = load_wallet_credentials()
            return {
                "daemon_alive": bool(self._thread and self._thread.is_alive()),
                "is_ticking": self.is_ticking,
                "tick_count": self.tick_count,
                "last_tick_utc": self.last_tick_utc,
                "last_tick_wib": self.last_tick_wib,
                "last_tick_duration_sec": self.last_tick_duration_sec,
                "next_tick_in_sec": next_in,
                "config": dict(self.config),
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
                "pnl_summary": pnl_sum,
                "geoblock": dict(self.geoblock),
                "paper_balance_usd": round(self.paper_balance_usd, 2),
                "current_exposure_usd": self._current_open_exposure_usd(),
                "today_trades_count": self._today_trade_count(),
                "open_orders": list(self.open_orders),
                "trade_history": list(self.trade_history[:40]),
                "logs": list(self.logs[:40]),
                "last_scan_summary": dict(self.last_scan_summary),
            }
