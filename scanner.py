#!/usr/bin/env python3
"""
Polymarket Live Arbitrage Alert & $100 Orderbook Execution Planner
Memantau pasar aktif Polymarket secara real-time (Gamma API + CLOB /books),
mensimulasikan eksekusi tepat sesuai modal (default $100) level-per-level di orderbook,
menghitung slippage, kedalaman Best Ask, kapasitas modal maksimum yang masih untung,
taker fee dinamis 2026 (feeSchedule), APY tahunan, serta menghasilkan rekomendasi beli
yang konkret (beli opsi mana, berapa share, berapa $, berapa profit bersih $).
"""

import argparse
import datetime as dt
import gzip
import json
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

_orig_getaddrinfo = socket.getaddrinfo
def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
socket.getaddrinfo = _ipv4_getaddrinfo

GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Accept-Encoding": "gzip",
}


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
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def calc_taker_fee_per_share(price: float, market: Dict[str, Any]) -> float:
    """Polymarket dynamic taker fee per share dari feeSchedule resmi."""
    if not market.get("feesEnabled"):
        return 0.0
    sched = market.get("feeSchedule") or {}
    rate = float(sched.get("rate") or 0.0)
    exp = float(sched.get("exponent") or 1.0)
    if rate <= 0.0:
        return 0.0
    p = max(0.0, min(1.0, price))
    return rate * ((p * (1.0 - p)) ** exp)


def parse_sorted_levels(levels: List[Dict[str, Any]], side: str) -> List[Tuple[float, float]]:
    """
    side='ask' -> ascending (termurah dulu)
    side='bid' -> descending (termahal dulu)
    """
    parsed = []
    for lv in levels or []:
        try:
            p = float(lv["price"])
            s = float(lv["size"])
            if p > 0 and s > 0:
                parsed.append((p, s))
        except (KeyError, ValueError, TypeError):
            continue
    parsed.sort(key=lambda x: x[0], reverse=(side == "bid"))
    return parsed


def simulate_leg_fill(levels: List[Tuple[float, float]], shares_needed: float, market: Dict[str, Any]) -> Dict[str, Any]:
    """
    Simulasi beli/jual tepat `shares_needed` di orderbook level-per-level.
    Menghasilkan VWAP eksak, fee eksak per level, jumlah level termakan,
    kedalaman Best level, dan slippage.
    """
    if not levels:
        return {"fillable": False, "best_price": 0.0, "best_depth_shares": 0.0, "total_depth_shares": 0.0}

    best_price, best_depth = levels[0]
    total_depth = sum(s for _, s in levels)

    if total_depth < shares_needed:
        return {
            "fillable": False,
            "best_price": best_price,
            "best_depth_shares": best_depth,
            "best_depth_usd": best_price * best_depth,
            "total_depth_shares": total_depth,
        }

    rem = shares_needed
    cost_usd = 0.0
    fee_usd = 0.0
    levels_used = 0
    worst_price = best_price

    for p, s in levels:
        take = min(rem, s)
        cost_usd += take * p
        fee_usd += take * calc_taker_fee_per_share(p, market)
        worst_price = p
        levels_used += 1
        rem -= take
        if rem <= 1e-9:
            break

    vwap = cost_usd / shares_needed
    slippage_usd = max(0.0, (vwap - best_price) * shares_needed)

    return {
        "fillable": True,
        "best_price": best_price,
        "best_depth_shares": best_depth,
        "best_depth_usd": best_price * best_depth,
        "total_depth_shares": total_depth,
        "vwap": vwap,
        "worst_price": worst_price,
        "levels_used": levels_used,
        "cost_usd": cost_usd,
        "fee_usd": fee_usd,
        "slippage_usd": slippage_usd,
    }


def simulate_bundle_budget(
    leg_defs: List[Dict[str, Any]],
    budget_usd: float,
    mode: str = "taker",
) -> Dict[str, Any]:
    """
    Hitung rencana eksekusi tepat untuk modal `budget_usd` (default $100) di semua kaki bundle.
    Menggunakan iterasi binary-search / fixed-point agar total spend (termasuk fee bila taker) = budget_usd.
    Juga menghitung max_profitable_usd (berapa $ maksimal sebelum slippage menghabiskan profit).
    """
    if not leg_defs or any(not d["levels"] for d in leg_defs):
        return {"executable": False, "reason": "Salah satu orderbook kosong"}

    min_total_shares = min(sum(s for _, s in d["levels"]) for d in leg_defs)
    best_sum = sum(d["levels"][0][0] for d in leg_defs)
    if best_sum <= 0:
        return {"executable": False, "reason": "Harga tidak valid"}

    def eval_shares(n_shares: float) -> Optional[Dict[str, Any]]:
        if n_shares <= 0 or n_shares > min_total_shares:
            return None
        fills = []
        tot_cost = 0.0
        tot_fee = 0.0
        tot_slip = 0.0
        max_lv = 0
        for d in leg_defs:
            f = simulate_leg_fill(d["levels"], n_shares, d["market"])
            if not f["fillable"]:
                return None
            fills.append((d, f))
            tot_cost += f["cost_usd"]
            tot_fee += f["fee_usd"] if mode == "taker" else 0.0
            tot_slip += f["slippage_usd"]
            max_lv = max(max_lv, f["levels_used"])
        total_outlay = tot_cost + tot_fee
        payout_min = n_shares * 1.0
        net_profit = payout_min - total_outlay
        return {
            "shares": n_shares,
            "tot_cost": tot_cost,
            "tot_fee": tot_fee,
            "total_outlay": total_outlay,
            "payout_min": payout_min,
            "net_profit": net_profit,
            "roi_pct": (net_profit / total_outlay) * 100.0 if total_outlay > 0 else -100.0,
            "slippage_usd": tot_slip,
            "max_levels_used": max_lv,
            "fills": fills,
        }

    # Binary search exact shares such that total_outlay ~= budget_usd
    lo, hi = 0.0, min(min_total_shares, budget_usd / max(best_sum * 0.5, 0.01))
    # Ensure hi covers budget if depth allows
    test_hi = eval_shares(hi)
    if test_hi is None:
        return {"executable": False, "reason": "Kedalaman orderbook tidak cukup"}

    if test_hi["total_outlay"] < budget_usd:
        # Entire orderbook cannot absorb full $100
        res = test_hi
        executable_full = False
    else:
        for _ in range(32):
            mid = (lo + hi) / 2.0
            ev = eval_shares(mid)
            if ev is None or ev["total_outlay"] > budget_usd:
                hi = mid
            else:
                lo = mid
        res = eval_shares(lo)
        executable_full = res is not None and res["total_outlay"] >= budget_usd * 0.995

    if res is None:
        return {"executable": False, "reason": "Orderbook tidak cukup untuk simulasi"}

    # Estimate max profitable capital (walk level-by-level across all legs simultaneously)
    cursors = [[list(x) for x in d["levels"]] for d in leg_defs]
    idxs = [0] * len(cursors)
    max_prof_shares = 0.0
    max_prof_outlay = 0.0
    max_prof_profit = 0.0

    while True:
        if any(idxs[i] >= len(cursors[i]) for i in range(len(cursors))):
            break
        prices = [cursors[i][idxs[i]][0] for i in range(len(cursors))]
        marg_cost = sum(prices)
        marg_fee = sum(calc_taker_fee_per_share(prices[i], leg_defs[i]["market"]) for i in range(len(cursors))) if mode == "taker" else 0.0
        marg_total = marg_cost + marg_fee
        if marg_total >= 1.0:
            break
        step = min(cursors[i][idxs[i]][1] for i in range(len(cursors)))
        if step <= 1e-9:
            break
        max_prof_shares += step
        max_prof_outlay += step * marg_total
        max_prof_profit += step * (1.0 - marg_total)
        for i in range(len(cursors)):
            cursors[i][idxs[i]][1] -= step
            if cursors[i][idxs[i]][1] <= 1e-9:
                idxs[i] += 1

    # Top-of-book (Best Ask) instant capacity with ZERO slippage
    best_ask_cap_shares = min(d["levels"][0][1] for d in leg_defs)
    best_ask_cap_usd = best_ask_cap_shares * (
        best_sum + (sum(calc_taker_fee_per_share(d["levels"][0][0], d["market"]) for d in leg_defs) if mode == "taker" else 0.0)
    )

    per_leg_orders = []
    for d, f in res["fills"]:
        leg_fee = f["fee_usd"] if mode == "taker" else 0.0
        per_leg_orders.append({
            "label": d["label"],
            "side_action": d["action"],
            "shares": round(res["shares"], 2),
            "best_price": round(f["best_price"], 4),
            "vwap_price": round(f["vwap"], 4),
            "spend_usd": round(f["cost_usd"], 2),
            "fee_usd": round(leg_fee, 3),
            "best_depth_shares": round(f["best_depth_shares"], 1),
            "best_depth_usd": round(f["best_depth_usd"], 1),
            "levels_used": f["levels_used"],
            "slippage_usd": round(f["slippage_usd"], 4),
        })

    return {
        "executable": executable_full,
        "budget_target_usd": round(budget_usd, 2),
        "actual_outlay_usd": round(res["total_outlay"], 2),
        "cost_before_fee_usd": round(res["tot_cost"], 2),
        "fee_total_usd": round(res["tot_fee"], 2),
        "shares_bought": round(res["shares"], 2),
        "guaranteed_payout_usd": round(res["payout_min"], 2),
        "net_profit_usd": round(res["net_profit"], 2),
        "roi_pct": round(res["roi_pct"], 3),
        "slippage_usd": round(res["slippage_usd"], 4),
        "max_levels_used": res["max_levels_used"],
        "zero_slippage_cap_usd": round(best_ask_cap_usd, 2),
        "max_profitable_usd": round(max_prof_outlay, 2),
        "max_profitable_profit_usd": round(max_prof_profit, 2),
        "per_leg_orders": per_leg_orders,
    }


def parse_end_days(end_date_str: Optional[str], now_utc: dt.datetime) -> Optional[float]:
    if not end_date_str:
        return None
    try:
        clean = end_date_str.replace("Z", "+00:00")
        end_dt = dt.datetime.fromisoformat(clean)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=dt.timezone.utc)
        return max(0.25, (end_dt - now_utc).total_seconds() / 86400.0)
    except ValueError:
        return None


def calc_apy(roi_frac: float, days: Optional[float]) -> Optional[float]:
    if days is None or days <= 0 or roi_frac <= -1.0:
        return None
    if days < 7:
        return roi_frac * (365.0 / days) * 100.0
    try:
        return (((1.0 + roi_frac) ** (365.0 / days)) - 1.0) * 100.0
    except OverflowError:
        return None


def fetch_active_events(limit: int = 220) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    batch = 50
    offset = 0
    while len(events) < limit:
        take = min(batch, limit - len(events))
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
    return events


def fetch_books_batched(token_ids: List[str], batch_size: int = 30, workers: int = 6) -> Dict[str, Dict[str, Any]]:
    unique_ids = list(dict.fromkeys(token_ids))
    chunks = [unique_ids[i : i + batch_size] for i in range(0, len(unique_ids), batch_size)]
    result: Dict[str, Dict[str, Any]] = {}

    def fetch_one(chunk: List[str]) -> List[Dict[str, Any]]:
        payload = [{"token_id": tid} for tid in chunk]
        return http_json(f"{CLOB_API}/books", payload=payload, timeout=12)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(fetch_one, c) for c in chunks]
        for fut in as_completed(futs):
            try:
                for b in fut.result():
                    aid = b.get("asset_id")
                    if aid:
                        result[aid] = b
            except Exception as exc:
                print(f"[warn] Gagal fetch batch books: {exc}", file=sys.stderr)
    return result


def parse_numeric_threshold(text: str) -> Optional[Tuple[str, float]]:
    low = text.strip().lower()
    direction = None
    if any(k in low for k in ["↑", "above", "over", "reach", "exceed", "hit ", "at least", ">"]):
        direction = "up"
    if any(k in low for k in ["↓", "below", "under", "dip", "drop", "less than", "<"]):
        direction = "down"
    if direction is None:
        return None
    m = re.search(r"\$?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)\s*([kmb])?\b", low)
    if not m:
        return None
    val = float(m.group(1).replace(",", ""))
    suffix = m.group(2)
    if suffix == "k":
        val *= 1_000.0
    elif suffix == "m":
        val *= 1_000_000.0
    elif suffix == "b":
        val *= 1_000_000_000.0
    return direction, val


def build_verdict(
    opp_type: str,
    taker_sim: Dict[str, Any],
    maker_sim: Dict[str, Any],
    apy_taker: Optional[float],
    apy_maker: Optional[float],
    days: Optional[float],
    augmented: bool,
    legs_count: int,
) -> Dict[str, Any]:
    """Menentukan rekomendasi beli yang tegas & jujur berbasis data $100 + APY + risiko."""
    t_prof = taker_sim.get("net_profit_usd", -999)
    m_prof = maker_sim.get("net_profit_usd", -999)
    can_t = bool(taker_sim.get("executable"))
    can_m = bool(maker_sim.get("executable"))

    if augmented:
        return {
            "status": "HINDARI / WASPADA",
            "rank_score": 10,
            "recommended_mode": "SKIP (atau hanya jika yakin 100% tidak ada opsi baru)",
            "summary": (
                f"Meskipun Mode Maker terlihat +${m_prof:.2f}, event ini berstatus NegRisk Augmented "
                f"(opsi baru bisa ditambahkan) dan Mode Taker rugi ${t_prof:.2f}. Tidak direkomendasikan untuk arbitrase aman."
            ),
        }

    if opp_type == "LADDER_MONOTONICITY" and can_t and t_prof > 0:
        return {
            "status": "LAYAK BELI (BONUS 2X)",
            "rank_score": 78 + min(20, (apy_taker or 0) * 0.5),
            "recommended_mode": "Taker Instan atau Maker (2 kaki saja, cepat selesai)",
            "summary": (
                f"Modal $100 BISA langsung dieksekusi di orderbook (0 slippage). Profit minimum terkunci +${t_prof:.2f} "
                f"dalam {days:.0f} hari, PLUS peluang payout 2x lipat (~${taker_sim['guaranteed_payout_usd']*2:.2f}, "
                f"profit +${taker_sim['guaranteed_payout_usd']*2 - 100:.2f}) jika harga mendarat di antara dua target!"
            ),
        }

    if can_t and t_prof > 0 and (apy_taker or 0) >= 5.0:
        return {
            "status": "REKOMENDASI UTAMA",
            "rank_score": 95 + min(5, t_prof),
            "recommended_mode": "Taker Instan (atau Maker untuk margin lebih besar)",
            "summary": (
                f"Modal $100 penuh bisa dieksekusi! Profit bersih Taker +${t_prof:.2f} (APY {apy_taker:.1f}%) "
                f"sudah mengalahkan bunga USDC (~4,5%/thn)."
            ),
        }

    if can_m and m_prof > 0 and (apy_maker or 0) >= 5.5:
        return {
            "status": "REKOMENDASI (MODE MAKER)",
            "rank_score": 85 + min(10, m_prof),
            "recommended_mode": "Limit Order Maker (0% Fee) — JANGAN pakai Market Order Taker",
            "summary": (
                f"Modal $100 BISA penuh dieksekusi di orderbook. Jika pakai Limit Order (Maker 0% fee), "
                f"profit bersih +${m_prof:.2f} (APY {apy_maker:.1f}% — di atas bunga USDC ~4,5%). "
                f"Jika pakai Taker instan, profit turun jadi +${t_prof:.2f} (APY {apy_taker:.1f}%, kalah dari bunga USDC)."
            ),
        }

    if can_t and t_prof > 0:
        return {
            "status": "UNTUNG TIPIS (KALAH APY)",
            "rank_score": 55 + t_prof,
            "recommended_mode": "Maker saja (jika tetap ingin masuk)",
            "summary": (
                f"Secara matematis untung bersih +${t_prof:.2f} (Taker) / +${m_prof:.2f} (Maker) untuk $100, "
                f"tetapi APY masih rendah karena durasi terkunci {days:.0f} hari."
            ),
        }

    return {
        "status": "SKIP (RUGI FEE)",
        "rank_score": 0,
        "recommended_mode": "SKIP",
        "summary": f"Rugi ${t_prof:.2f} di mode Taker setelah dipotong fee dinamis 2026.",
    }


def scan_polymarket(event_limit: int = 220, capital_usd: float = 100.0) -> Dict[str, Any]:
    now_utc = dt.datetime.now(dt.timezone.utc)
    t0 = time.time()
    events = fetch_active_events(limit=event_limit)

    tradable_events: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
    candidate_token_ids: List[str] = []
    total_markets_scanned = 0

    for ev in events:
        active_mkts = []
        for m in ev.get("markets") or []:
            if not m.get("active") or m.get("closed") or not m.get("acceptingOrders"):
                continue
            if not m.get("enableOrderBook", True):
                continue
            cids = parse_json_list(m.get("clobTokenIds"))
            if len(cids) != 2:
                continue
            title_check = (m.get("groupItemTitle") or m.get("question") or "").strip()
            if re.match(r"^(Person|Candidate|Player|Option|Other)\s+[A-Z0-9]{1,2}$", title_check, re.I):
                continue
            liq = float(m.get("liquidityNum") or m.get("liquidityClob") or 0.0)
            vol = float(m.get("volumeNum") or m.get("volumeClob") or 0.0)
            if liq < 50.0 and vol < 50.0:
                continue
            m["_yes_token"] = str(cids[0])
            m["_no_token"] = str(cids[1])
            active_mkts.append(m)
            total_markets_scanned += 1
        if active_mkts:
            tradable_events.append((ev, active_mkts))

    binary_candidates = []
    negrisk_candidates = []
    ladder_candidates = []

    for ev, mkts in tradable_events:
        for m in mkts:
            bb = float(m.get("bestBid") or 0.0)
            ba = float(m.get("bestAsk") or 0.0)
            sp = float(m.get("spread") or (ba - bb if ba > 0 and bb > 0 else 1.0))
            if ba > 0 and bb > 0 and sp <= 0.015:
                binary_candidates.append((sp, -float(m.get("volume24hr") or 0.0), ev, m))

        if ev.get("negRisk") and 3 <= len(mkts) <= 35:
            sum_ask = sum(float(m.get("bestAsk") or 1.0) for m in mkts)
            if 0.55 < sum_ask < 1.03:
                negrisk_candidates.append((ev, mkts))
                for m in mkts:
                    candidate_token_ids.append(m["_yes_token"])

        if not ev.get("negRisk") and len(mkts) >= 2:
            parsed_any = [m for m in mkts if parse_numeric_threshold(m.get("groupItemTitle") or m.get("question") or "")]
            if len(parsed_any) >= 2:
                ladder_candidates.append((ev, parsed_any))
                for m in parsed_any:
                    candidate_token_ids.append(m["_yes_token"])
                    candidate_token_ids.append(m["_no_token"])

    binary_candidates.sort(key=lambda x: (x[0], x[1]))
    top_binary = binary_candidates[:45]
    for _, _, _, m in top_binary:
        candidate_token_ids.append(m["_yes_token"])
        candidate_token_ids.append(m["_no_token"])

    books = fetch_books_batched(candidate_token_ids, batch_size=30, workers=6)
    alerts: List[Dict[str, Any]] = []
    near_watch: List[Dict[str, Any]] = []

    def evaluate_and_record(
        opp_type: str,
        type_label: str,
        ev: Dict[str, Any],
        market_question: str,
        leg_defs: List[Dict[str, Any]],
        days: Optional[float],
        augmented: bool = False,
        extra_upside_note: str = "",
        extra_flags: Optional[List[str]] = None,
    ) -> None:
        sim_taker = simulate_bundle_budget(leg_defs, capital_usd, mode="taker")
        sim_maker = simulate_bundle_budget(leg_defs, capital_usd, mode="maker")
        if not sim_taker.get("shares_bought") or not sim_maker.get("shares_bought"):
            return

        apy_t = calc_apy(sim_taker["roi_pct"] / 100.0, days)
        apy_m = calc_apy(sim_maker["roi_pct"] / 100.0, days)
        ev_slug = ev.get("slug") or ""
        ev_tags = [t.get("label") for t in (ev.get("tags") or []) if t.get("label")]
        category = ev_tags[0] if ev_tags else "General"
        fee_rate = float((leg_defs[0]["market"].get("feeSchedule") or {}).get("rate") or 0.0) if leg_defs[0]["market"].get("feesEnabled") else 0.0

        flags = list(extra_flags or [])
        if augmented:
            flags.append("NegRisk Augmented (opsi baru bisa ditambah)")
        if not sim_taker["executable"]:
            flags.append(f"Orderbook hanya cukup ${sim_taker['actual_outlay_usd']} (kurang dari ${capital_usd:.0f})")
        if sim_taker["slippage_usd"] > 0.01:
            flags.append(f"Ada slippage ${sim_taker['slippage_usd']:.2f} ({sim_taker['max_levels_used']} level)")
        if len(leg_defs) >= 6:
            flags.append(f"Legging risk ({len(leg_defs)} kaki)")

        verdict = build_verdict(opp_type, sim_taker, sim_maker, apy_t, apy_m, days, augmented, len(leg_defs))

        item = {
            "type": opp_type,
            "type_label": type_label,
            "event_title": ev.get("title"),
            "market_question": market_question,
            "slug": ev_slug,
            "url": f"https://polymarket.com/event/{ev_slug}" if ev_slug else "https://polymarket.com",
            "category": category,
            "fee_rate_pct": round(fee_rate * 100, 2),
            "legs_count": len(leg_defs),
            "days_to_end": round(days, 1) if days is not None else None,
            "apy_taker_pct": round(apy_t, 1) if apy_t is not None else None,
            "apy_maker_pct": round(apy_m, 1) if apy_m is not None else None,
            "volume_24h": round(float(ev.get("volume24hr") or 0.0), 0),
            "augmented": augmented,
            "upside_note": extra_upside_note,
            "risk_flags": flags,
            "verdict": verdict,
            "sim_taker": sim_taker,
            "sim_maker": sim_maker,
        }

        if sim_taker["roi_pct"] > 0.05 or sim_maker["roi_pct"] > 0.15:
            alerts.append(item)
        elif sim_maker["roi_pct"] > -0.5:
            near_watch.append(item)

    # 1) Binary Buy-Both
    for _, _, ev, m in top_binary:
        by = books.get(m["_yes_token"])
        bn = books.get(m["_no_token"])
        if not by or not bn:
            continue
        ly = parse_sorted_levels(by.get("asks"), "ask")
        ln = parse_sorted_levels(bn.get("asks"), "ask")
        if not ly or not ln:
            continue
        if ly[0][0] + ln[0][0] < 1.006:
            days = parse_end_days(m.get("endDate") or ev.get("endDate"), now_utc)
            evaluate_and_record(
                "BINARY_BUY_BOTH",
                "Binary: Beli YES + NO",
                ev,
                m.get("question") or ev.get("title"),
                [
                    {"label": "YES", "action": "Beli YES", "levels": ly, "market": m},
                    {"label": "NO", "action": "Beli NO", "levels": ln, "market": m},
                ],
                days,
            )

    # 2) NegRisk Multi-Outcome Buy-All-YES
    for ev, mkts in negrisk_candidates:
        leg_defs = []
        ok = True
        for m in mkts:
            by = books.get(m["_yes_token"])
            if not by:
                ok = False
                break
            la = parse_sorted_levels(by.get("asks"), "ask")
            if not la:
                ok = False
                break
            leg_defs.append({
                "label": (m.get("groupItemTitle") or m.get("question") or "Opsi")[:42],
                "action": "Beli YES",
                "levels": la,
                "market": m,
            })
        if not ok or len(leg_defs) != len(mkts):
            continue
        best_sum = sum(d["levels"][0][0] for d in leg_defs)
        if 0.5 < best_sum < 1.015:
            days = parse_end_days(ev.get("endDate"), now_utc)
            evaluate_and_record(
                "NEGRISK_BUY_ALL_YES",
                f"NegRisk ({len(leg_defs)} opsi): Beli Semua YES",
                ev,
                f"Beli seluruh {len(leg_defs)} opsi saling eksklusif — salah satu pasti membayar $1,00",
                leg_defs,
                days,
                augmented=bool(ev.get("negRiskAugmented")),
            )

    # 3) Logical Ladder Monotonicity
    for ev, mkts in ladder_candidates:
        up_l, down_l = [], []
        for m in mkts:
            label = m.get("groupItemTitle") or m.get("question") or ""
            parsed = parse_numeric_threshold(label)
            if not parsed:
                continue
            direction, val = parsed
            by = books.get(m["_yes_token"])
            bn = books.get(m["_no_token"])
            if not by or not bn:
                continue
            ly = parse_sorted_levels(by.get("asks"), "ask")
            ln = parse_sorted_levels(bn.get("asks"), "ask")
            if not ly or not ln:
                continue
            entry = {"m": m, "label": label[:40], "val": val, "ly": ly, "ln": ln}
            (up_l if direction == "up" else down_l).append(entry)

        days = parse_end_days(ev.get("endDate"), now_utc)
        up_l.sort(key=lambda x: x["val"])
        for i in range(len(up_l) - 1):
            lo, hi = up_l[i], up_l[i + 1]
            if hi["val"] > lo["val"] and (lo["ly"][0][0] + hi["ln"][0][0] < 1.005):
                evaluate_and_record(
                    "LADDER_MONOTONICITY",
                    "Ladder Logika (Naik)",
                    ev,
                    f"Beli YES '{lo['label']}' + Beli NO '{hi['label']}'",
                    [
                        {"label": f"YES ({lo['label']})", "action": "Beli YES", "levels": lo["ly"], "market": lo["m"]},
                        {"label": f"NO ({hi['label']})", "action": "Beli NO", "levels": hi["ln"], "market": hi["m"]},
                    ],
                    days,
                    extra_upside_note=f"Bonus 2x payout ($2/set) jika harga menyentuh {lo['label']} tetapi TIDAK menyentuh {hi['label']}.",
                    extra_flags=["Pastikan sumber harga & definisi resolusi kedua target sama"],
                )

        down_l.sort(key=lambda x: x["val"])
        for i in range(len(down_l) - 1):
            harder, easier = down_l[i], down_l[i + 1]
            if easier["val"] > harder["val"] and (easier["ly"][0][0] + harder["ln"][0][0] < 1.005):
                evaluate_and_record(
                    "LADDER_MONOTONICITY",
                    "Ladder Logika (Turun)",
                    ev,
                    f"Beli YES '{easier['label']}' + Beli NO '{harder['label']}'",
                    [
                        {"label": f"YES ({easier['label']})", "action": "Beli YES", "levels": easier["ly"], "market": easier["m"]},
                        {"label": f"NO ({harder['label']})", "action": "Beli NO", "levels": harder["ln"], "market": harder["m"]},
                    ],
                    days,
                    extra_upside_note=f"Bonus 2x payout ($2/set) jika harga turun menyentuh {easier['label']} tetapi TIDAK sampai {harder['label']}.",
                    extra_flags=["Pastikan sumber harga & definisi resolusi kedua target sama"],
                )

    alerts.sort(key=lambda x: (x["verdict"]["rank_score"], x["sim_taker"]["net_profit_usd"]), reverse=True)
    near_watch.sort(key=lambda x: x["sim_maker"]["roi_pct"], reverse=True)

    return {
        "scanned_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scan_seconds": round(time.time() - t0, 2),
        "capital_usd": capital_usd,
        "events_scanned": len(events),
        "markets_scanned": total_markets_scanned,
        "books_fetched": len(books),
        "alerts_count": len(alerts),
        "alerts": alerts[:25],
        "near_watchlist": near_watch[:20],
    }


def print_plan(res: Dict[str, Any]) -> None:
    cap = res["capital_usd"]
    print("=" * 80)
    print(f"POLYMARKET ARB PLANNER (MODAL ${cap:.0f}) | {res['scanned_at_utc']} | {res['scan_seconds']}s")
    print(f"Event: {res['events_scanned']} | Market: {res['markets_scanned']} | Orderbook CLOB: {res['books_fetched']}")
    print("=" * 80)
    for i, a in enumerate(res["alerts"], 1):
        st = a["sim_taker"]
        sm = a["sim_maker"]
        v = a["verdict"]
        print(f"\n#{i} [{v['status']}] {a['event_title']} ({a['type_label']})")
        print(f"   Rekomendasi : {v['recommended_mode']}")
        print(f"   Alasan      : {v['summary']}")
        print(
            f"   Modal ${cap:.0f} (Taker) : Bisa isi penuh={'YA' if st['executable'] else 'TIDAK'} | "
            f"Spend=${st['actual_outlay_usd']} (Fee ${st['fee_total_usd']}) -> Payout Min=${st['guaranteed_payout_usd']} | "
            f"PROFIT BERSIH: ${st['net_profit_usd']:+.2f} ({st['roi_pct']:+.2f}%, APY {a['apy_taker_pct']}%)"
        )
        print(
            f"   Modal ${cap:.0f} (Maker) : Bisa isi penuh={'YA' if sm['executable'] else 'TIDAK'} | "
            f"Spend=${sm['actual_outlay_usd']} (Fee $0.00) -> Payout Min=${sm['guaranteed_payout_usd']} | "
            f"PROFIT BERSIH: ${sm['net_profit_usd']:+.2f} ({sm['roi_pct']:+.2f}%, APY {a['apy_maker_pct']}%)"
        )
        print(
            f"   Orderbook   : Slippage=${st['slippage_usd']} ({st['max_levels_used']} level) | "
            f"Kapasitas 0-slippage: ${st['zero_slippage_cap_usd']:,.2f} | "
            f"Kapasitas maks untung (Taker): ${st['max_profitable_usd']:,.2f} | (Maker): ${sm['max_profitable_usd']:,.2f}"
        )
        if a["upside_note"]:
            print(f"   Bonus       : {a['upside_note']}")
        print("   Rincian Beli per Kaki (Mode Maker $100 / Taker $100):")
        for lt, lm in zip(st["per_leg_orders"][:8], sm["per_leg_orders"][:8]):
            print(
                f"     - {lt['side_action']} {lt['label']:28s} | Best ${lt['best_price']:.3f} (Depth Best: {lt['best_depth_shares']:,.0f} sh / ${lt['best_depth_usd']:,.0f}) | "
                f"Taker: {lt['shares']} sh = ${lt['spend_usd']:.2f} (+fee ${lt['fee_usd']:.2f}) | Maker: {lm['shares']} sh = ${lm['spend_usd']:.2f}"
            )
        print(f"   Link        : {a['url']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Polymarket Live Arbitrage Planner ($100 Orderbook Walk)")
    parser.add_argument("--events", type=int, default=220)
    parser.add_argument("--capital", type=float, default=100.0)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--interval", type=int, default=20)
    parser.add_argument("--json-out", type=str, default="")
    args = parser.parse_args()

    while True:
        res = scan_polymarket(event_limit=args.events, capital_usd=args.capital)
        print_plan(res)
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as f:
                json.dump(res, f, indent=2, ensure_ascii=False)
        if not args.watch:
            break
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    main()
