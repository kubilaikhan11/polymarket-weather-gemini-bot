#!/usr/bin/env python3
"""
Polymarket Bot #2: 24-Hour Weather Prediction Monitor + Gemini AI Analyzer
---------------------------------------------------------------------------
1. Memantau SELURUH market cuaca (tag_slug=weather) Polymarket yang berakhir <= 24 jam.
2. Menarik sumber resolusi RESMI langsung dari `aviationweather.gov` (METAR live stasiun
   bandara persis sesuai `resolutionSource` Polymarket, mengecualikan SPECI, membaca grup
   remark T0xxx persepuluh derajat, menerapkan aturan pembulatan half-up Polymarket).
3. Menarik prakiraan per jam Open-Meteo (ECMWF/GFS/ICON) tepat di koordinat (lat, lon)
   bandara untuk memperkirakan sisa jam hari lokal stasiun.
4. Menarik orderbook CLOB live (`/books`) untuk mengecek kedalaman & profit bersih modal $100.
5. Mengirim seluruh data terstruktur ke Gemini API (`gemini-2.5-flash` / `gemini-2.5-pro`)
   untuk menganalisa bet dengan probabilitas kemenangan hampir 100% yang masih punya edge +EV.
6. Opsional: mendukung `--auto-exec` (mode paper / live via py-clob-client).
"""

import argparse
import datetime as dt
import gzip
import json
import math
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

# Prioritaskan IPv4 untuk kecepatan tinggi di container Linux
_orig_getaddrinfo = socket.getaddrinfo
def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
socket.getaddrinfo = _ipv4_getaddrinfo

GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
METAR_API = "https://aviationweather.gov/api/data/metar"
OPEN_METEO_API = "https://api.open-meteo.com/v1/forecast"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Accept-Encoding": "gzip",
}


def load_dotenv_simple(path: str) -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def http_json(url: str, payload: Any = None, timeout: int = 12, extra_headers: Optional[Dict[str, str]] = None) -> Any:
    headers = dict(UA)
    if extra_headers:
        headers.update(extra_headers)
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


def polymarket_round_half_up(val: float) -> int:
    """Aturan pembulatan resmi Polymarket Weather: half rounded UP (16.5 -> 17, -8.5 -> -8)."""
    return int(math.floor(val + 0.5))


def extract_icao_and_date(ev: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], str, str]:
    """
    Ekstrak kode bandara ICAO, tanggal target (YYYY-MM-DD), tipe ('highest'|'lowest'),
    dan satuan ('C'|'F') dari event Polymarket.
    """
    title = ev.get("title") or ""
    desc = ev.get("description") or ""
    res_src = ev.get("resolutionSource") or ""
    if not res_src and ev.get("markets"):
        res_src = ev["markets"][0].get("resolutionSource") or ""

    # 1. ICAO dari URL aviationweather.gov?ids=XXXX atau kurung (XXXX) di deskripsi
    icao = None
    m_url = re.search(r"ids=([A-Z0-9]{4})\b", res_src)
    if m_url:
        icao = m_url.group(1)
    else:
        m_desc = re.search(r"\(([A-Z]{4})\)", desc)
        if m_desc:
            icao = m_desc.group(1)

    # 2. Target date dari slug / title / endDate
    slug = ev.get("slug") or ""
    target_date = None
    months = {
        "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
        "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    }
    m_date = re.search(r"on-([a-z]+)-(\d{1,2})-(\d{4})", slug)
    if m_date and m_date.group(1) in months:
        target_date = f"{int(m_date.group(3)):04d}-{months[m_date.group(1)]:02d}-{int(m_date.group(2)):02d}"
    elif ev.get("endDate"):
        target_date = ev["endDate"][:10]

    # 3. Highest vs Lowest
    kind = "lowest" if "lowest" in title.lower() else "highest"

    # 4. Unit C vs F
    unit = "F" if ("fahrenheit" in desc.lower() or "°F" in json.dumps(ev.get("markets", [])[:2])) else "C"
    return icao, target_date, kind, unit


def parse_metar_temp_c(raw_ob: str, json_temp: Any) -> Optional[float]:
    """
    Ikuti aturan resmi Polymarket:
    1) Abaikan jika diawali 'SPECI'
    2) Cek remark grup T diikuti 8 digit (T01390133 -> +13.9C, T10171022 -> -1.7C)
    3) Jika tidak ada T-group, pakai grup body TT/DD (atau json_temp)
    """
    raw = (raw_ob or "").strip()
    if raw.startswith("SPECI"):
        return None

    m_t = re.search(r"\bT([01])(\d{3})\d{4}\b", raw)
    if m_t:
        sign = -1.0 if m_t.group(1) == "1" else 1.0
        return sign * (int(m_t.group(2)) / 10.0)

    m_body = re.search(r"\s(M?\d{2})/(M?\d{2})\s", " " + raw + " ")
    if m_body:
        t_str = m_body.group(1)
        return float(-int(t_str[1:]) if t_str.startswith("M") else int(t_str))

    if json_temp is not None:
        try:
            return float(json_temp)
        except (TypeError, ValueError):
            pass
    return None


def parse_bracket(label: str) -> Tuple[Optional[float], Optional[float]]:
    """
    Parse label bracket Polymarket menjadi (low_inclusive, high_inclusive).
    Contoh:
      '3°C or below'   -> (-inf, 3)
      '9°C'            -> (9, 9)
      '38-39°F'        -> (38, 39)
      '13°C or higher' -> (13, +inf)
    """
    s = label.replace("°C", "").replace("°F", "").replace("−", "-").strip()
    low_s = s.lower()
    if "or below" in low_s or "or less" in low_s or "under" in low_s:
        m = re.search(r"-?\d+", s)
        return (-999.0, float(m.group(0))) if m else (None, None)
    if "or higher" in low_s or "or more" in low_s or "or above" in low_s or "+" in low_s:
        m = re.search(r"-?\d+", s)
        return (float(m.group(0)), 999.0) if m else (None, None)
    # Range seperti '38-39' atau '-4 to -3'
    m_rng = re.match(r"^(-?\d+)\s*(?:-|to|–)\s*(-?\d+)$", s.strip(), re.I)
    if m_rng:
        return float(m_rng.group(1)), float(m_rng.group(2))
    m_single = re.match(r"^(-?\d+)$", s.strip())
    if m_single:
        v = float(m_single.group(1))
        return v, v
    return None, None


def c_to_unit(temp_c: float, unit: str) -> float:
    return (temp_c * 9.0 / 5.0 + 32.0) if unit == "F" else temp_c


def calc_taker_fee(price: float, market: Dict[str, Any]) -> float:
    if not market.get("feesEnabled"):
        return 0.0
    sched = market.get("feeSchedule") or {}
    rate = float(sched.get("rate") or 0.0)
    exp = float(sched.get("exponent") or 1.0)
    if rate <= 0:
        return 0.0
    p = max(0.0, min(1.0, price))
    return rate * ((p * (1.0 - p)) ** exp)


def simulate_buy_100(
    asks_raw: List[Dict[str, Any]],
    market: Dict[str, Any],
    budget: float = 100.0,
    max_slippage: float = 0.02,
    max_price_cap: float = 0.985,
) -> Dict[str, Any]:
    """
    Simulasi beli di orderbook CLOB live level-per-level dengan Slippage Guard:
      - Menghitung full walk sampai `budget` (selama harga + fee < $1,00)
      - Menghitung SAFE walk hanya pada level <= min(best_ask + max_slippage, max_price_cap)
        agar jika di harga bagus hanya ada $5, bot menyarankan beli maksimal $5 saja (Limit Order),
        TIDAK memaksa $100 menyapu level mahal ($0,99).
    """
    levels = sorted(
        [(float(x["price"]), float(x["size"])) for x in (asks_raw or []) if float(x["price"]) > 0 and float(x["size"]) > 0],
        key=lambda x: x[0],
    )
    if not levels:
        return {
            "fillable_100": False,
            "full_budget_safe": False,
            "spent_usd": 0.0,
            "fee_usd": 0.0,
            "best_ask": 0.0,
            "best_depth_usd": 0.0,
            "vwap": 0.0,
            "levels_used": 0,
            "shares": 0.0,
            "payout_if_win_usd": 0.0,
            "net_profit_if_win_usd": -100.0,
            "roi_if_win_pct": -100.0,
            "safe_limit_price": 0.0,
            "safe_buy_usd": 0.0,
            "safe_total_liquidity_usd": 0.0,
            "safe_vwap": 0.0,
            "safe_shares": 0.0,
            "safe_fee_usd": 0.0,
            "safe_net_profit_usd": 0.0,
            "safe_roi_pct": 0.0,
            "top3_levels": [],
        }

    best_p, best_s = levels[0]
    safe_limit = round(min(best_p + max_slippage, max_price_cap), 4)
    top3 = [{"p": round(p, 4), "usd": round(p * s, 2)} for p, s in levels[:3]]

    # 1) Full walk (sampai budget atau harga+fee >= $1.00)
    rem_budget = budget
    shares = 0.0
    cost = 0.0
    fee = 0.0
    lv_used = 0
    for p, s in levels:
        unit_fee = calc_taker_fee(p, market)
        unit_total = p + unit_fee
        if unit_total >= 1.0:
            break
        take = min(s, rem_budget / unit_total)
        if take <= 1e-9:
            break
        shares += take
        cost += take * p
        fee += take * unit_fee
        rem_budget -= take * unit_total
        lv_used += 1
        if rem_budget <= 0.02:
            break

    # 2) Slippage-Guarded SAFE walk (hanya level <= safe_limit)
    safe_rem = budget
    safe_shares = 0.0
    safe_cost = 0.0
    safe_fee = 0.0
    safe_total_liq = 0.0
    for p, s in levels:
        unit_fee = calc_taker_fee(p, market)
        unit_total = p + unit_fee
        if p > safe_limit + 1e-9 or unit_total >= 1.0:
            break
        safe_total_liq += s * unit_total
        if safe_rem > 0.02:
            take = min(s, safe_rem / unit_total)
            if take > 1e-9:
                safe_shares += take
                safe_cost += take * p
                safe_fee += take * unit_fee
                safe_rem -= take * unit_total

    spent = cost + fee
    payout = shares * 1.0
    net_profit = payout - spent
    vwap = (cost / shares) if shares > 0 else best_p

    safe_spent = safe_cost + safe_fee
    safe_profit = safe_shares - safe_spent
    safe_vwap = (safe_cost / safe_shares) if safe_shares > 0 else best_p

    return {
        "fillable_100": spent >= budget * 0.98,
        "full_budget_safe": safe_spent >= budget * 0.98,
        "spent_usd": round(spent, 2),
        "fee_usd": round(fee, 2),
        "best_ask": round(best_p, 4),
        "best_depth_usd": round(best_p * best_s, 1),
        "vwap": round(vwap, 4),
        "levels_used": lv_used,
        "shares": round(shares, 2),
        "payout_if_win_usd": round(payout, 2),
        "net_profit_if_win_usd": round(net_profit, 2),
        "roi_if_win_pct": round((net_profit / spent) * 100.0, 2) if spent > 0 else 0.0,
        "safe_limit_price": safe_limit,
        "safe_buy_usd": round(safe_spent, 2),
        "safe_total_liquidity_usd": round(safe_total_liq, 2),
        "safe_vwap": round(safe_vwap, 4),
        "safe_shares": round(safe_shares, 2),
        "safe_fee_usd": round(safe_fee, 2),
        "safe_net_profit_usd": round(safe_profit, 2),
        "safe_roi_pct": round((safe_profit / safe_spent) * 100.0, 2) if safe_spent > 0 else 0.0,
        "top3_levels": top3,
    }


def fetch_weather_events_24h(max_events: int = 35) -> List[Dict[str, Any]]:
    now = dt.datetime.now(dt.timezone.utc)
    raw_evs = []
    for off in (0, 100, 200):
        ch = http_json(f"{GAMMA_API}/events?active=true&closed=false&tag_slug=weather&limit=100&offset={off}")
        raw_evs.extend(ch)
        if len(ch) < 100:
            break

    filtered = []
    for e in raw_evs:
        ed = e.get("endDate")
        if not ed:
            continue
        end_dt = dt.datetime.fromisoformat(ed.replace("Z", "+00:00"))
        hrs_end = (end_dt - now).total_seconds() / 3600.0
        # Ambil event hari ini yang masih aktif menerima order & event besok <= 24 jam
        if not (-14.0 <= hrs_end <= 24.5):
            continue
        open_mkts = [
            m for m in (e.get("markets") or [])
            if m.get("active") and not m.get("closed") and m.get("acceptingOrders")
        ]
        if not open_mkts:
            continue
        icao, target_date, kind, unit = extract_icao_and_date(e)
        if not icao or not target_date:
            continue
        filtered.append({
            "event": e,
            "open_markets": open_mkts,
            "icao": icao,
            "target_date": target_date,
            "kind": kind,
            "unit": unit,
            "volume_24h": float(e.get("volume24hr") or 0.0),
        })

    # Urutkan volume tertinggi dulu agar tidak kena rate-limit berlebihan
    filtered.sort(key=lambda x: x["volume_24h"], reverse=True)
    return filtered[:max_events]


def fetch_metar_batch(icaos: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    unique = list(dict.fromkeys(icaos))
    by_icao: Dict[str, List[Dict[str, Any]]] = {}
    # AviationWeather mendukung banyak ICAO sekaligus dalam 1 panggilan!
    chunks = [unique[i : i + 12] for i in range(0, len(unique), 12)]
    for ch in chunks:
        ids_str = ",".join(ch)
        url = f"{METAR_API}?ids={ids_str}&format=json&hours=30"
        try:
            obs_list = http_json(url, timeout=12)
            for ob in obs_list or []:
                ic = ob.get("icaoId")
                if ic:
                    by_icao.setdefault(ic, []).append(ob)
        except Exception as exc:
            print(f"[warn] Gagal tarik METAR ({ids_str}): {exc}", file=sys.stderr)
    return by_icao


def fetch_open_meteo_batch(coords: Dict[str, Tuple[float, float]]) -> Dict[str, Dict[str, Any]]:
    """Ambil prakiraan per jam (°C, awan, angin, kelembapan) + jam sunset lokal untuk banyak bandara sekaligus."""
    keys = list(coords.keys())
    out: Dict[str, Dict[str, Any]] = {}
    for i in range(0, len(keys), 20):
        ch = keys[i : i + 20]
        lats = ",".join(f"{coords[k][0]:.4f}" for k in ch)
        lons = ",".join(f"{coords[k][1]:.4f}" for k in ch)
        url = (
            f"{OPEN_METEO_API}?latitude={lats}&longitude={lons}"
            f"&hourly=temperature_2m,cloud_cover,wind_speed_10m,relative_humidity_2m"
            f"&daily=sunset,temperature_2m_max,temperature_2m_min"
            f"&temperature_unit=celsius&forecast_days=3&past_days=1&timezone=auto"
        )
        try:
            res = http_json(url, timeout=12)
            if isinstance(res, list):
                for k, item in zip(ch, res):
                    out[k] = item
            elif isinstance(res, dict) and len(ch) == 1:
                out[ch[0]] = res
        except Exception as exc:
            print(f"[warn] Gagal batch Open-Meteo: {exc}", file=sys.stderr)
    return out


def fetch_clob_books(token_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    unique = list(dict.fromkeys(token_ids))
    chunks = [unique[i : i + 30] for i in range(0, len(unique), 30)]
    out: Dict[str, Dict[str, Any]] = {}

    def _one(ch):
        return http_json(f"{CLOB_API}/books", payload=[{"token_id": t} for t in ch], timeout=10)

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_one, c) for c in chunks]
        for f in as_completed(futs):
            try:
                for b in f.result():
                    if b.get("asset_id"):
                        out[b["asset_id"]] = b
            except Exception:
                pass
    return out


def collect_weather_intelligence(max_events: int = 40, budget_usd: float = 100.0) -> Dict[str, Any]:
    now_utc = dt.datetime.now(dt.timezone.utc)
    t0 = time.time()
    items = fetch_weather_events_24h(max_events=max_events)
    icaos = [x["icao"] for x in items]
    metar_map = fetch_metar_batch(icaos)

    # Kumpulkan koordinat unik per bandara dari METAR resmi
    station_coords: Dict[str, Tuple[float, float]] = {}
    for x in items:
        obs = metar_map.get(x["icao"]) or []
        if obs and obs[0].get("lat") is not None and obs[0].get("lon") is not None:
            station_coords[x["icao"]] = (float(obs[0]["lat"]), float(obs[0]["lon"]))

    meteo_map = fetch_open_meteo_batch(station_coords)

    # Kumpulkan token CLOB hanya untuk bracket yang aktif diperdagangkan (0.015 .. 0.985)
    token_ids: List[str] = []
    for x in items:
        for m in x["open_markets"]:
            cids = parse_json_list(m.get("clobTokenIds"))
            if len(cids) == 2:
                ba = float(m.get("bestAsk") or 0.0)
                bb = float(m.get("bestBid") or 0.0)
                if (0.015 <= ba <= 0.985) or (0.015 <= bb <= 0.985):
                    token_ids.append(str(cids[0]))
                    token_ids.append(str(cids[1]))

    books = fetch_clob_books(token_ids)

    enriched_events: List[Dict[str, Any]] = []
    high_prob_bets: List[Dict[str, Any]] = []

    for x in items:
        ev = x["event"]
        icao = x["icao"]
        target_date = x["target_date"]
        kind = x["kind"]
        unit = x["unit"]

        meteo = meteo_map.get(icao)
        obs_raw = metar_map.get(icao) or []
        if not meteo or not obs_raw:
            continue

        utc_offset_sec = int(meteo.get("utc_offset_seconds") or 0)
        local_tz = dt.timezone(dt.timedelta(seconds=utc_offset_sec))
        local_now = now_utc.astimezone(local_tz)
        local_today_str = local_now.strftime("%Y-%m-%d")

        # Hitung sisa jam hari target menurut waktu lokal stasiun
        target_end_local = dt.datetime.fromisoformat(f"{target_date}T23:59:59").replace(tzinfo=local_tz)
        hours_remaining = (target_end_local - local_now).total_seconds() / 3600.0
        if hours_remaining < -1.0 or hours_remaining > 30.0:
            continue

        # Parse METAR resmi yang jatuh tepat pada target_date lokal
        day_temps: List[Tuple[str, float, str]] = []
        recent_temps: List[Tuple[dt.datetime, float]] = []
        for ob in obs_raw:
            rt = ob.get("reportTime")
            if not rt:
                continue
            try:
                ob_utc = dt.datetime.fromisoformat(rt.replace("Z", "+00:00"))
            except ValueError:
                continue
            temp_c = parse_metar_temp_c(ob.get("rawOb") or "", ob.get("temp"))
            if temp_c is None:
                continue
            temp_u = c_to_unit(temp_c, unit)
            ob_local = ob_utc.astimezone(local_tz)
            recent_temps.append((ob_local, temp_u))
            if ob_local.strftime("%Y-%m-%d") == target_date:
                day_temps.append((ob_local.strftime("%H:%M"), temp_u, ob.get("rawOb") or ""))

        recent_temps.sort(key=lambda z: z[0], reverse=True)
        latest_temp = recent_temps[0][1] if recent_temps else None
        latest_local_time = recent_temps[0][0].strftime("%H:%M") if recent_temps else None

        # Tren suhu 3 jam terakhir
        trend_3h = None
        if len(recent_temps) >= 4:
            trend_3h = round(recent_temps[0][1] - recent_temps[min(5, len(recent_temps) - 1)][1], 1)

        obs_max = max((t for _, t, _ in day_temps), default=None)
        obs_min = min((t for _, t, _ in day_temps), default=None)
        obs_max_rounded = polymarket_round_half_up(obs_max) if obs_max is not None else None
        obs_min_rounded = polymarket_round_half_up(obs_min) if obs_min is not None else None

        # Parse prakiraan per jam Open-Meteo (suhu, awan, angin, kelembapan) + jam sunset lokal
        hourly = meteo.get("hourly") or {}
        h_times = hourly.get("time") or []
        h_temps = hourly.get("temperature_2m") or []
        h_clouds = hourly.get("cloud_cover") or []
        h_winds = hourly.get("wind_speed_10m") or []
        h_hum = hourly.get("relative_humidity_2m") or []

        daily = meteo.get("daily") or {}
        d_times = daily.get("time") or []
        d_sunsets = daily.get("sunset") or []
        sunset_local = None
        for dt_s, ss in zip(d_times, d_sunsets):
            if dt_s == target_date and ss:
                sunset_local = ss[-5:]
                break

        rem_fc_temps = []
        full_day_fc_temps = []
        cloud_now, wind_now, hum_now = None, None, None
        for idx_h, (ts_str, tv) in enumerate(zip(h_times, h_temps)):
            if tv is None or not ts_str.startswith(target_date):
                continue
            val_u = c_to_unit(float(tv), unit)
            full_day_fc_temps.append(val_u)
            try:
                hr_dt = dt.datetime.fromisoformat(ts_str).replace(tzinfo=local_tz)
                if hr_dt >= local_now - dt.timedelta(minutes=30):
                    rem_fc_temps.append(val_u)
                    if cloud_now is None:
                        cloud_now = h_clouds[idx_h] if idx_h < len(h_clouds) else None
                        wind_now = h_winds[idx_h] if idx_h < len(h_winds) else None
                        hum_now = h_hum[idx_h] if idx_h < len(h_hum) else None
            except ValueError:
                pass

        fc_rem_max = max(rem_fc_temps) if rem_fc_temps else None
        fc_rem_min = min(rem_fc_temps) if rem_fc_temps else None
        fc_full_max = max(full_day_fc_temps) if full_day_fc_temps else None
        fc_full_min = min(full_day_fc_temps) if full_day_fc_temps else None

        # Proyeksi final untuk hari target
        if kind == "highest":
            proj_candidates = [v for v in (obs_max, fc_rem_max) if v is not None]
            projected_val = max(proj_candidates) if proj_candidates else fc_full_max
        else:
            proj_candidates = [v for v in (obs_min, fc_rem_min) if v is not None]
            projected_val = min(proj_candidates) if proj_candidates else fc_full_min

        if projected_val is None:
            continue
        projected_rounded = polymarket_round_half_up(projected_val)

        # Evaluasi setiap bracket di event ini
        brackets_summary = []
        for m in x["open_markets"]:
            label = m.get("groupItemTitle") or m.get("question") or ""
            lo, hi = parse_bracket(label)
            if lo is None or hi is None:
                continue
            cids = parse_json_list(m.get("clobTokenIds"))
            if len(cids) != 2:
                continue
            by = books.get(str(cids[0]))
            bn = books.get(str(cids[1]))
            if not by or not bn:
                continue

            sim_yes = simulate_buy_100(by.get("asks") or [], m, budget=budget_usd)
            sim_no = simulate_buy_100(bn.get("asks") or [], m, budget=budget_usd)

            brackets_summary.append({
                "label": label,
                "lo": lo,
                "hi": hi,
                "yes_ask": sim_yes["best_ask"],
                "yes_safe_limit": sim_yes["safe_limit_price"],
                "yes_safe_buy_usd": sim_yes["safe_buy_usd"],
                "yes_safe_liq_usd": sim_yes["safe_total_liquidity_usd"],
                "yes_safe_vwap": sim_yes["safe_vwap"],
                "yes_safe_shares": sim_yes["safe_shares"],
                "yes_safe_profit": sim_yes["safe_net_profit_usd"],
                "yes_full_safe": sim_yes["full_budget_safe"],
                "yes_top3": sim_yes["top3_levels"],
                "no_ask": sim_no["best_ask"],
                "no_safe_limit": sim_no["safe_limit_price"],
                "no_safe_buy_usd": sim_no["safe_buy_usd"],
                "no_safe_liq_usd": sim_no["safe_total_liquidity_usd"],
                "no_safe_vwap": sim_no["safe_vwap"],
                "no_safe_shares": sim_no["safe_shares"],
                "no_safe_profit": sim_no["safe_net_profit_usd"],
                "no_full_safe": sim_no["full_budget_safe"],
                "no_top3": sim_no["top3_levels"],
            })

            # --- DETERMINISTIC METEOROLOGICAL LOCK-IN DETECTOR ---
            # Kasus A: SUDAH PASTI KALAH SECARA FISIKA (100% NO!)
            # Untuk 'highest': jika obs_max_rounded SUDAH > hi, maka bracket ini TIDAK MUNGKIN MENANG (NO = 99.9%!)
            if kind == "highest" and obs_max_rounded is not None and obs_max_rounded > hi:
                if 0.05 <= sim_no["best_ask"] <= 0.985 and sim_no["net_profit_if_win_usd"] >= 0.50:
                    high_prob_bets.append({
                        "event_title": ev.get("title"),
                        "slug": ev.get("slug"),
                        "url": f"https://polymarket.com/event/{ev.get('slug')}",
                        "icao": icao,
                        "station_tz": meteo.get("timezone"),
                        "target_date": target_date,
                        "local_now": local_now.strftime("%Y-%m-%d %H:%M"),
                        "hours_remaining": round(hours_remaining, 1),
                        "kind": kind,
                        "unit": unit,
                        "bracket": label,
                        "side": "BUY NO",
                        "lock_type": "MATHEMATICAL_LOCK_NO",
                        "est_win_prob_pct": 99.5,
                        "market_price": sim_no["best_ask"],
                        "edge_pct": round(99.5 - sim_no["best_ask"] * 100.0, 2),
                        "sim_100": sim_no,
                        "metar_obs_max": round(obs_max, 1),
                        "metar_obs_max_rounded": obs_max_rounded,
                        "latest_temp": round(latest_temp, 1) if latest_temp is not None else None,
                        "fc_rem_max": round(fc_rem_max, 1) if fc_rem_max is not None else None,
                        "trend_3h": trend_3h,
                        "reason": (
                            f"METAR resmi {icao} hari ini SUDAH mencatat suhu maks {obs_max:.1f}°{unit} "
                            f"(dibulatkan {obs_max_rounded}°{unit}), yang sudah MELAMPAUI batas atas bracket '{label}'. "
                            f"Secara matematis bracket ini mustahil menang → BUY NO hampir 100% pasti menang!"
                        ),
                    })

            # Kasus B: LATE-DAY LOCK-IN YES (Hari ini tinggal <= 5 jam, suhu sudah turun & prakiraan sisa jam di bawah obs_max!)
            if (
                kind == "highest"
                and target_date == local_today_str
                and obs_max_rounded is not None
                and lo <= obs_max_rounded <= hi
                and -0.5 <= hours_remaining <= 6.5
                and latest_temp is not None
                and fc_rem_max is not None
            ):
                margin_below_peak = obs_max - max(latest_temp, fc_rem_max)
                # Jika suhu sekarang & prakiraan sisa jam lebih rendah dari puncak hari ini (malam hari dingin)
                if margin_below_peak >= 0.8 and 0.10 <= sim_yes["best_ask"] <= 0.975 and sim_yes["net_profit_if_win_usd"] >= 1.0:
                    # Estimasi probabilitas berdasarkan seberapa jauh suhu turun & sisa jam
                    prob = 98.5 if (margin_below_peak >= 2.0 and hours_remaining <= 3.5) else (
                        96.0 if (margin_below_peak >= 1.2 and hours_remaining <= 5.0) else 92.5
                    )
                    high_prob_bets.append({
                        "event_title": ev.get("title"),
                        "slug": ev.get("slug"),
                        "url": f"https://polymarket.com/event/{ev.get('slug')}",
                        "icao": icao,
                        "station_tz": meteo.get("timezone"),
                        "target_date": target_date,
                        "local_now": local_now.strftime("%Y-%m-%d %H:%M"),
                        "hours_remaining": round(hours_remaining, 1),
                        "kind": kind,
                        "unit": unit,
                        "bracket": label,
                        "side": "BUY YES",
                        "lock_type": "LATE_DAY_LOCK_YES",
                        "est_win_prob_pct": prob,
                        "market_price": sim_yes["best_ask"],
                        "edge_pct": round(prob - sim_yes["best_ask"] * 100.0, 2),
                        "sim_100": sim_yes,
                        "metar_obs_max": round(obs_max, 1),
                        "metar_obs_max_rounded": obs_max_rounded,
                        "latest_temp": round(latest_temp, 1),
                        "fc_rem_max": round(fc_rem_max, 1),
                        "trend_3h": trend_3h,
                        "reason": (
                            f"Sudah pukul {local_now.strftime('%H:%M')} lokal (sisa {hours_remaining:.1f} jam). "
                            f"Puncak METAR {icao} hari ini {obs_max:.1f}°{unit} (bulat {obs_max_rounded}°{unit}), "
                            f"suhu terbaru sudah turun ke {latest_temp:.1f}°{unit} & prakiraan sisa jam maks {fc_rem_max:.1f}°{unit} "
                            f"(selisih {margin_below_peak:.1f}°{unit} di bawah puncak). Kemungkinan besar puncak hari ini sudah terkunci di '{label}'!"
                        ),
                    })

            # Kasus C: BRACKET JAUH DI ATAS PRAKIRAAN (High-Prob NO pada malam hari / hari ini)
            if (
                kind == "highest"
                and obs_max_rounded is not None
                and lo >= max(obs_max_rounded, polymarket_round_half_up(fc_rem_max or obs_max)) + 2
                and -0.5 <= hours_remaining <= 10.0
                and 0.40 <= sim_no["best_ask"] <= 0.975
                and sim_no["net_profit_if_win_usd"] >= 1.5
            ):
                gap = lo - max(obs_max, fc_rem_max or obs_max)
                prob = 99.0 if gap >= 3.0 else 96.5
                high_prob_bets.append({
                    "event_title": ev.get("title"),
                    "slug": ev.get("slug"),
                    "url": f"https://polymarket.com/event/{ev.get('slug')}",
                    "icao": icao,
                    "station_tz": meteo.get("timezone"),
                    "target_date": target_date,
                    "local_now": local_now.strftime("%Y-%m-%d %H:%M"),
                    "hours_remaining": round(hours_remaining, 1),
                    "kind": kind,
                    "unit": unit,
                    "bracket": label,
                    "side": "BUY NO",
                    "lock_type": "OUT_OF_RANGE_NO",
                    "est_win_prob_pct": prob,
                    "market_price": sim_no["best_ask"],
                    "edge_pct": round(prob - sim_no["best_ask"] * 100.0, 2),
                    "sim_100": sim_no,
                    "metar_obs_max": round(obs_max, 1),
                    "metar_obs_max_rounded": obs_max_rounded,
                    "latest_temp": round(latest_temp, 1) if latest_temp is not None else None,
                    "fc_rem_max": round(fc_rem_max, 1) if fc_rem_max is not None else None,
                    "trend_3h": trend_3h,
                    "reason": (
                        f"Bracket '{label}' berada {gap:.1f}°{unit} di atas puncak METAR ({obs_max:.1f}°{unit}) "
                        f"dan prakiraan sisa jam ({fc_rem_max:.1f}°{unit}) dengan sisa waktu hanya {hours_remaining:.1f} jam."
                    ),
                })

            # Kasus D: LOWEST temperature — sudah pasti kalah (obs_min_rounded < lo) -> BUY NO 99.5%
            if kind == "lowest" and obs_min_rounded is not None and obs_min_rounded < lo:
                if 0.05 <= sim_no["best_ask"] <= 0.985 and sim_no["net_profit_if_win_usd"] >= 0.50:
                    high_prob_bets.append({
                        "event_title": ev.get("title"),
                        "slug": ev.get("slug"),
                        "url": f"https://polymarket.com/event/{ev.get('slug')}",
                        "icao": icao,
                        "station_tz": meteo.get("timezone"),
                        "target_date": target_date,
                        "local_now": local_now.strftime("%Y-%m-%d %H:%M"),
                        "hours_remaining": round(hours_remaining, 1),
                        "kind": kind,
                        "unit": unit,
                        "bracket": label,
                        "side": "BUY NO",
                        "lock_type": "MATHEMATICAL_LOCK_NO",
                        "est_win_prob_pct": 99.5,
                        "market_price": sim_no["best_ask"],
                        "edge_pct": round(99.5 - sim_no["best_ask"] * 100.0, 2),
                        "sim_100": sim_no,
                        "metar_obs_max": round(obs_min, 1),
                        "metar_obs_max_rounded": obs_min_rounded,
                        "latest_temp": round(latest_temp, 1) if latest_temp is not None else None,
                        "fc_rem_max": round(fc_rem_min, 1) if fc_rem_min is not None else None,
                        "trend_3h": trend_3h,
                        "reason": (
                            f"METAR resmi {icao} hari ini SUDAH menyentuh suhu minimum {obs_min:.1f}°{unit} "
                            f"(bulat {obs_min_rounded}°{unit}), di bawah batas '{label}' → BUY NO hampir 100% pasti menang!"
                        ),
                    })

        enriched_events.append({
            "event_title": ev.get("title"),
            "slug": ev.get("slug"),
            "url": f"https://polymarket.com/event/{ev.get('slug')}",
            "icao": icao,
            "timezone": meteo.get("timezone"),
            "target_date": target_date,
            "local_now": local_now.strftime("%Y-%m-%d %H:%M"),
            "sunset_local": sunset_local,
            "hours_remaining": round(hours_remaining, 1),
            "kind": kind,
            "unit": unit,
            "volume_24h": round(x["volume_24h"], 0),
            "metar_count_today": len(day_temps),
            "metar_last5": [f"{tm}={val:.1f}" for tm, val, _ in sorted(day_temps, reverse=True)[:5]],
            "metar_obs_max": round(obs_max, 1) if obs_max is not None else None,
            "metar_obs_min": round(obs_min, 1) if obs_min is not None else None,
            "metar_obs_max_rounded": obs_max_rounded,
            "latest_temp": round(latest_temp, 1) if latest_temp is not None else None,
            "latest_local_time": latest_local_time,
            "trend_3h": trend_3h,
            "cloud_cover_pct": cloud_now,
            "wind_kmh": wind_now,
            "humidity_pct": hum_now,
            "fc_rem_max": round(fc_rem_max, 1) if fc_rem_max is not None else None,
            "fc_full_max": round(fc_full_max, 1) if fc_full_max is not None else None,
            "projected_rounded": projected_rounded,
            "brackets": [b for b in brackets_summary if b["yes_ask"] > 0.01 or b["no_ask"] < 0.99],
        })

    # Urutkan kandidat terbaik berdasarkan edge positif, probabilitas tertinggi, dan profit bersih $100
    high_prob_bets.sort(
        key=lambda b: (b["edge_pct"] > 0, b["est_win_prob_pct"], b["edge_pct"], b["sim_100"]["net_profit_if_win_usd"]),
        reverse=True,
    )

    return {
        "scanned_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scan_seconds": round(time.time() - t0, 2),
        "budget_usd": budget_usd,
        "events_analyzed": len(enriched_events),
        "high_prob_bets_count": len(high_prob_bets),
        "high_prob_bets": high_prob_bets[:25],
        "events": enriched_events,
    }


def call_gemini_analyzer(dataset: Dict[str, Any], model: str = "gemini-flash-latest") -> Optional[Dict[str, Any]]:
    """
    Kirim seluruh data METAR resmi + Open-Meteo (suhu, sunset, awan, angin) + orderbook CLOB
    ke Gemini API untuk menghasilkan saran pembelian detail dengan peluang menang mendekati 100%.
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None

    # Urutkan event berdasarkan sisa jam terkecil agar Gemini memprioritaskan yang segera cair
    sorted_evs = sorted(dataset["events"], key=lambda e: e.get("hours_remaining", 99))
    compact_payload = {
        "scanned_at_utc": dataset["scanned_at_utc"],
        "budget_usd": dataset["budget_usd"],
        "pre_detected_high_prob": dataset["high_prob_bets"][:10],
        "all_24h_events": sorted_evs[:24],
    }

    prompt = (
        "Kamu adalah analis kuantitatif meteorologi & prediction market Polymarket kelas dunia.\n"
        "Tugasmu: analisis SEMUA data resmi METAR bandara (sumber resolusi langsung Polymarket), "
        "jam matahari terbenam (sunset_local), tutupan awan, angin, prakiraan sisa jam Open-Meteo, "
        "dan kedalaman orderbook CLOB (termasuk top3 levels & safe_buy_usd dengan batas slippage maks +2¢).\n\n"
        "ATURAN WAJIB (RESOLUSI + PROTEKSI LIKUIDITAS):\n"
        "- Hanya routine METAR (bukan SPECI) pada tanggal lokal stasiun yang dihitung.\n"
        "- Pembulatan half-up (16.5 -> 17, -8.5 -> -8).\n"
        "- Jika suhu maks METAR hari ini sudah melampaui batas atas bracket, bracket itu 100% KALAH (BUY NO pasti menang).\n"
        "- PROTEKSI SLIPPAGE SANGAT PENTING: JANGAN PERNAH menyarankan beli penuh $100 jika likuiditas di harga wajar "
        "(yes_safe_buy_usd / no_safe_buy_usd) hanya $5 atau $15! Set `recommended_buy_usd` <= `safe_buy_usd` dan "
        "wajib berikan `max_limit_price` (pakai Limit Order, bukan Market Order), serta hitung `est_net_profit_usd` "
        "sesuai `safe_profit` (bukan angka khayalan $100 kalau bukunya tipis!).\n"
        "- Hindari menyarankan bracket jika `safe_buy_usd < 5` atau `safe_profit < 0.25`.\n\n"
        "Pilih 3 sampai 6 saran pembelian TERBAIK dengan estimasi probabilitas kemenangan >= 94% (utamakan >= 98%) "
        "yang masih memiliki profit bersih positif. Urutkan dari yang paling aman & paling likuid.\n"
        "Jawab HANYA dalam JSON ketat sesuai skema berikut:\n"
        "{\n"
        '  "summary_id": "ringkasan kondisi pasar cuaca 24 jam & peluang terbaik saat ini (2-3 kalimat)",\n'
        '  "top_picks": [\n'
        "    {\n"
        '      "rank": 1,\n'
        '      "event_title": "persis seperti di data",\n'
        '      "url": "https://polymarket.com/event/...",\n'
        '      "icao": "SAEZ",\n'
        '      "hours_remaining": 13.7,\n'
        '      "bracket": "31°C",\n'
        '      "action": "BUY YES atau BUY NO",\n'
        '      "win_probability_pct": 99.2,\n'
        '      "vwap_price": 0.96,\n'
        '      "max_limit_price": 0.98,\n'
        '      "recommended_buy_usd": 100.0,\n'
        '      "safe_liquidity_usd": 455.6,\n'
        '      "shares_to_buy": 104.1,\n'
        '      "fillable_budget": true,\n'
        '      "est_net_profit_usd": 4.13,\n'
        '      "risk_level": "Sangat Rendah | Rendah | Sedang",\n'
        '      "reasoning_id": "penjelasan detail berbasis METAR, sunset, prakiraan sisa jam, dan kedalaman orderbook",\n'
        '      "caution_id": "risiko tail/pembulatan 0.5 derajat atau peringatan jika likuiditas tipis"\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"DATA LIVE:\n{json.dumps(compact_payload, ensure_ascii=False)}"
    )

    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    models_to_try = list(dict.fromkeys([
        model, "gemini-3-flash-preview", "gemini-flash-lite-latest", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"
    ]))
    last_err = ""
    for m_name in models_to_try:
        url = f"{GEMINI_API_BASE}/{m_name}:generateContent"
        try:
            resp = http_json(url, payload=body, timeout=35, extra_headers={"x-goog-api-key": api_key})
            text = resp["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
            parsed["model_used"] = m_name
            return parsed
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                raw_e = exc.read()
                if raw_e[:2] == b"\x1f\x8b":
                    raw_e = gzip.decompress(raw_e)
                err_body = raw_e.decode("utf-8", errors="ignore")[:240]
            except Exception:
                pass
            last_err = f"HTTP {exc.code}: {err_body or exc}"
            if exc.code in (404, 429, 500, 503):
                continue
            break
        except Exception as exc:
            last_err = str(exc)
            continue

    print(f"[warn] Gagal memanggil Gemini API ({model}): {last_err}", file=sys.stderr)
    return {"error": last_err, "model_used": model}


def print_weather_report(dataset: Dict[str, Any], gemini_res: Optional[Dict[str, Any]]) -> None:
    print("=" * 82)
    print(
        f"POLYMARKET WEATHER BOT (24 JAM) | {dataset['scanned_at_utc']} | {dataset['scan_seconds']}s | "
        f"Event Dianalisis: {dataset['events_analyzed']}"
    )
    print("=" * 82)

    if gemini_res and not gemini_res.get("error"):
        print(f"\n>>> HASIL ANALISA GEMINI AI ({gemini_res.get('model_used')}) <<<")
        print("Ringkasan:", gemini_res.get("summary_id", ""))
        for i, p in enumerate(gemini_res.get("top_picks") or [], 1):
            rec_usd = p.get("recommended_buy_usd", dataset["budget_usd"])
            lim_p = p.get("max_limit_price", p.get("vwap_price"))
            safe_liq = p.get("safe_liquidity_usd", "-")
            print(
                f"\n  #{p.get('rank', i)} [{p.get('action')}] {p.get('event_title')} — '{p.get('bracket')}' ({p.get('icao')}, sisa {p.get('hours_remaining')}j)\n"
                f"     Win Prob   : {p.get('win_probability_pct')}% | Limit Max: ${lim_p} (VWAP ${p.get('vwap_price')})\n"
                f"     Saran Beli : ${rec_usd} ({p.get('shares_to_buy')} sh) | Likuiditas Aman: ${safe_liq} | Fillable Penuh: {p.get('fillable_budget')}\n"
                f"     Profit     : +${p.get('est_net_profit_usd')} (berdasar nominal aman) | Risiko: {p.get('risk_level')}\n"
                f"     Alasan     : {p.get('reasoning_id')}\n"
                f"     Waspada    : {p.get('caution_id')}\n"
                f"     Link       : {p.get('url')}"
            )
    elif gemini_res and gemini_res.get("error"):
        print(f"\n[Error Gemini API] {gemini_res.get('error')}")
    else:
        print("\n[Info] GEMINI_API_KEY belum diatur di .env — menampilkan hasil Detektor Meteorologi + METAR Resmi:")

    print(f"\n>>> TOP BET PROBABILITAS HAMPIR 100% (Modal ${dataset['budget_usd']:.0f}) <<<")
    if not dataset["high_prob_bets"]:
        print("  Belum ditemukan bet lock-in dengan profit bersih positif saat ini.")
        return

    for i, b in enumerate(dataset["high_prob_bets"][:10], 1):
        s = b["sim_100"]
        print(
            f"\n#{i} [{b['side']} · {b['lock_type']}] {b['event_title']} — Bracket: '{b['bracket']}' ({b['icao']})\n"
            f"   Waktu Lokal : {b['local_now']} ({b['station_tz']}) | Sisa: {b['hours_remaining']} jam\n"
            f"   Data Cuaca  : METAR Maks={b['metar_obs_max']}°{b['unit']} (bulat {b['metar_obs_max_rounded']}°{b['unit']}) | "
            f"Terbaru={b['latest_temp']}°{b['unit']} | Prakiraan Sisa={b['fc_rem_max']}°{b['unit']}\n"
            f"   Peluang     : Est. Menang {b['est_win_prob_pct']}% vs Harga Pasar ${b['market_price']:.3f} (Edge {b['edge_pct']:+.1f}%)\n"
            f"   Modal $100  : Bisa penuh={'YA' if s['fillable_100'] else 'SEBAGIAN ($'+str(s['spent_usd'])+')'} | "
            f"Best Depth=${s['best_depth_usd']:,.0f} | Beli {s['shares']} sh (Fee ${s['fee_usd']}) -> "
            f"PROFIT BERSIH: +${s['net_profit_if_win_usd']:.2f} (+{s['roi_if_win_pct']}%)\n"
            f"   Alasan      : {b['reason']}\n"
            f"   Link        : {b['url']}"
        )


def main() -> None:
    load_dotenv_simple(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

    parser = argparse.ArgumentParser(description="Polymarket 24h Weather Bot + Gemini AI Analyzer")
    parser.add_argument("--max-events", type=int, default=35, help="Jumlah event cuaca teraktif (default: 35)")
    parser.add_argument("--capital", type=float, default=100.0, help="Simulasi modal USD (default: 100)")
    parser.add_argument("--gemini-model", type=str, default="gemini-flash-latest", help="Model Gemini API (default: gemini-flash-latest)")
    parser.add_argument("--watch", action="store_true", help="Pantau berkala terus-menerus")
    parser.add_argument("--interval", type=int, default=120, help="Interval scan detik saat --watch (default: 120)")
    parser.add_argument("--json-out", type=str, default="weather_latest.json", help="File simpan output JSON")
    args = parser.parse_args()

    while True:
        dataset = collect_weather_intelligence(max_events=args.max_events, budget_usd=args.capital)
        gemini_res = call_gemini_analyzer(dataset, model=args.gemini_model)
        dataset["gemini_analysis"] = gemini_res
        print_weather_report(dataset, gemini_res)

        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as f:
                json.dump(dataset, f, indent=2, ensure_ascii=False)

        if not args.watch:
            break
        time.sleep(max(30, args.interval))


if __name__ == "__main__":
    main()
