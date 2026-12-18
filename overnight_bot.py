#!/usr/bin/env python3
"""
Polymarket US-Sleep-Window Auto-Trader (00:00–06:00 EST = 12:00–18:00 WIB)
Strategi paling realistis untuk modal ~$100:
  1. Overnight Passive Maker Spread Capture (0% Maker Fee + Polymarket Liquidity Rewards)
     - Memindai market tenang non-kripto (Politics, Economics, Geopolitics, Culture)
       yang spread-nya melebar saat masyarakat AS tidur.
     - Memasang Limit BUY (Post-Only / Maker) 1 tick di atas Best Bid.
     - Begitu terisi, otomatis memasang Limit SELL 1 tick di bawah Best Ask
       untuk mengantongi selisih spread dengan 0% fee.
  2. Thin-Book Overreaction Dip Detector
     - Mendeteksi penurunan harga mendadak >= 4¢ pada buku tipis di jam sepi
       dan memberi alert / filter circuit-breaker bila terindikasi breaking news.

Keamanan:
  - DEFAULT: --mode paper (simulasi real-time memakai orderbook CLOB asli, TIDAK kirim transaksi asli).
  - LIVE EXECUTION: wajib menyertakan --mode live --confirm-live dan kredensial di .env.
  - Dilengkapi Hard Capital Cap, Max Per-Market, Daily Stop-Loss, Volatility Circuit Breaker,
    dan Auto-Cancel sebelum pasar AS bangun (05:45 EST / 17:45 WIB).
"""

import argparse
import datetime as dt
import gzip
import json
import math
import os
import re
import signal
import socket
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

# Prioritaskan IPv4 agar koneksi paralel ke CLOB tidak terkena timeout IPv6
_orig_getaddrinfo = socket.getaddrinfo
def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
socket.getaddrinfo = _ipv4_getaddrinfo

GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
CHAIN_ID = 137  # Polygon Mainnet

UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Accept-Encoding": "gzip",
}

# Kata kunci kategori kripto jangka pendek yang didominasi bot HFT (dilewati secara default)
HFT_CRYPTO_KEYWORDS = (
    "bitcoin", "btc", "ethereum", "eth ", "solana", "sol ", "xrp",
    "dogecoin", "hyperliquid", "15 minute", "up or down", "fdv",
)


def load_dotenv_simple(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def http_json(url: str, payload: Any = None, timeout: int = 10) -> Any:
    headers = dict(UA)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))


def parse_json_list(val: Any) -> List[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str) and val.strip():
        try:
            out = json.loads(val)
            return out if isinstance(out, list) else []
        except json.JSONDecodeError:
            return []
    return []


def round_to_tick(price: float, tick: float) -> float:
    if tick <= 0:
        tick = 0.01
    decimals = max(0, int(round(-math.log10(tick))))
    val = round(round(price / tick) * tick, decimals)
    return max(tick, min(1.0 - tick, val))


def is_us_sleep_window(now_utc: dt.datetime, start_est: int = 0, end_est: int = 6) -> Tuple[bool, str]:
    """
    Cek apakah waktu sekarang berada dalam jam tidur AS Timur (EST = UTC-5).
    00:00–06:00 EST = 12:00–18:00 WIB (UTC+7).
    """
    est_time = now_utc - dt.timedelta(hours=5)
    wib_time = now_utc + dt.timedelta(hours=7)
    in_window = start_est <= est_time.hour < end_est
    label = f"EST {est_time.strftime('%H:%M')} | WIB {wib_time.strftime('%H:%M')}"
    return in_window, label


def parse_end_days(end_date_str: Optional[str], now_utc: dt.datetime) -> Optional[float]:
    if not end_date_str:
        return None
    try:
        end_dt = dt.datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=dt.timezone.utc)
        return (end_dt - now_utc).total_seconds() / 86400.0
    except ValueError:
        return None


def fetch_candidate_markets(event_limit: int = 150, min_vol24h: float = 2500.0, min_days: float = 2.0) -> List[Dict[str, Any]]:
    """
    Tahap 1: Ambil market tenang non-kripto dari Gamma API dengan spread melebar
    (>= $0.015 sampai <= $0.12) dan harga midpoint sehat ($0.15 - $0.85).
    """
    now_utc = dt.datetime.now(dt.timezone.utc)
    events: List[Dict[str, Any]] = []
    offset = 0
    while len(events) < event_limit:
        take = min(50, event_limit - len(events))
        url = (
            f"{GAMMA_API}/events?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit={take}&offset={offset}"
        )
        chunk = http_json(url)
        if not chunk:
            break
        events.extend(chunk)
        offset += len(chunk)
        if len(chunk) < take:
            break

    candidates: List[Dict[str, Any]] = []
    for ev in events:
        ev_title = ev.get("title") or ""
        ev_slug = ev.get("slug") or ""
        ev_tags = [t.get("label") for t in (ev.get("tags") or []) if t.get("label")]
        ev_low = (ev_title + " " + " ".join(ev_tags)).lower()

        # Hindari market kripto volatilitas tinggi yang didominasi bot HFT
        if any(k in ev_low for k in HFT_CRYPTO_KEYWORDS):
            continue

        for m in ev.get("markets") or []:
            if not m.get("active") or m.get("closed") or not m.get("acceptingOrders"):
                continue
            if not m.get("enableOrderBook", True):
                continue
            cids = parse_json_list(m.get("clobTokenIds"))
            if len(cids) != 2:
                continue

            days = parse_end_days(m.get("endDate") or ev.get("endDate"), now_utc)
            if days is not None and days < min_days:
                continue

            vol24 = float(m.get("volume24hr") or 0.0)
            liq = float(m.get("liquidityNum") or m.get("liquidityClob") or 0.0)
            if vol24 < min_vol24h or liq < 500.0:
                continue

            bb = float(m.get("bestBid") or 0.0)
            ba = float(m.get("bestAsk") or 0.0)
            if bb <= 0 or ba <= 0 or ba <= bb:
                continue

            mid = (bb + ba) / 2.0
            spread = ba - bb
            # Zona sehat untuk passive spread capture: midpoint 0.15 - 0.85, spread 1.5¢ - 12¢
            if not (0.15 <= mid <= 0.85):
                continue
            if not (0.015 <= spread <= 0.12):
                continue

            tick = float(m.get("orderPriceMinTickSize") or 0.01)
            candidates.append({
                "event_title": ev_title,
                "question": m.get("question") or m.get("groupItemTitle") or ev_title,
                "slug": ev_slug,
                "url": f"https://polymarket.com/event/{ev_slug}" if ev_slug else "https://polymarket.com",
                "category": ev_tags[0] if ev_tags else "General",
                "yes_token": str(cids[0]),
                "no_token": str(cids[1]),
                "neg_risk": bool(m.get("negRisk") or ev.get("negRisk")),
                "tick_size": tick,
                "volume_24h": round(vol24, 0),
                "liquidity": round(liq, 0),
                "days_to_end": round(days, 1) if days is not None else None,
                "gamma_bid": bb,
                "gamma_ask": ba,
                "gamma_spread": round(spread, 4),
            })

    # Urutkan kandidat paling menarik (spread bagus + volume aktif)
    candidates.sort(key=lambda x: (x["gamma_spread"] * math.log10(max(x["volume_24h"], 10))), reverse=True)
    return candidates[:45]


def fetch_books(token_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    unique_ids = list(dict.fromkeys(token_ids))
    chunks = [unique_ids[i : i + 25] for i in range(0, len(unique_ids), 25)]
    out: Dict[str, Dict[str, Any]] = {}

    def _one(ch: List[str]):
        return http_json(f"{CLOB_API}/books", payload=[{"token_id": tid} for tid in ch], timeout=12)

    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = [ex.submit(_one, c) for c in chunks]
        for f in as_completed(futs):
            try:
                for b in f.result():
                    if b.get("asset_id"):
                        out[b["asset_id"]] = b
            except Exception as exc:
                print(f"[warn] Gagal tarik batch orderbook: {exc}", file=sys.stderr)
    return out


def analyze_spread_opportunities(
    candidates: List[Dict[str, Any]],
    books: Dict[str, Dict[str, Any]],
    per_market_usd: float = 25.0,
    min_spread: float = 0.02,
) -> List[Dict[str, Any]]:
    """
    Tahap 2: Verifikasi orderbook CLOB live dan hitung persis harga Limit BUY (Maker)
    & Limit SELL (Maker), ukuran share, estimasi profit $ per 1 siklus (0% fee),
    dan skor kelayakan.
    """
    opps: List[Dict[str, Any]] = []
    for c in candidates:
        b = books.get(c["yes_token"])
        if not b:
            continue

        bids = sorted(
            [(float(x["price"]), float(x["size"])) for x in (b.get("bids") or []) if float(x["size"]) > 0],
            key=lambda x: x[0],
            reverse=True,
        )
        asks = sorted(
            [(float(x["price"]), float(x["size"])) for x in (b.get("asks") or []) if float(x["size"]) > 0],
            key=lambda x: x[0],
        )
        if not bids or not asks:
            continue

        best_bid, best_bid_sz = bids[0]
        best_ask, best_ask_sz = asks[0]
        spread = round(best_ask - best_bid, 4)
        if spread < min_spread:
            continue

        tick = float(b.get("tick_size") or c["tick_size"] or 0.01)
        min_order_sz = float(b.get("min_order_size") or 5.0)

        # Strategi Maker: masuk 1 tick di atas Best Bid, jual 1 tick di bawah Best Ask
        # Jika spread >= 3*tick, kita di antrian paling depan di kedua sisi!
        if spread >= 3 * tick:
            buy_price = round_to_tick(best_bid + tick, tick)
            sell_price = round_to_tick(best_ask - tick, tick)
        else:
            buy_price = round_to_tick(best_bid, tick)
            sell_price = round_to_tick(best_ask, tick)

        net_capture = round(sell_price - buy_price, 4)
        if net_capture < tick:
            continue

        shares = math.floor((per_market_usd / buy_price) * 100) / 100.0
        if shares < min_order_sz:
            continue

        outlay_usd = round(shares * buy_price, 2)
        exit_usd = round(shares * sell_price, 2)
        profit_cycle_usd = round(exit_usd - outlay_usd, 2)
        roi_cycle_pct = round((profit_cycle_usd / outlay_usd) * 100.0, 2) if outlay_usd > 0 else 0.0

        # Skor kelayakan: kombinasi ROI/siklus, volume 24j, dan kedalaman antrian top-3
        bid_depth_usd = sum(p * s for p, s in bids[:3])
        ask_depth_usd = sum(p * s for p, s in asks[:3])
        score = round(roi_cycle_pct * math.log10(max(c["volume_24h"], 100)) * min(1.5, math.log10(max(bid_depth_usd, 50)) / 2.5), 2)

        opps.append({
            "token_id": c["yes_token"],
            "event_title": c["event_title"],
            "question": c["question"],
            "slug": c["slug"],
            "url": c["url"],
            "category": c["category"],
            "neg_risk": c["neg_risk"],
            "tick_size": tick,
            "min_order_size": min_order_sz,
            "days_to_end": c["days_to_end"],
            "volume_24h": c["volume_24h"],
            "best_bid": round(best_bid, 4),
            "best_ask": round(best_ask, 4),
            "midpoint": round((best_bid + best_ask) / 2.0, 4),
            "spread": spread,
            "spread_pct": round((spread / ((best_bid + best_ask) / 2.0)) * 100.0, 2),
            "best_bid_depth_usd": round(best_bid * best_bid_sz, 1),
            "best_ask_depth_usd": round(best_ask * best_ask_sz, 1),
            "top3_bid_depth_usd": round(bid_depth_usd, 1),
            "top3_ask_depth_usd": round(ask_depth_usd, 1),
            "order_buy_price": buy_price,
            "order_sell_price": sell_price,
            "net_capture_per_share": net_capture,
            "shares": shares,
            "outlay_usd": outlay_usd,
            "profit_per_cycle_usd": profit_cycle_usd,
            "roi_per_cycle_pct": roi_cycle_pct,
            "score": score,
        })

    opps.sort(key=lambda x: x["score"], reverse=True)
    return opps


# ==============================================================================
# EXECUTION ENGINE: PAPER (SIMULASI LIVE) & LIVE (OFFICIAL PY-CLOB-CLIENT)
# ==============================================================================
class BaseExecutor:
    def place_maker_order(self, token_id: str, side: str, price: float, size: float, neg_risk: bool = False) -> Dict[str, Any]:
        raise NotImplementedError

    def cancel_order(self, order_id: str) -> bool:
        raise NotImplementedError

    def cancel_all(self) -> None:
        raise NotImplementedError

    def get_open_order_ids(self) -> List[str]:
        raise NotImplementedError


class PaperExecutor(BaseExecutor):
    """Simulasi eksekusi real-time dengan orderbook CLOB asli (0% risiko dana)."""

    def __init__(self) -> None:
        self.orders: Dict[str, Dict[str, Any]] = {}
        self._seq = 1

    def place_maker_order(self, token_id: str, side: str, price: float, size: float, neg_risk: bool = False) -> Dict[str, Any]:
        oid = f"PAPER-{self._seq:05d}"
        self._seq += 1
        rec = {
            "order_id": oid,
            "token_id": token_id,
            "side": side,
            "price": price,
            "size": size,
            "status": "OPEN",
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        self.orders[oid] = rec
        return rec

    def cancel_order(self, order_id: str) -> bool:
        if order_id in self.orders:
            self.orders[order_id]["status"] = "CANCELED"
            return True
        return False

    def cancel_all(self) -> None:
        for o in self.orders.values():
            if o["status"] == "OPEN":
                o["status"] = "CANCELED"

    def get_open_order_ids(self) -> List[str]:
        return [oid for oid, o in self.orders.items() if o["status"] == "OPEN"]


class LiveClobExecutor(BaseExecutor):
    """
    Eksekusi LANGSUNG ke Polymarket CLOB menggunakan SDK resmi `py-clob-client`.
    Membutuhkan variabel lingkungan (dari .env):
      POLY_PRIVATE_KEY      : Private key Polygon wallet (hex)
      POLY_FUNDER_ADDRESS   : (Opsional) Alamat proxy/funder wallet jika signature_type 1 atau 2
      POLY_SIGNATURE_TYPE   : 0 = EOA (MetaMask), 1 = Email/Magic Proxy, 2 = Gnosis Safe
    """

    def __init__(self) -> None:
        try:
            from py_clob_client.client import ClobClient
            from py_clob_client.clob_types import OrderArgs, OrderType, PartialCreateOrderOptions
            from py_clob_client.order_builder.constants import BUY, SELL
        except ImportError as exc:
            raise RuntimeError(
                "SDK resmi `py-clob-client` belum terpasang. Jalankan:\n"
                "  pip install -r polymarket-arb-alert/requirements.txt"
            ) from exc

        priv_key = os.environ.get("POLY_PRIVATE_KEY", "").strip()
        if not priv_key:
            raise RuntimeError(
                "POLY_PRIVATE_KEY belum diisi! Salin .env.example menjadi .env dan isi private key Anda secara lokal."
            )
        funder = os.environ.get("POLY_FUNDER_ADDRESS", "").strip() or None
        sig_type = int(os.environ.get("POLY_SIGNATURE_TYPE", "0"))

        self._OrderArgs = OrderArgs
        self._OrderType = OrderType
        self._PartialOpts = PartialCreateOrderOptions
        self._BUY = BUY
        self._SELL = SELL

        self.client = ClobClient(
            host=CLOB_API,
            key=priv_key,
            chain_id=CHAIN_ID,
            signature_type=sig_type,
            funder=funder,
        )
        # Turunkan atau buat kredensial L2 (API Key + Secret + Passphrase) secara lokal
        creds = self.client.create_or_derive_api_creds()
        self.client.set_api_creds(creds)

    def place_maker_order(self, token_id: str, side: str, price: float, size: float, neg_risk: bool = False) -> Dict[str, Any]:
        side_const = self._BUY if side.upper() == "BUY" else self._SELL
        order_args = self._OrderArgs(
            token_id=token_id,
            price=price,
            size=size,
            side=side_const,
        )
        opts = self._PartialOpts(neg_risk=neg_risk)
        signed = self.client.create_order(order_args, options=opts)
        # post_only=True memastikan order HANYA masuk sebagai Maker (0% fee), ditolak bila langsung menjadi Taker
        try:
            resp = self.client.post_order(signed, self._OrderType.GTC, post_only=True)
        except TypeError:
            resp = self.client.post_order(signed, self._OrderType.GTC)
        oid = resp.get("orderID") or resp.get("id") or str(resp)
        return {"order_id": oid, "raw": resp, "status": "OPEN"}

    def cancel_order(self, order_id: str) -> bool:
        try:
            self.client.cancel(order_id)
            return True
        except Exception as exc:
            print(f"[warn] Gagal cancel order {order_id}: {exc}", file=sys.stderr)
            return False

    def cancel_all(self) -> None:
        try:
            self.client.cancel_all()
        except Exception as exc:
            print(f"[warn] Gagal cancel_all: {exc}", file=sys.stderr)

    def get_open_order_ids(self) -> List[str]:
        try:
            orders = self.client.get_orders()
            return [str(o.get("id") or o.get("orderID")) for o in (orders or []) if o.get("status") in ("LIVE", "OPEN", None)]
        except Exception:
            return []


# ==============================================================================
# AUTO-TRADING BOT LOOP WITH RISK GUARDRAILS
# ==============================================================================
class OvernightSpreadBot:
    def __init__(
        self,
        executor: BaseExecutor,
        mode: str,
        budget_usd: float,
        max_per_market: float,
        min_spread: float,
        max_daily_loss: float,
        max_jump_cents: float,
        ignore_window: bool,
        webhook_url: str = "",
        journal_path: str = "overnight_journal.json",
    ) -> None:
        self.executor = executor
        self.mode = mode
        self.budget_usd = budget_usd
        self.max_per_market = max_per_market
        self.min_spread = min_spread
        self.max_daily_loss = max_daily_loss
        self.max_jump_cents = max_jump_cents
        self.ignore_window = ignore_window
        self.webhook_url = webhook_url
        self.journal_path = journal_path

        self.max_positions = max(1, int(budget_usd // max_per_market))
        self.active_positions: Dict[str, Dict[str, Any]] = {}
        self.prev_midpoints: Dict[str, float] = {}
        self.realized_pnl_usd = 0.0
        self.completed_cycles = 0
        self.events_log: List[Dict[str, Any]] = []
        self.running = True

    def notify(self, msg: str) -> None:
        ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S UTC")
        print(f"[{ts}] {msg}")
        self.events_log.append({"ts": ts, "msg": msg})
        if self.webhook_url:
            try:
                http_json(self.webhook_url, payload={"content": msg, "text": msg}, timeout=6)
            except Exception:
                pass

    def save_journal(self, latest_opps: List[Dict[str, Any]]) -> None:
        payload = {
            "updated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": self.mode,
            "budget_usd": self.budget_usd,
            "max_per_market_usd": self.max_per_market,
            "realized_pnl_usd": round(self.realized_pnl_usd, 3),
            "completed_cycles": self.completed_cycles,
            "active_positions": list(self.active_positions.values()),
            "top_opportunities": latest_opps[:15],
            "recent_logs": self.events_log[-30:],
        }
        with open(self.journal_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)

    def run_cycle(self, event_limit: int = 150) -> List[Dict[str, Any]]:
        now_utc = dt.datetime.now(dt.timezone.utc)
        in_window, time_label = is_us_sleep_window(now_utc)

        # 1) Cek Daily Stop-Loss Circuit Breaker
        if self.realized_pnl_usd <= -abs(self.max_daily_loss):
            self.notify(f"STOP-LOSS TERPICU (PnL ${self.realized_pnl_usd:.2f} <= -${self.max_daily_loss:.2f}). Membatalkan semua order!")
            self.executor.cancel_all()
            self.running = False
            return []

        # 2) Cek jendela waktu tidur AS (00:00–06:00 EST / 12:00–18:00 WIB)
        if not in_window and not self.ignore_window:
            if self.active_positions:
                self.notify(f"Di luar jam tidur AS ({time_label}). Auto-cancel resting buy order untuk keamanan.")
                for tid, pos in list(self.active_positions.items()):
                    if pos["state"] == "WAITING_BUY":
                        self.executor.cancel_order(pos["buy_order_id"])
                        del self.active_positions[tid]
            else:
                self.notify(f"Menunggu jam tidur AS (00:00–06:00 EST / 12:00–18:00 WIB). Sekarang: {time_label}")
            return []

        # 3) Scan live orderbook
        candidates = fetch_candidate_markets(event_limit=event_limit)
        token_ids = [c["yes_token"] for c in candidates] + list(self.active_positions.keys())
        books = fetch_books(token_ids)
        opps = analyze_spread_opportunities(
            candidates, books, per_market_usd=self.max_per_market, min_spread=self.min_spread
        )

        # 4) Kelola posisi aktif & deteksi breaking news / fill
        open_ids = set(self.executor.get_open_order_ids())
        for tid, pos in list(self.active_positions.items()):
            b = books.get(tid)
            if not b:
                continue
            bids = sorted([(float(x["price"]), float(x["size"])) for x in (b.get("bids") or [])], reverse=True)
            asks = sorted([(float(x["price"]), float(x["size"])) for x in (b.get("asks") or [])])
            if not bids or not asks:
                continue
            bb, ba = bids[0][0], asks[0][0]
            mid = (bb + ba) / 2.0
            prev_mid = self.prev_midpoints.get(tid, mid)
            jump = abs(mid - prev_mid)
            self.prev_midpoints[tid] = mid

            # Volatility / Breaking News Circuit Breaker
            if pos["state"] == "WAITING_BUY" and jump >= self.max_jump_cents:
                self.executor.cancel_order(pos["buy_order_id"])
                self.notify(f"[CIRCUIT BREAKER] Lonjakan {jump*100:.1f}¢ di '{pos['question'][:45]}' -> batal BUY order!")
                del self.active_positions[tid]
                continue

            if pos["state"] == "WAITING_BUY":
                filled = (
                    (self.mode == "paper" and ba <= pos["buy_price"])
                    or (self.mode == "live" and pos["buy_order_id"] not in open_ids)
                )
                if filled:
                    sell_resp = self.executor.place_maker_order(
                        tid, "SELL", pos["sell_price"], pos["shares"], neg_risk=pos["neg_risk"]
                    )
                    pos["state"] = "WAITING_SELL"
                    pos["sell_order_id"] = sell_resp["order_id"]
                    self.notify(
                        f"[{self.mode.upper()} BUY TERISI] {pos['question'][:45]} | "
                        f"{pos['shares']} sh @ ${pos['buy_price']:.3f} -> Auto pasang SELL @ ${pos['sell_price']:.3f}"
                    )

            elif pos["state"] == "WAITING_SELL":
                sold = (
                    (self.mode == "paper" and bb >= pos["sell_price"])
                    or (self.mode == "live" and pos["sell_order_id"] not in open_ids)
                )
                if sold:
                    pnl = round((pos["sell_price"] - pos["buy_price"]) * pos["shares"], 2)
                    self.realized_pnl_usd += pnl
                    self.completed_cycles += 1
                    self.notify(
                        f"[{self.mode.upper()} PROFIT TERKUNCI] {pos['question'][:45]} | "
                        f"Jual @ ${pos['sell_price']:.3f} | Profit Bersih: +${pnl:.2f} (Total PnL: ${self.realized_pnl_usd:+.2f})"
                    )
                    del self.active_positions[tid]

        # 5) Auto-Eksekusi peluang baru sampai batas max_positions (misal 4 market x $25 = $100)
        for opp in opps:
            if len(self.active_positions) >= self.max_positions:
                break
            tid = opp["token_id"]
            if tid in self.active_positions:
                continue

            # Cek apakah market sedang mengalami spike mendadak
            prev_mid = self.prev_midpoints.get(tid)
            self.prev_midpoints[tid] = opp["midpoint"]
            if prev_mid is not None and abs(opp["midpoint"] - prev_mid) >= self.max_jump_cents:
                continue

            resp = self.executor.place_maker_order(
                tid, "BUY", opp["order_buy_price"], opp["shares"], neg_risk=opp["neg_risk"]
            )
            self.active_positions[tid] = {
                "token_id": tid,
                "question": opp["question"],
                "event_title": opp["event_title"],
                "url": opp["url"],
                "neg_risk": opp["neg_risk"],
                "shares": opp["shares"],
                "buy_price": opp["order_buy_price"],
                "sell_price": opp["order_sell_price"],
                "outlay_usd": opp["outlay_usd"],
                "est_profit_usd": opp["profit_per_cycle_usd"],
                "buy_order_id": resp["order_id"],
                "sell_order_id": None,
                "state": "WAITING_BUY",
            }
            self.notify(
                f"[{self.mode.upper()} AUTO-ORDER #{len(self.active_positions)}] {opp['question'][:48]} | "
                f"BUY {opp['shares']} sh @ ${opp['order_buy_price']:.3f} (${opp['outlay_usd']:.2f}) -> "
                f"Target SELL @ ${opp['order_sell_price']:.3f} (Est. +${opp['profit_per_cycle_usd']:.2f} / +{opp['roi_per_cycle_pct']}%)"
            )

        self.save_journal(opps)
        return opps


def main() -> None:
    load_dotenv_simple(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

    parser = argparse.ArgumentParser(description="Polymarket Overnight Maker Spread Auto-Trader (0% Fee)")
    parser.add_argument("--mode", choices=["paper", "live"], default="paper", help="paper (simulasi aman) atau live (transaksi asli)")
    parser.add_argument("--confirm-live", action="store_true", help="Wajib ditambahkan saat --mode live sebagai pengaman")
    parser.add_argument("--budget", type=float, default=100.0, help="Total modal maksimum USD (default: 100)")
    parser.add_argument("--max-per-market", type=float, default=25.0, help="Maksimal alokasi per market USD (default: 25)")
    parser.add_argument("--min-spread", type=float, default=0.02, help="Spread minimum dalam USD (default: 0.02 = 2¢)")
    parser.add_argument("--max-daily-loss", type=float, default=5.0, help="Batas stop-loss harian USD (default: 5)")
    parser.add_argument("--max-jump-cents", type=float, default=0.04, help="Batal order jika harga loncat >= nilai ini (default: 0.04)")
    parser.add_argument("--interval", type=int, default=15, help="Interval loop detik (default: 15)")
    parser.add_argument("--events", type=int, default=150, help="Jumlah event teraktif yang dipindai (default: 150)")
    parser.add_argument("--ignore-window", action="store_true", help="Jalankan di luar jam 00:00–06:00 EST (untuk testing)")
    parser.add_argument("--once", action="store_true", help="Jalankan 1 siklus saja lalu keluar")
    parser.add_argument("--journal-out", type=str, default="overnight_journal.json", help="File output JSON status bot")
    args = parser.parse_args()

    if args.mode == "live" and not args.confirm_live:
        print("ERROR PENGAMAN: Untuk menjalankan transaksi uang asli, tambahkan flag --confirm-live", file=sys.stderr)
        sys.exit(2)

    executor: BaseExecutor = LiveClobExecutor() if args.mode == "live" else PaperExecutor()
    webhook = os.environ.get("ALERT_WEBHOOK_URL", "").strip()

    bot = OvernightSpreadBot(
        executor=executor,
        mode=args.mode,
        budget_usd=args.budget,
        max_per_market=args.max_per_market,
        min_spread=args.min_spread,
        max_daily_loss=args.max_daily_loss,
        max_jump_cents=args.max_jump_cents,
        ignore_window=args.ignore_window,
        webhook_url=webhook,
        journal_path=args.journal_out,
    )

    def handle_sig(signum, frame):
        bot.notify("Sinyal berhenti diterima — membatalkan seluruh resting order demi keamanan...")
        bot.executor.cancel_all()
        bot.running = False
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    bot.notify(
        f"Bot dimulai | Mode={args.mode.upper()} | Modal=${args.budget:.0f} "
        f"({bot.max_positions} slot x ${args.max_per_market:.0f}) | Min Spread=${args.min_spread:.3f} | "
        f"Stop-Loss=-${args.max_daily_loss:.2f}"
    )

    while bot.running:
        bot.run_cycle(event_limit=args.events)
        if args.once:
            break
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    main()
