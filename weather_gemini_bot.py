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


def parse_metar_temp_c(raw_ob: str, json_temp: Any) -> Tuple[Optional[float], bool]:
    """
    Ikuti aturan resmi Polymarket:
    1) Abaikan jika diawali 'SPECI'
    2) Cek remark grup T diikuti 8 digit (T01390133 -> +13.9C, T10171022 -> -1.7C) -> presisi 0.1°C
    3) Jika tidak ada T-group, pakai grup body TT/DD (atau json_temp) -> presisi integer ±0.5°C
    Mengembalikan (temp_c, has_t_group).
    """
    raw = (raw_ob or "").strip()
    if raw.startswith("SPECI"):
        return None, False

    m_t = re.search(r"\bT([01])(\d{3})\d{4}\b", raw)
    if m_t:
        sign = -1.0 if m_t.group(1) == "1" else 1.0
        return sign * (int(m_t.group(2)) / 10.0), True

    m_body = re.search(r"\s(M?\d{2})/(M?\d{2})\s", " " + raw + " ")
    if m_body:
        t_str = m_body.group(1)
        return float(-int(t_str[1:]) if t_str.startswith("M") else int(t_str)), False

    if json_temp is not None:
        try:
            return float(json_temp), False
        except (TypeError, ValueError):
            pass
    return None, False


def parse_metar_obs_time_utc(
    raw_ob: str,
    report_time: Any = None,
    obs_time: Any = None,
) -> Optional[dt.datetime]:
    """
    Parse waktu observasi UTC presisi MENIT langsung dari teks `rawOb` (`DDHHMMZ`, mis. `180551Z` -> 05:51 UTC).
    PENTING: API `aviationweather.gov` membulatkan field `reportTime` ke jam bulat terdekat (mis. `180551Z` -> `06:00:00Z`),
    yang bisa memicu jebakan batas tengah malam (`23:51` kemarin terbaca sebagai `00:00` hari ini!).
    Fallback ke `obsTime` (epoch) lalu `reportTime` ISO hanya jika `rawOb` tidak memiliki `DDHHMMZ`.
    """
    ref_dt: Optional[dt.datetime] = None
    obs_epoch_dt: Optional[dt.datetime] = None
    if obs_time is not None:
        try:
            obs_epoch_dt = dt.datetime.fromtimestamp(float(obs_time), tz=dt.timezone.utc)
            ref_dt = obs_epoch_dt
        except (TypeError, ValueError, OSError):
            obs_epoch_dt = None
    if ref_dt is None and report_time:
        try:
            ref_dt = dt.datetime.fromisoformat(str(report_time).replace("Z", "+00:00"))
            if ref_dt.tzinfo is None:
                ref_dt = ref_dt.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            ref_dt = None

    raw = (raw_ob or "").strip()
    m_ts = re.search(r"\b(\d{2})(\d{2})(\d{2})Z\b", raw)
    if m_ts:
        dd = int(m_ts.group(1))
        hh = int(m_ts.group(2))
        mm = int(m_ts.group(3))
        if 1 <= dd <= 31 and 0 <= hh <= 23 and 0 <= mm <= 59:
            anchor = ref_dt or dt.datetime.now(dt.timezone.utc)
            ym_candidates = [
                (anchor.year, anchor.month),
                (anchor.year - 1, 12) if anchor.month == 1 else (anchor.year, anchor.month - 1),
                (anchor.year + 1, 1) if anchor.month == 12 else (anchor.year, anchor.month + 1),
            ]
            best_dt: Optional[dt.datetime] = None
            best_diff = 1e18
            for yy, mo in ym_candidates:
                try:
                    cand = dt.datetime(yy, mo, dd, hh, mm, 0, tzinfo=dt.timezone.utc)
                except ValueError:
                    continue
                diff = abs((cand - anchor).total_seconds())
                if diff < best_diff:
                    best_diff = diff
                    best_dt = cand
            if best_dt is not None and best_diff <= 48 * 3600:
                return best_dt

    if obs_epoch_dt is not None:
        return obs_epoch_dt
    return ref_dt


def round_price_to_tick(price: float, tick: float = 0.01) -> float:
    """Bulatkan harga CLOB ke kelipatan tick size valid (0.01 atau 0.001) dalam batas 0.001..0.999."""
    t = tick if (tick and 0.0005 <= tick <= 0.05) else 0.01
    decimals = 3 if t < 0.009 else 2
    val = round(round(price / t) * t, decimals)
    max_p = round(1.0 - t, decimals)
    return max(t, min(max_p, val))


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


def delta_to_c(delta: float, unit: str) -> float:
    """Normalisasi selisih suhu ke °C agar batas margin °F dan °C setara secara fisika."""
    return (delta * 5.0 / 9.0) if unit == "F" else delta


def c_to_delta(delta_c: float, unit: str) -> float:
    """Konversi selisih suhu °C ke satuan market (°F atau °C)."""
    return (delta_c * 9.0 / 5.0) if unit == "F" else delta_c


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


ALLOC_PCT_BY_LOCK = {
    "MATHEMATICAL_LOCK": 0.40,
    "MATHEMATICAL_LOCK_NO": 0.40,
    "POST_SUNSET_LOCK": 0.25,
    "LOWEST_EVENING_LOCK": 0.25,
    "LATE_DAY_LOCK_YES": 0.25,
    "LATE_DAY_LOCK_YES_LOWEST": 0.25,
    "OUT_OF_RANGE_NO": 0.25,
    "LATE_AFTERNOON_COOLING_LOCK": 0.15,
}

VALID_RISK_PROFILES = ("strict", "aggressive", "bold", "turbo")
DEFAULT_MAX_POSITION_PCT = 10.0


def clamp_max_position_pct(val: Any, default: float = DEFAULT_MAX_POSITION_PCT) -> float:
    """Normalisasi batas maks ukuran 1 posisi (% dari Total Portofolio) dalam rentang aman 2%–50%."""
    try:
        v = float(val)
    except (TypeError, ValueError):
        v = float(default)
    return round(max(2.0, min(50.0, v)), 2)


RISK_PROFILES: Dict[str, Dict[str, Any]] = {
    "strict": {
        "name": "strict",
        "label": "1. Ketat ~99% (Konservatif)",
        "short_label": "Ketat ~99%",
        "min_win_prob_pct": 98.5,
        "min_ev_edge_pct": 0.8,
        "no_margin_c": 2.5,
        "out_of_range_after_ss_c": 2.5,
        "out_of_range_before_ss_c": 2.5,
        "out_of_range_lowest_c": 2.5,
        "yes_post_ss_drop_c": 2.0,
        "yes_post_ss_detect_c": 2.0,
        "yes_late_aft_drop_c": 2.5,
        "yes_late_aft_hour": 14.5,
        "yes_late_aft_before_ss_h": 2.5,
        "yes_late_aft_trend_c": -0.5,
        "yes_late_aft_spread_c": 1.5,
        "yes_late_aft_min_ask": 0.88,
        "lowest_min_hour": 18.0,
        "lowest_max_hrs_rem": 6.0,
        "lowest_above_c": 2.0,
        "lowest_detect_above_c": 2.0,
        "lowest_min_ask": 0.80,
        "highest_min_ask": 0.85,
        "max_model_spread_c": 2.2,
        "detect_model_spread_c": 2.2,
        "detect_oor_spread_c": 2.2,
        "max_bid_ask_spread": 0.08,
        "min_best_bid": 0.75,
        "min_bid_depth_5c": 10.0,
        "peak_start_offset_h": -0.5,
        "peak_start_floor_h": 12.0,
        "peak_yes_offset_h": 0.5,
        "early_peak_start_h": 12.0,
        "early_peak_yes_h": 13.5,
        "no_peak_start_h": 14.0,
        "mature_before_ss_h": -2.0,
        "city_cap_high_pct": 0.50,
        "city_cap_pre_pct": 0.25,
        "prompt_desc": (
            "MODE 1 — KETAT AKURASI ~99%: pilih peluang sangat aman >= 98.5% dengan margin BUY NO >= 2.5°C, "
            "penurunan BUY YES >= 2.0°C, dan +EV kuat."
        ),
        "alloc_by_lock": {
            "MATHEMATICAL_LOCK": 0.40,
            "MATHEMATICAL_LOCK_NO": 0.40,
            "POST_SUNSET_LOCK": 0.25,
            "LOWEST_EVENING_LOCK": 0.25,
            "LATE_DAY_LOCK_YES": 0.25,
            "LATE_DAY_LOCK_YES_LOWEST": 0.25,
            "OUT_OF_RANGE_NO": 0.25,
            "LATE_AFTERNOON_COOLING_LOCK": 0.15,
        },
    },
    "aggressive": {
        "name": "aggressive",
        "label": "2. Agresif Terukur (≥96%, +EV)",
        "short_label": "Agresif ≥96%",
        "min_win_prob_pct": 96.0,
        "min_ev_edge_pct": 0.5,
        "no_margin_c": 1.7,
        "out_of_range_after_ss_c": 1.7,
        "out_of_range_before_ss_c": 1.7,
        "out_of_range_lowest_c": 1.7,
        "yes_post_ss_drop_c": 1.0,
        "yes_post_ss_detect_c": 1.0,
        "yes_late_aft_drop_c": 1.3,
        "yes_late_aft_hour": 13.5,
        "yes_late_aft_before_ss_h": 3.5,
        "yes_late_aft_trend_c": -0.2,
        "yes_late_aft_spread_c": 2.0,
        "yes_late_aft_min_ask": 0.75,
        "lowest_min_hour": 16.0,
        "lowest_max_hrs_rem": 8.0,
        "lowest_above_c": 1.2,
        "lowest_detect_above_c": 1.2,
        "lowest_min_ask": 0.72,
        "highest_min_ask": 0.75,
        "max_model_spread_c": 2.8,
        "detect_model_spread_c": 2.8,
        "detect_oor_spread_c": 2.8,
        "max_bid_ask_spread": 0.10,
        "min_best_bid": 0.65,
        "min_bid_depth_5c": 8.0,
        "peak_start_offset_h": -1.5,
        "peak_start_floor_h": 11.5,
        "peak_yes_offset_h": 0.0,
        "early_peak_start_h": 11.0,
        "early_peak_yes_h": 12.5,
        "no_peak_start_h": 13.0,
        "mature_before_ss_h": -3.5,
        "city_cap_high_pct": 0.55,
        "city_cap_pre_pct": 0.30,
        "prompt_desc": (
            "MODE 2 — AGRESIF TERUKUR (BACKTEST 30 HARI: 97.5% WR): tangkap peluang +EV nyata dengan probabilitas >= 96.0%, "
            "margin BUY NO >= 1.7°C, penurunan BUY YES pasca-sunset >= 1.0°C (pra-sunset >= 1.3°C), dan likuiditas sehat. "
            "JANGAN bersikap terlalu takut terhadap kandidat yang sudah lolos kalkulasi kuantitatif!"
        ),
        "alloc_by_lock": {
            "MATHEMATICAL_LOCK": 0.45,
            "MATHEMATICAL_LOCK_NO": 0.45,
            "POST_SUNSET_LOCK": 0.30,
            "LOWEST_EVENING_LOCK": 0.30,
            "LATE_DAY_LOCK_YES": 0.30,
            "LATE_DAY_LOCK_YES_LOWEST": 0.30,
            "OUT_OF_RANGE_NO": 0.30,
            "LATE_AFTERNOON_COOLING_LOCK": 0.20,
        },
    },
    "bold": {
        "name": "bold",
        "label": "3. Berani Terukur (≥94%, Ramai)",
        "short_label": "Berani ≥94%",
        "min_win_prob_pct": 94.0,
        "min_ev_edge_pct": 0.4,
        "no_margin_c": 1.2,
        "out_of_range_after_ss_c": 1.2,
        "out_of_range_before_ss_c": 1.2,
        "out_of_range_lowest_c": 1.2,
        "yes_post_ss_drop_c": 0.8,
        "yes_post_ss_detect_c": 0.8,
        "yes_late_aft_drop_c": 1.0,
        "yes_late_aft_hour": 13.0,
        "yes_late_aft_before_ss_h": 4.0,
        "yes_late_aft_trend_c": 0.0,
        "yes_late_aft_spread_c": 2.4,
        "yes_late_aft_min_ask": 0.70,
        "lowest_min_hour": 15.0,
        "lowest_max_hrs_rem": 9.0,
        "lowest_above_c": 0.9,
        "lowest_detect_above_c": 0.9,
        "lowest_min_ask": 0.68,
        "highest_min_ask": 0.70,
        "max_model_spread_c": 3.2,
        "detect_model_spread_c": 3.2,
        "detect_oor_spread_c": 3.2,
        "max_bid_ask_spread": 0.12,
        "min_best_bid": 0.60,
        "min_bid_depth_5c": 6.0,
        "peak_start_offset_h": -2.0,
        "peak_start_floor_h": 11.0,
        "peak_yes_offset_h": -0.5,
        "early_peak_start_h": 10.5,
        "early_peak_yes_h": 12.0,
        "no_peak_start_h": 12.5,
        "mature_before_ss_h": -4.0,
        "city_cap_high_pct": 0.55,
        "city_cap_pre_pct": 0.30,
        "prompt_desc": (
            "MODE 3 — BERANI TERUKUR (FREKUENSI TINGGI ~94-95% WR): aktif tangkap peluang +EV dengan probabilitas >= 94.0%, "
            "margin BUY NO >= 1.2°C, penurunan BUY YES pasca-sunset >= 0.8°C (pra-sunset >= 1.0°C). "
            "Ukuran posisi sudah dibatasi ketat oleh cap % portofolio, jadi JANGAN takut mengeksekusi sinyal valid kecuali ada red-flag meteorologi nyata!"
        ),
        "alloc_by_lock": {
            "MATHEMATICAL_LOCK": 0.45,
            "MATHEMATICAL_LOCK_NO": 0.45,
            "POST_SUNSET_LOCK": 0.30,
            "LOWEST_EVENING_LOCK": 0.30,
            "LATE_DAY_LOCK_YES": 0.30,
            "LATE_DAY_LOCK_YES_LOWEST": 0.30,
            "OUT_OF_RANGE_NO": 0.30,
            "LATE_AFTERNOON_COOLING_LOCK": 0.20,
        },
    },
    "turbo": {
        "name": "turbo",
        "label": "4. Turbo / Nekat (≥91%, Risiko Tinggi!)",
        "short_label": "Turbo ≥91%",
        "min_win_prob_pct": 91.0,
        "min_ev_edge_pct": 0.3,
        "no_margin_c": 0.6,
        "out_of_range_after_ss_c": 0.6,
        "out_of_range_before_ss_c": 0.6,
        "out_of_range_lowest_c": 0.6,
        "yes_post_ss_drop_c": 0.5,
        "yes_post_ss_detect_c": 0.5,
        "yes_late_aft_drop_c": 0.7,
        "yes_late_aft_hour": 12.5,
        "yes_late_aft_before_ss_h": 4.5,
        "yes_late_aft_trend_c": 0.2,
        "yes_late_aft_spread_c": 3.0,
        "yes_late_aft_min_ask": 0.65,
        "lowest_min_hour": 14.0,
        "lowest_max_hrs_rem": 10.0,
        "lowest_above_c": 0.6,
        "lowest_detect_above_c": 0.6,
        "lowest_min_ask": 0.62,
        "highest_min_ask": 0.65,
        "max_model_spread_c": 3.8,
        "detect_model_spread_c": 3.8,
        "detect_oor_spread_c": 3.8,
        "max_bid_ask_spread": 0.15,
        "min_best_bid": 0.55,
        "min_bid_depth_5c": 5.0,
        "peak_start_offset_h": -2.5,
        "peak_start_floor_h": 10.5,
        "peak_yes_offset_h": -1.0,
        "early_peak_start_h": 10.0,
        "early_peak_yes_h": 11.5,
        "no_peak_start_h": 12.0,
        "mature_before_ss_h": -4.5,
        "city_cap_high_pct": 0.55,
        "city_cap_pre_pct": 0.30,
        "prompt_desc": (
            "MODE 4 — TURBO / NEKAT (RISIKO TINGGI, FREKUENSI MAKSIMAL >= 91% +EV): tangkap seluruh peluang +EV >= 91.0% "
            "dengan margin BUY NO >= 0.6°C dan penurunan BUY YES pasca-sunset >= 0.5°C (pra-sunset >= 0.7°C). "
            "Risiko dikendalikan lewat cap kecil % portofolio per posisi; hanya VETO bila ada ancaman front cuaca atau anomali berat yang jelas!"
        ),
        "alloc_by_lock": {
            "MATHEMATICAL_LOCK": 0.45,
            "MATHEMATICAL_LOCK_NO": 0.45,
            "POST_SUNSET_LOCK": 0.30,
            "LOWEST_EVENING_LOCK": 0.30,
            "LATE_DAY_LOCK_YES": 0.30,
            "LATE_DAY_LOCK_YES_LOWEST": 0.30,
            "OUT_OF_RANGE_NO": 0.30,
            "LATE_AFTERNOON_COOLING_LOCK": 0.20,
        },
    },
}


def get_risk_profile(profile_name: str = "strict") -> Dict[str, Any]:
    key = str(profile_name or "strict").strip().lower()
    return RISK_PROFILES.get(key, RISK_PROFILES["strict"])


def get_alloc_pct(lock_type: str, risk_profile: str = "strict") -> float:
    """Alokasi maks (% dari total modal) sesuai tingkat kepastian sinyal & profil risiko."""
    prof = get_risk_profile(risk_profile)
    return float((prof.get("alloc_by_lock") or ALLOC_PCT_BY_LOCK).get(lock_type, 0.25))


def simulate_buy_100(
    asks_raw: List[Dict[str, Any]],
    market: Dict[str, Any],
    budget: float = 100.0,
    max_slippage: float = 0.02,
    max_price_cap: float = 0.985,
    bids_raw: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Simulasi beli di orderbook CLOB live level-per-level dengan 2-Sided Liquidity & Slippage Guard:
      - Sort `asks` ascending dan `bids` descending (CLOB /books tidak selalu terurut).
      - Menghitung `best_bid`, `bid_ask_spread`, dan `bid_depth_5c_usd` (likuiditas keluar / anti fake-ask).
      - Menghitung SAFE walk hanya pada level <= min(best_ask + max_slippage, max_price_cap)
        sesuai `budget` alokasi (tidak pernah memaksa menyapu harga mahal).
    """
    levels = sorted(
        [(float(x["price"]), float(x["size"])) for x in (asks_raw or []) if float(x["price"]) > 0 and float(x["size"]) > 0],
        key=lambda x: x[0],
    )
    bid_levels = sorted(
        [(float(x["price"]), float(x["size"])) for x in (bids_raw or []) if float(x["price"]) > 0 and float(x["size"]) > 0],
        key=lambda x: x[0],
        reverse=True,
    )
    best_bid = bid_levels[0][0] if bid_levels else 0.0
    bid_depth_5c = sum(p * s for p, s in bid_levels if best_bid > 0 and p >= best_bid - 0.05 - 1e-9)

    if not levels:
        return {
            "fillable_100": False,
            "full_budget_safe": False,
            "spent_usd": 0.0,
            "fee_usd": 0.0,
            "best_ask": 0.0,
            "best_bid": round(best_bid, 4),
            "bid_ask_spread": 1.0,
            "bid_depth_5c_usd": round(bid_depth_5c, 2),
            "best_depth_usd": 0.0,
            "vwap": 0.0,
            "levels_used": 0,
            "shares": 0.0,
            "payout_if_win_usd": 0.0,
            "net_profit_if_win_usd": -budget,
            "roi_if_win_pct": -100.0,
            "safe_limit_price": 0.0,
            "safe_buy_usd": 0.0,
            "safe_total_liquidity_usd": 0.0,
            "safe_vwap": 0.0,
            "safe_shares": 0.0,
            "safe_fee_usd": 0.0,
            "safe_net_profit_usd": 0.0,
            "safe_roi_pct": 0.0,
            "safe_breakeven_prob_pct": 100.0,
            "top3_levels": [],
            "safe_levels": [],
        }

    best_p, best_s = levels[0]
    bid_ask_spread = round(max(0.0, best_p - best_bid), 4) if best_bid > 0 else 1.0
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
    safe_levels_out: List[Dict[str, float]] = []
    for p, s in levels:
        unit_fee = calc_taker_fee(p, market)
        unit_total = p + unit_fee
        if p > safe_limit + 1e-9 or unit_total >= 1.0:
            break
        safe_levels_out.append({"price": p, "size": s})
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
    safe_breakeven_pct = ((safe_spent / safe_shares) * 100.0) if safe_shares > 0 else 100.0

    return {
        "fillable_100": spent >= budget * 0.98,
        "full_budget_safe": safe_spent >= budget * 0.98,
        "spent_usd": round(spent, 2),
        "fee_usd": round(fee, 2),
        "best_ask": round(best_p, 4),
        "best_bid": round(best_bid, 4),
        "bid_ask_spread": bid_ask_spread,
        "bid_depth_5c_usd": round(bid_depth_5c, 2),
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
        "safe_breakeven_prob_pct": round(safe_breakeven_pct, 2),
        "top3_levels": top3,
        "safe_levels": safe_levels_out,
    }


def calc_expected_value(win_prob_pct: float, safe_spent: float, safe_profit: float) -> Tuple[float, float]:
    """Hitung Expected Value (USD dan %) untuk order aman."""
    if safe_spent <= 0:
        return 0.0, 0.0
    p = max(0.0, min(1.0, win_prob_pct / 100.0))
    ev_usd = p * safe_profit - (1.0 - p) * safe_spent
    ev_pct = (ev_usd / safe_spent) * 100.0
    return round(ev_usd, 2), round(ev_pct, 2)


def _is_event_already_settled_untradable(ev: Dict[str, Any], open_mkts: List[Dict[str, Any]]) -> bool:
    """
    Filter cepat di tahap Gamma: return True jika market cuaca ini sudah 100% tamat/terkunci
    (sudah ada bracket pemenang dengan YES >= $0.985 / $1 DAN tidak ada satu pun bracket lain
    yang bisa dibeli NO secara Taker <= $0.985 maupun Maker Sniper bervolume nyata).
    """
    if not open_mkts:
        return True
    ev_vol = float(ev.get("volume24hr") or ev.get("volume") or 0.0)
    has_locked_yes_winner = False
    other_no_buyable = False
    for m in open_mkts:
        ops = parse_json_list(m.get("outcomePrices"))
        yes_p = float(ops[0]) if len(ops) >= 1 else 0.0
        no_p = float(ops[1]) if len(ops) >= 2 else (1.0 - yes_p)
        yes_bid = float(m.get("bestBid") or 0.0)
        yes_ask = float(m.get("bestAsk") or 0.0)
        brk_vol = float(m.get("volume24hr") or m.get("volumeNum") or m.get("volume") or 0.0)

        is_winner_locked = (
            yes_bid >= 0.985
            or (yes_bid == 0.0 and yes_p >= 0.995 and (yes_ask == 0.0 or yes_ask >= 0.99))
        )
        if is_winner_locked:
            has_locked_yes_winner = True
            continue

        # Pada CLOB binary: NO best_ask = 1 - YES best_bid; NO best_bid = 1 - YES best_ask
        can_buy_no_taker = (yes_bid >= 0.015) or (yes_bid == 0.0 and 0.05 <= no_p <= 0.985)
        can_buy_no_sniper = (
            ev_vol >= 3000.0
            and brk_vol >= 300.0
            and (0.045 <= yes_ask <= 0.50)
        )
        if can_buy_no_taker or can_buy_no_sniper:
            other_no_buyable = True

    return has_locked_yes_winner and not other_no_buyable


def fetch_weather_events_24h(
    max_events: int = 0,
    keep_slugs: Optional[set] = None,
    stats_out: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    now = dt.datetime.now(dt.timezone.utc)
    keep_norm = {str(s).strip().lower() for s in (keep_slugs or ()) if str(s).strip()}
    raw_evs = []
    for off in range(0, 800, 100):
        ch = None
        for attempt in range(2):
            try:
                ch = http_json(f"{GAMMA_API}/events?active=true&closed=false&tag_slug=weather&limit=100&offset={off}", timeout=14)
                break
            except Exception as exc:
                if attempt == 0:
                    time.sleep(1.5)
                else:
                    print(f"[warn] Gagal tarik Gamma events offset={off}: {exc}", file=sys.stderr)
        if not isinstance(ch, list):
            break
        raw_evs.extend(ch)
        if len(ch) < 100:
            break

    filtered = []
    settled_skipped = 0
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
        ev_slug_l = str(e.get("slug") or "").strip().lower()
        ev_title_l = str(e.get("title") or "").strip().lower()
        is_kept_pos = (ev_slug_l in keep_norm) or (ev_title_l in keep_norm)
        if not is_kept_pos and _is_event_already_settled_untradable(e, open_mkts):
            settled_skipped += 1
            continue
        filtered.append({
            "event": e,
            "open_markets": open_mkts,
            "icao": icao,
            "target_date": target_date,
            "kind": kind,
            "unit": unit,
            "hrs_end": hrs_end,
            "volume_24h": float(e.get("volume24hr") or 0.0),
            "is_kept_position": is_kept_pos,
        })

    if isinstance(stats_out, dict):
        stats_out["settled_skipped_gamma"] = settled_skipped

    # Prioritaskan event yang segera cair (hari ini / <= 12 jam) dulu agar peluang lock-in 99% selalu di atas
    filtered.sort(key=lambda x: (0 if x["hrs_end"] <= 12.0 else 1, x["hrs_end"], -x["volume_24h"]))
    if max_events and max_events > 0:
        return filtered[:max_events]
    return filtered


_METEO_FALLBACK_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def fetch_metar_batch(icaos: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    unique = list(dict.fromkeys(icaos))
    by_icao: Dict[str, List[Dict[str, Any]]] = {}
    # AviationWeather mendukung banyak ICAO sekaligus dalam 1 panggilan!
    chunks = [unique[i : i + 12] for i in range(0, len(unique), 12)]
    for ch in chunks:
        ids_str = ",".join(ch)
        url = f"{METAR_API}?ids={ids_str}&format=json&hours=30"
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                obs_list = http_json(url, timeout=14)
                for ob in obs_list or []:
                    ic = ob.get("icaoId")
                    if ic:
                        by_icao.setdefault(ic, []).append(ob)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(1.0)
        if last_exc is not None:
            print(f"[warn] Gagal tarik METAR ({ids_str}): {last_exc}", file=sys.stderr)
    return by_icao


def fetch_open_meteo_batch(coords: Dict[str, Tuple[float, float]]) -> Dict[str, Dict[str, Any]]:
    """
    Ambil prakiraan multi-model ensemble (best_match + ECMWF IFS 0.25 + NOAA GFS)
    per jam (°C, awan, kecepatan & arah angin, kelembapan, tekanan udara MSL, peluang hujan)
    + jam sunset lokal untuk mendeteksi ketidakpastian atmosfer & front cuaca.
    Dilengkapi retry 2x + fallback cache 30 menit agar jumlah kota stabil (tidak anjlok saat rate-limit sesaat).
    """
    keys = list(coords.keys())
    out: Dict[str, Dict[str, Any]] = {}
    now_ts = time.time()
    # Bersihkan cache Open-Meteo basi (> 1 jam) agar RAM container 24/7 tetap konstan
    for ck in list(_METEO_FALLBACK_CACHE.keys()):
        if (now_ts - _METEO_FALLBACK_CACHE[ck][0]) > 3600.0:
            _METEO_FALLBACK_CACHE.pop(ck, None)
    for i in range(0, len(keys), 12):
        ch = keys[i : i + 12]
        lats = ",".join(f"{coords[k][0]:.4f}" for k in ch)
        lons = ",".join(f"{coords[k][1]:.4f}" for k in ch)
        url = (
            f"{OPEN_METEO_API}?latitude={lats}&longitude={lons}"
            f"&hourly=temperature_2m,cloud_cover,wind_speed_10m,wind_direction_10m,relative_humidity_2m,pressure_msl,precipitation_probability"
            f"&daily=sunset,temperature_2m_max,temperature_2m_min"
            f"&models=best_match,ecmwf_ifs025,gfs_seamless"
            f"&temperature_unit=celsius&forecast_days=3&past_days=1&timezone=auto"
        )
        ok_chunk = False
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                res = http_json(url, timeout=18)
                if isinstance(res, list):
                    for k, item in zip(ch, res):
                        out[k] = item
                        _METEO_FALLBACK_CACHE[k] = (now_ts, item)
                    ok_chunk = True
                    break
                elif isinstance(res, dict) and len(ch) == 1:
                    out[ch[0]] = res
                    _METEO_FALLBACK_CACHE[ch[0]] = (now_ts, res)
                    ok_chunk = True
                    break
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(1.5)
        if not ok_chunk:
            # Fallback ke cache Open-Meteo maks 30 menit agar batch kota tidak hilang mendadak
            recovered = 0
            for k in ch:
                cached = _METEO_FALLBACK_CACHE.get(k)
                if cached and (now_ts - cached[0]) <= 1800.0:
                    out[k] = cached[1]
                    recovered += 1
            print(f"[warn] Gagal batch Open-Meteo ensemble ({last_exc}); fallback cache={recovered}/{len(ch)}", file=sys.stderr)
    return out


def fetch_clob_books(token_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    unique = list(dict.fromkeys(token_ids))
    if not unique:
        return {}
    chunks = [unique[i : i + 30] for i in range(0, len(unique), 30)]
    out: Dict[str, Dict[str, Any]] = {}

    def _one(ch):
        for attempt in range(2):
            try:
                return http_json(f"{CLOB_API}/books", payload=[{"token_id": t} for t in ch], timeout=12)
            except Exception:
                if attempt == 0:
                    time.sleep(0.8)
        return []

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_one, c) for c in chunks]
        for f in as_completed(futs):
            try:
                for b in (f.result() or []):
                    if isinstance(b, dict) and b.get("asset_id"):
                        out[b["asset_id"]] = b
            except Exception:
                pass
    return out


def _wind_angle_diff(d1: float, d2: float) -> float:
    return abs(((d2 - d1 + 180.0) % 360.0) - 180.0)


def collect_weather_intelligence(
    max_events: int = 0,
    budget_usd: float = 100.0,
    risk_profile: str = "strict",
    keep_event_slugs: Optional[set] = None,
    max_position_pct: float = DEFAULT_MAX_POSITION_PCT,
) -> Dict[str, Any]:
    rp = get_risk_profile(risk_profile)
    rp_name = rp["name"]
    pos_cap_pct = clamp_max_position_pct(max_position_pct)
    now_utc = dt.datetime.now(dt.timezone.utc)
    t0 = time.time()
    fetch_stats: Dict[str, int] = {}
    items = fetch_weather_events_24h(max_events=max_events, keep_slugs=keep_event_slugs, stats_out=fetch_stats)
    settled_skipped_clob = 0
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
            cids = parse_json_list(m.get("positionIds") if (m.get("version") == "v2" and m.get("positionIds")) else m.get("clobTokenIds"))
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
        local_hour = round(local_now.hour + local_now.minute / 60.0, 2)

        # Hitung sisa jam hari target menurut waktu lokal stasiun
        target_end_local = dt.datetime.fromisoformat(f"{target_date}T23:59:59").replace(tzinfo=local_tz)
        hours_remaining = (target_end_local - local_now).total_seconds() / 3600.0
        if hours_remaining < -1.0 or hours_remaining > 30.0:
            continue

        # Parse METAR resmi yang jatuh tepat pada target_date lokal + cek T-group & umur METAR
        # WAJIB pakai waktu riil `rawOb` (`DDHHMMZ`), BUKAN `reportTime` API yang dibulatkan per jam (anti jebakan tengah malam!)
        day_temps: List[Tuple[str, float, str, bool]] = []
        recent_temps: List[Tuple[dt.datetime, float, bool, str]] = []
        for ob in obs_raw:
            raw_ob_txt = (ob.get("rawOb") or "").strip()
            ob_utc = parse_metar_obs_time_utc(raw_ob_txt, ob.get("reportTime"), ob.get("obsTime"))
            if ob_utc is None:
                continue
            temp_c, has_t = parse_metar_temp_c(raw_ob_txt, ob.get("temp"))
            if temp_c is None:
                continue
            temp_u = c_to_unit(temp_c, unit)
            ob_local = ob_utc.astimezone(local_tz)
            recent_temps.append((ob_local, temp_u, has_t, raw_ob_txt))
            if ob_local.strftime("%Y-%m-%d") == target_date:
                day_temps.append((ob_local.strftime("%H:%M"), temp_u, raw_ob_txt, has_t))

        recent_temps.sort(key=lambda z: z[0], reverse=True)
        latest_dt = recent_temps[0][0] if recent_temps else None
        latest_temp = recent_temps[0][1] if recent_temps else None
        latest_local_time = latest_dt.strftime("%H:%M") if latest_dt else None
        metar_age_min = round((local_now - latest_dt).total_seconds() / 60.0, 1) if latest_dt else None
        metar_stale = (metar_age_min is None or metar_age_min > 90.0)
        has_t_group_any = any(ht for _, _, _, ht in day_temps) if day_temps else (recent_temps[0][2] if recent_temps else False)
        metar_raw_last3 = [raw_s[:140] for _, _, _, raw_s in recent_temps[:3] if raw_s]

        # Tren suhu 3 jam terakhir BERBASIS TIMESTAMP RIIL (bukan indeks array tetap!)
        trend_3h = None
        if latest_dt is not None and len(recent_temps) >= 2:
            target_prev_dt = latest_dt - dt.timedelta(hours=3)
            best_prev = None
            best_diff_sec = 1e12
            for ob_t, ob_v, _, _ in recent_temps[1:]:
                elapsed_h = (latest_dt - ob_t).total_seconds() / 3600.0
                if 1.5 <= elapsed_h <= 4.5:
                    diff_s = abs((ob_t - target_prev_dt).total_seconds())
                    if diff_s < best_diff_sec:
                        best_diff_sec = diff_s
                        best_prev = ob_v
            if best_prev is not None:
                trend_3h = round(latest_temp - best_prev, 1)

        obs_max_item = max(day_temps, key=lambda z: z[1]) if day_temps else None
        obs_min_item = min(day_temps, key=lambda z: z[1]) if day_temps else None
        obs_max = obs_max_item[1] if obs_max_item else None
        obs_min = obs_min_item[1] if obs_min_item else None
        obs_max_has_t = obs_max_item[3] if obs_max_item else False
        obs_min_has_t = obs_min_item[3] if obs_min_item else False
        obs_max_rounded = polymarket_round_half_up(obs_max) if obs_max is not None else None
        obs_min_rounded = polymarket_round_half_up(obs_min) if obs_min is not None else None

        # Parse prakiraan multi-model Open-Meteo (best_match + ECMWF IFS 0.25 + NOAA GFS) + sunset & Veto telemetry
        hourly = meteo.get("hourly") or {}
        h_times = hourly.get("time") or []
        model_suffixes = ["best_match", "ecmwf_ifs025", "gfs_seamless"]
        temp_series_by_model: Dict[str, List[Any]] = {}
        for suf in model_suffixes:
            key = f"temperature_2m_{suf}"
            if key in hourly:
                temp_series_by_model[suf] = hourly.get(key) or []
        if not temp_series_by_model and "temperature_2m" in hourly:
            temp_series_by_model["best_match"] = hourly.get("temperature_2m") or []

        h_clouds = hourly.get("cloud_cover_best_match") or hourly.get("cloud_cover") or []
        h_winds = hourly.get("wind_speed_10m_best_match") or hourly.get("wind_speed_10m") or []
        h_wdirs = hourly.get("wind_direction_10m_best_match") or hourly.get("wind_direction_10m") or []
        h_hum = hourly.get("relative_humidity_2m_best_match") or hourly.get("relative_humidity_2m") or []
        h_pres = hourly.get("pressure_msl_best_match") or hourly.get("pressure_msl") or []
        h_prec = hourly.get("precipitation_probability_best_match") or hourly.get("precipitation_probability") or []

        daily = meteo.get("daily") or {}
        d_times = daily.get("time") or []
        d_sunsets = daily.get("sunset_best_match") or daily.get("sunset") or []
        sunset_local = None
        is_after_sunset = False
        hours_since_sunset = None
        for dt_s, ss in zip(d_times, d_sunsets):
            if dt_s == target_date and ss:
                sunset_local = ss[-5:]
                try:
                    ss_dt = dt.datetime.fromisoformat(ss).replace(tzinfo=local_tz)
                    hours_since_sunset = round((local_now - ss_dt).total_seconds() / 3600.0, 2)
                    is_after_sunset = (target_date == local_today_str and hours_since_sunset >= 0.5)
                except ValueError:
                    pass
                break

        rem_max_by_model: Dict[str, float] = {}
        rem_min_by_model: Dict[str, float] = {}
        full_max_by_model: Dict[str, float] = {}
        full_min_by_model: Dict[str, float] = {}
        peak_hr_by_model: Dict[str, float] = {}
        trough_hr_by_model: Dict[str, float] = {}
        cloud_now, wind_now, hum_now, wdir_now, pres_now = None, None, None, None, None
        rem_clouds: List[float] = []
        rem_wdirs: List[float] = []
        rem_press: List[float] = []
        rem_precs: List[float] = []

        for m_suf, series in temp_series_by_model.items():
            rem_vals: List[float] = []
            full_vals: List[float] = []
            full_hr_vals: List[Tuple[float, float]] = []
            for idx_h, (ts_str, tv) in enumerate(zip(h_times, series)):
                if tv is None or not ts_str.startswith(target_date):
                    continue
                val_u = c_to_unit(float(tv), unit)
                full_vals.append(val_u)
                try:
                    hr_dt = dt.datetime.fromisoformat(ts_str).replace(tzinfo=local_tz)
                    hr_f = round(hr_dt.hour + hr_dt.minute / 60.0, 2)
                    full_hr_vals.append((hr_f, val_u))
                    if hr_dt >= local_now - dt.timedelta(minutes=30):
                        rem_vals.append(val_u)
                        if m_suf == "best_match":
                            c_v = h_clouds[idx_h] if idx_h < len(h_clouds) else None
                            w_v = h_winds[idx_h] if idx_h < len(h_winds) else None
                            wd_v = h_wdirs[idx_h] if idx_h < len(h_wdirs) else None
                            hu_v = h_hum[idx_h] if idx_h < len(h_hum) else None
                            pr_v = h_pres[idx_h] if idx_h < len(h_pres) else None
                            pp_v = h_prec[idx_h] if idx_h < len(h_prec) else None
                            if cloud_now is None:
                                cloud_now, wind_now, hum_now, wdir_now, pres_now = c_v, w_v, hu_v, wd_v, pr_v
                            if c_v is not None:
                                rem_clouds.append(float(c_v))
                            if wd_v is not None:
                                rem_wdirs.append(float(wd_v))
                            if pr_v is not None:
                                rem_press.append(float(pr_v))
                            if pp_v is not None:
                                rem_precs.append(float(pp_v))
                except ValueError:
                    pass
            if rem_vals:
                rem_max_by_model[m_suf] = round(max(rem_vals), 1)
                rem_min_by_model[m_suf] = round(min(rem_vals), 1)
            if full_vals:
                f_max = max(full_vals)
                f_min = min(full_vals)
                full_max_by_model[m_suf] = round(f_max, 1)
                full_min_by_model[m_suf] = round(f_min, 1)
                # Jam puncak/lembah TERAKHIR dalam toleransi 0.15°C dari ekstrem (konservatif bila plateau 2-3 jam)
                tol_u = c_to_delta(0.15, unit)
                if full_hr_vals:
                    peak_hrs = [h for h, v in full_hr_vals if (f_max - v) <= tol_u]
                    trough_hrs = [h for h, v in full_hr_vals if (v - f_min) <= tol_u]
                    if peak_hrs:
                        peak_hr_by_model[m_suf] = max(peak_hrs)
                    if trough_hrs:
                        trough_hr_by_model[m_suf] = max(trough_hrs)

        # Jam puncak (Highest) atau lembah (Lowest) dinamis lintas musim & belahan bumi (konservatif: ambil paling lambat dari 3 model!)
        if kind == "highest":
            fc_peak_hour: Optional[float] = round(max(peak_hr_by_model.values()), 1) if peak_hr_by_model else None
        else:
            fc_peak_hour = round(max(trough_hr_by_model.values()), 1) if trough_hr_by_model else None
        fc_peak_local = (
            f"{int(round(fc_peak_hour * 60)) // 60:02d}:{int(round(fc_peak_hour * 60)) % 60:02d}"
            if fc_peak_hour is not None else None
        )
        hours_since_peak = round(local_hour - fc_peak_hour, 2) if (fc_peak_hour is not None and target_date == local_today_str) else None
        is_late_night_peak = bool(fc_peak_hour is not None and fc_peak_hour >= 19.0)
        fc_peak_warning = (
            ("WARM_FRONT_MALAM" if kind == "highest" else "COLD_FRONT_MALAM")
            if is_late_night_peak else None
        )

        # Jendela mulai dinamis berbasis fc_peak_hour (adaptif musim dingin/panas & Utara/Selatan):
        #   - Normal solar peak (11:00..18:30): Strict buka (peak - 0.5j), Agresif (peak - 1.5j)
        #   - Puncak dini hari (< 11:00, suhu turun sepanjang hari): boleh buka mulai 12:00 / 11:00
        #   - Warm front malam (>= 19:00): tunda jendela pra-puncak hingga mendekati jam puncak malam!
        if fc_peak_hour is not None:
            if 11.0 <= fc_peak_hour <= 18.5:
                dyn_high_start_hr = max(float(rp["peak_start_floor_h"]), fc_peak_hour + float(rp["peak_start_offset_h"]))
                dyn_yes_min_hr = max(11.5, fc_peak_hour + float(rp["peak_yes_offset_h"]))
            elif fc_peak_hour < 11.0:
                dyn_high_start_hr = float(rp["early_peak_start_h"])
                dyn_yes_min_hr = float(rp["early_peak_yes_h"])
            else:
                dyn_high_start_hr = min(20.0, fc_peak_hour - 1.0)
                dyn_yes_min_hr = min(22.0, fc_peak_hour + 0.5)
        else:
            dyn_high_start_hr = float(rp["no_peak_start_h"])
            dyn_yes_min_hr = float(rp["yes_late_aft_hour"])

        cloud_rem_min = int(round(min(rem_clouds))) if rem_clouds else None
        cloud_rem_max = int(round(max(rem_clouds))) if rem_clouds else None
        precip_prob_rem_max = int(round(max(rem_precs))) if rem_precs else None
        wind_dir_rem_shift = (
            round(max(_wind_angle_diff(rem_wdirs[0], wd) for wd in rem_wdirs[1:]), 0)
            if len(rem_wdirs) >= 2 else 0.0
        )
        pressure_change_rem = (
            round(rem_press[-1] - rem_press[0], 1) if len(rem_press) >= 2 else 0.0
        )

        fc_rem_max = rem_max_by_model.get("best_match") if "best_match" in rem_max_by_model else (
            max(rem_max_by_model.values()) if rem_max_by_model else None
        )
        fc_rem_min = rem_min_by_model.get("best_match") if "best_match" in rem_min_by_model else (
            min(rem_min_by_model.values()) if rem_min_by_model else None
        )
        fc_full_max = full_max_by_model.get("best_match") if "best_match" in full_max_by_model else (
            max(full_max_by_model.values()) if full_max_by_model else None
        )
        fc_full_min = full_min_by_model.get("best_match") if "best_match" in full_min_by_model else (
            min(full_min_by_model.values()) if full_min_by_model else None
        )

        # Worst-case ensemble bounds lintas ECMWF + GFS + best_match
        fc_rem_max_worst = max(rem_max_by_model.values()) if rem_max_by_model else fc_rem_max
        fc_rem_min_worst = min(rem_min_by_model.values()) if rem_min_by_model else fc_rem_min
        # Fallback 23:00–23:59 lokal: Open-Meteo hanya sampai 23:00, pakai suhu METAR aktual agar 59 menit terakhir tidak terlewat!
        if target_date == local_today_str and local_hour >= 23.0 and latest_temp is not None:
            if fc_rem_max is None:
                fc_rem_max = round(latest_temp, 1)
            if fc_rem_min is None:
                fc_rem_min = round(latest_temp, 1)
            if fc_rem_max_worst is None:
                fc_rem_max_worst = round(latest_temp, 1)
            if fc_rem_min_worst is None:
                fc_rem_min_worst = round(latest_temp, 1)
        if kind == "highest" and len(rem_max_by_model) >= 2:
            model_spread_c = round(delta_to_c(max(rem_max_by_model.values()) - min(rem_max_by_model.values()), unit), 2)
        elif kind == "lowest" and len(rem_min_by_model) >= 2:
            model_spread_c = round(delta_to_c(max(rem_min_by_model.values()) - min(rem_min_by_model.values()), unit), 2)
        else:
            model_spread_c = 0.0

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
            cids = parse_json_list(m.get("positionIds") if (m.get("version") == "v2" and m.get("positionIds")) else m.get("clobTokenIds"))
            if len(cids) != 2:
                continue
            by = books.get(str(cids[0]))
            bn = books.get(str(cids[1]))
            if not by or not bn:
                continue

            sim_yes = simulate_buy_100(by.get("asks") or [], m, budget=budget_usd, bids_raw=by.get("bids") or [])
            sim_no = simulate_buy_100(bn.get("asks") or [], m, budget=budget_usd, bids_raw=bn.get("bids") or [])

            yes_tid = str(cids[0])
            no_tid = str(cids[1])
            is_neg_risk = bool(m.get("negRisk") or ev.get("negRisk"))
            tick_sz = float(m.get("orderPriceMinTickSize") or 0.01)
            min_ord_sz = float(m.get("orderMinSize") or 5.0)
            brk_vol_24h = float(m.get("volume24hr") or m.get("volumeNum") or m.get("volume") or 0.0)
            ev_vol_24h = float(x.get("volume_24h") or ev.get("volume24hr") or ev.get("volume") or 0.0)

            brackets_summary.append({
                "label": label,
                "lo": lo,
                "hi": hi,
                "volume_24h": round(brk_vol_24h, 1),
                "yes_token_id": yes_tid,
                "no_token_id": no_tid,
                "neg_risk": is_neg_risk,
                "tick_size": tick_sz,
                "min_order_size": min_ord_sz,
                "yes_ask": sim_yes["best_ask"],
                "yes_best_bid": sim_yes["best_bid"],
                "yes_spread": sim_yes["bid_ask_spread"],
                "yes_bid_depth_5c_usd": sim_yes["bid_depth_5c_usd"],
                "yes_safe_limit": sim_yes["safe_limit_price"],
                "yes_safe_buy_usd": sim_yes["safe_buy_usd"],
                "yes_safe_liq_usd": sim_yes["safe_total_liquidity_usd"],
                "yes_safe_vwap": sim_yes["safe_vwap"],
                "yes_safe_shares": sim_yes["safe_shares"],
                "yes_safe_profit": sim_yes["safe_net_profit_usd"],
                "yes_safe_breakeven_pct": sim_yes["safe_breakeven_prob_pct"],
                "yes_full_safe": sim_yes["full_budget_safe"],
                "yes_top3": sim_yes["top3_levels"],
                "_yes_safe_levels": sim_yes["safe_levels"],
                "no_ask": sim_no["best_ask"],
                "no_best_bid": sim_no["best_bid"],
                "no_spread": sim_no["bid_ask_spread"],
                "no_bid_depth_5c_usd": sim_no["bid_depth_5c_usd"],
                "no_safe_limit": sim_no["safe_limit_price"],
                "no_safe_buy_usd": sim_no["safe_buy_usd"],
                "no_safe_liq_usd": sim_no["safe_total_liquidity_usd"],
                "no_safe_vwap": sim_no["safe_vwap"],
                "no_safe_shares": sim_no["safe_shares"],
                "no_safe_profit": sim_no["safe_net_profit_usd"],
                "no_safe_breakeven_pct": sim_no["safe_breakeven_prob_pct"],
                "no_full_safe": sim_no["full_budget_safe"],
                "no_top3": sim_no["top3_levels"],
                "_no_safe_levels": sim_no["safe_levels"],
                "_fee_meta": {
                    "feesEnabled": bool(m.get("feesEnabled")),
                    "feeSchedule": m.get("feeSchedule") or {},
                },
            })

            def _maybe_append_bet(
                side: str,
                lock_type: str,
                prob: float,
                sim: Dict[str, Any],
                reason_txt: str,
                obs_ref: Optional[float],
                obs_ref_rounded: Optional[int],
                fc_ref: Optional[float],
            ) -> None:
                is_math = lock_type in ("MATHEMATICAL_LOCK", "MATHEMATICAL_LOCK_NO")
                # Layer 3a: Kesehatan sisi jual (Bid) wajib untuk non-Math Lock baik Taker maupun Maker Sniper
                if not is_math:
                    if sim["best_bid"] < rp["min_best_bid"] or sim["bid_depth_5c_usd"] < rp["min_bid_depth_5c"]:
                        return

                # Layer 1 & 2: Alokasi % Total Modal
                alloc_pct = get_alloc_pct(lock_type, risk_profile=rp_name)
                alloc_cap_usd = round(budget_usd * alloc_pct, 2)
                raw_book_side = by if side == "BUY YES" else bn
                sim_alloc = simulate_buy_100(
                    raw_book_side.get("asks") or [],
                    m,
                    budget=alloc_cap_usd,
                    bids_raw=raw_book_side.get("bids") or [],
                )
                min_buy = 5.0 if budget_usd >= 40.0 else 2.0
                min_prof = 0.20 if budget_usd >= 40.0 else 0.08

                # Jalur 1: Taker / Limit Instant normal di Best Ask
                taker_spread_ok = is_math or (sim["bid_ask_spread"] <= rp["max_bid_ask_spread"])
                taker_ev_usd, taker_ev_pct = calc_expected_value(
                    prob, sim_alloc["safe_buy_usd"], sim_alloc["safe_net_profit_usd"]
                )
                taker_edge = round(prob - sim_alloc["safe_breakeven_prob_pct"], 2)
                taker_ok = (
                    taker_spread_ok
                    and sim_alloc["safe_buy_usd"] >= min_buy
                    and sim_alloc["safe_net_profit_usd"] >= min_prof
                    and (0.05 <= sim_alloc["best_ask"] <= 0.985)
                    and taker_ev_usd > 0.0
                    and taker_edge >= rp["min_ev_edge_pct"]
                )

                exec_mode = "taker_or_config"
                post_only_forced = False
                final_sim = sim_alloc
                ev_usd, ev_pct, edge_vs_be = taker_ev_usd, taker_ev_pct, taker_edge
                extra_reason = ""

                # Jalur 2 (Upgrade #1): MAKER SNIPER 0% FEE — jika Ask kemahalan / spread lebar, antre pasif di Bid+1 tick!
                # Filter Volume Nyata: wajib event >= $3.000 & bracket >= $300 agar tidak parkir di pasar mati ($0-$90/hari)!
                if not taker_ok:
                    if ev_vol_24h < 3000.0 or brk_vol_24h < 300.0:
                        return
                    b_bid = float(sim["best_bid"] or 0.0)
                    b_ask = float(sim["best_ask"] or 0.0)
                    min_maker_bid = 0.50 if is_math else float(rp["min_best_bid"])
                    max_maker_ev_px = (prob - 1.5) / 100.0
                    if b_bid >= min_maker_bid and b_ask > (b_bid + tick_sz):
                        raw_mpx = min(b_bid + tick_sz, b_ask - tick_sz, max_maker_ev_px, 0.965)
                        maker_px = round_price_to_tick(raw_mpx, tick_sz)
                        maker_edge = round(prob - (maker_px * 100.0), 2)
                        if (
                            0.50 <= maker_px <= 0.965
                            and maker_px >= b_bid
                            and maker_px < b_ask
                            and maker_edge >= 1.5
                        ):
                            m_shares = math.floor((alloc_cap_usd / maker_px) * 100.0) / 100.0
                            m_cost = round(m_shares * maker_px, 2)
                            m_prof = round(m_shares * (1.0 - maker_px), 2)
                            m_ev_usd, m_ev_pct = calc_expected_value(prob, m_cost, m_prof)
                            if m_cost >= min_buy and m_prof >= min_prof and m_ev_usd > 0.0:
                                exec_mode = "maker_sniper"
                                post_only_forced = True
                                ev_usd, ev_pct, edge_vs_be = m_ev_usd, m_ev_pct, maker_edge
                                final_sim = {
                                    **sim_alloc,
                                    "safe_buy_usd": m_cost,
                                    "safe_vwap": maker_px,
                                    "safe_limit_price": maker_px,
                                    "safe_shares": m_shares,
                                    "safe_net_profit_usd": m_prof,
                                    "safe_breakeven_prob_pct": round(maker_px * 100.0, 2),
                                    "safe_total_liquidity_usd": m_cost,
                                    "full_budget_safe": True,
                                }
                                extra_reason = f" [MAKER SNIPER 0% FEE: antre pasif @ ${maker_px:.3f} vs Ask ${b_ask:.3f}]"
                            else:
                                return
                        else:
                            return
                    else:
                        return

                actual_alloc_pct = round((final_sim["safe_buy_usd"] / budget_usd) * 100.0, 1) if budget_usd > 0 else 0.0
                exec_tid = yes_tid if side == "BUY YES" else no_tid
                high_prob_bets.append({
                    "event_title": ev.get("title"),
                    "slug": ev.get("slug"),
                    "url": f"https://polymarket.com/event/{ev.get('slug')}",
                    "icao": icao,
                    "station_tz": meteo.get("timezone"),
                    "target_date": target_date,
                    "local_now": local_now.strftime("%Y-%m-%d %H:%M"),
                    "sunset_local": sunset_local,
                    "is_after_sunset": is_after_sunset,
                    "hours_remaining": round(hours_remaining, 1),
                    "kind": kind,
                    "unit": unit,
                    "bracket": label,
                    "side": side,
                    "token_id": exec_tid,
                    "neg_risk": is_neg_risk,
                    "tick_size": tick_sz,
                    "min_order_size": min_ord_sz,
                    "order_key": f"{ev.get('slug')}|{target_date}|{label}|{side}",
                    "lock_type": lock_type,
                    "execution_mode": exec_mode,
                    "post_only_forced": post_only_forced,
                    "est_win_prob_pct": prob,
                    "market_price": final_sim["safe_vwap"] if post_only_forced else final_sim["best_ask"],
                    "best_ask": final_sim["best_ask"],
                    "best_bid": final_sim["best_bid"],
                    "bid_ask_spread": final_sim["bid_ask_spread"],
                    "bid_depth_5c_usd": final_sim["bid_depth_5c_usd"],
                    "alloc_pct_cap": round(alloc_pct * 100.0, 0),
                    "alloc_cap_usd": alloc_cap_usd,
                    "alloc_pct_actual": actual_alloc_pct,
                    "breakeven_prob_pct": final_sim["safe_breakeven_prob_pct"],
                    "edge_pct": edge_vs_be,
                    "ev_usd": ev_usd,
                    "ev_pct": ev_pct,
                    "sim_100": {k: v for k, v in final_sim.items() if k != "safe_levels"},
                    "metar_obs_max": round(obs_ref, 1) if obs_ref is not None else None,
                    "metar_obs_max_rounded": obs_ref_rounded,
                    "latest_temp": round(latest_temp, 1) if latest_temp is not None else None,
                    "fc_rem_max": round(fc_ref, 1) if fc_ref is not None else None,
                    "model_spread_c": model_spread_c,
                    "trend_3h": trend_3h,
                    "reason": reason_txt + extra_reason,
                })

            # --- DETERMINISTIC METEOROLOGICAL LOCK-IN DETECTOR (STRICT / AGGRESSIVE) ---
            # Kasus A: MATHEMATICAL LOCK NO (HIGHEST) — obs_max_rounded sudah melampaui hi dengan guard pembulatan
            if kind == "highest" and obs_max_rounded is not None and obs_max_rounded > hi:
                # Guard presisi: jika Fahrenheit dari integer °C tanpa T-group, butuh buffer >= 2°F agar tidak kena error ±0.9°F
                count_above = sum(1 for _, tv, _, _ in day_temps if polymarket_round_half_up(tv) > hi)
                safe_round_margin = True
                if unit == "F" and not obs_max_has_t:
                    safe_round_margin = (obs_max_rounded >= hi + 2)
                elif obs_max_has_t:
                    # Jarak dari ambang half-up (hi + 0.5) minimal 0.15°C atau tercatat >= 2 kali
                    safe_round_margin = (delta_to_c(obs_max - (hi + 0.5), unit) >= 0.15 or count_above >= 2)
                if safe_round_margin:
                    prob_a = 99.6 if (count_above >= 2 or obs_max_rounded >= hi + 2) else 99.2
                    _maybe_append_bet(
                        side="BUY NO",
                        lock_type="MATHEMATICAL_LOCK_NO",
                        prob=prob_a,
                        sim=sim_no,
                        reason_txt=(
                            f"LOCK MATEMATIS: METAR resmi {icao} hari ini SUDAH mencatat maks {obs_max:.1f}°{unit} "
                            f"(bulat {obs_max_rounded}°{unit}, {count_above}× obs > {hi:g}°{unit}) melampaui batas atas '{label}'. "
                            f"Bracket mustahil menang secara fisika → BUY NO."
                        ),
                        obs_ref=obs_max,
                        obs_ref_rounded=obs_max_rounded,
                        fc_ref=fc_rem_max_worst,
                    )

            # Kasus B: LATE-DAY LOCK YES (HIGHEST) — adaptif terhadap fc_peak_hour lintas musim + blokir jika ada WARM_FRONT_MALAM!
            in_highest_post_sunset = (
                (is_after_sunset or hours_remaining <= 3.0)
                and (not is_late_night_peak or (fc_peak_hour is not None and local_hour >= fc_peak_hour))
            )
            in_highest_late_afternoon = (
                not in_highest_post_sunset
                and not is_late_night_peak
                and local_hour >= dyn_yes_min_hr
                and (hours_since_sunset is not None and hours_since_sunset >= -rp["yes_late_aft_before_ss_h"])
            )
            if (
                kind == "highest"
                and target_date == local_today_str
                and not metar_stale
                and len(day_temps) >= 6
                and obs_max_rounded is not None
                and lo <= obs_max_rounded <= hi
                and (in_highest_post_sunset or in_highest_late_afternoon)
                and latest_temp is not None
                and fc_rem_max_worst is not None
                and pressure_change_rem >= -4.0
            ):
                margin_below_peak_c = delta_to_c(obs_max - max(latest_temp, fc_rem_max_worst), unit)
                near_upper_flip = (hi < 999 and obs_max_has_t and delta_to_c((hi + 0.5) - obs_max, unit) < 0.15)
                ok_post = (
                    in_highest_post_sunset
                    and margin_below_peak_c >= rp["yes_post_ss_detect_c"]
                    and model_spread_c <= rp["detect_model_spread_c"]
                    and (trend_3h is None or trend_3h <= 0.0)
                    and sim_yes["best_ask"] >= rp["highest_min_ask"]
                )
                ok_late_aft = (
                    in_highest_late_afternoon
                    and margin_below_peak_c >= rp["yes_late_aft_drop_c"]
                    and model_spread_c <= rp["yes_late_aft_spread_c"]
                    and (trend_3h is not None and delta_to_c(trend_3h, unit) <= rp["yes_late_aft_trend_c"])
                    and sim_yes["best_ask"] >= rp["yes_late_aft_min_ask"]
                )
                if (ok_post or ok_late_aft) and not near_upper_flip:
                    prob_b = 99.1 if (ok_post and margin_below_peak_c >= 3.0 and hours_remaining <= 3.5) else (
                        98.8 if (ok_post and margin_below_peak_c >= 2.0) else (98.6 if margin_below_peak_c >= 2.5 else 97.2)
                    )
                    tag_b = "LOCK PASCA-SUNSET" if ok_post else "LOCK SORE MENDINGIN"
                    lock_b = "POST_SUNSET_LOCK" if ok_post else "LATE_AFTERNOON_COOLING_LOCK"
                    trend_txt = f"{trend_3h:+.1f}°{unit}" if trend_3h is not None else "-"
                    _maybe_append_bet(
                        side="BUY YES",
                        lock_type=lock_b,
                        prob=prob_b,
                        sim=sim_yes,
                        reason_txt=(
                            f"{tag_b}: Jam {local_now.strftime('%H:%M')} lokal (puncak fc {fc_peak_local or '-'}, sunset {sunset_local or '-'}, sisa {hours_remaining:.1f}j). "
                            f"Puncak METAR {obs_max:.1f}°{unit} (bulat {obs_max_rounded}°{unit}), suhu terbaru turun ke {latest_temp:.1f}°{unit} "
                            f"(tren 3j {trend_txt}), worst-case 3 model ECMWF/GFS {fc_rem_max_worst:.1f}°{unit} "
                            f"(margin {margin_below_peak_c:.1f}°C di bawah puncak, spread {model_spread_c:.1f}°C)."
                        ),
                        obs_ref=obs_max,
                        obs_ref_rounded=obs_max_rounded,
                        fc_ref=fc_rem_max_worst,
                    )

            # Kasus C: OUT-OF-RANGE NO (HIGHEST) — selaras 1:1 dengan 8-Gate + adaptif musim via dyn_high_start_hr (`fc_peak_hour`)
            already_math_no_hi = (obs_max_rounded is not None and obs_max_rounded > hi)
            if (
                kind == "highest"
                and not already_math_no_hi
                and target_date == local_today_str
                and not metar_stale
                and obs_max is not None
                and fc_rem_max_worst is not None
                and -0.5 <= hours_remaining <= 12.5
                and (local_hour >= dyn_high_start_hr or (is_after_sunset and not is_late_night_peak))
                and model_spread_c <= rp["detect_oor_spread_c"]
                and sim_no["best_ask"] >= rp["highest_min_ask"]
            ):
                worst_ceiling = max(float(obs_max), float(fc_rem_max_worst))
                gap_above_c = delta_to_c(lo - worst_ceiling, unit) if lo > -999 else -999.0
                fc_rem_min_of_max = min(rem_max_by_model.values()) if rem_max_by_model else float(fc_rem_max_worst)
                gap_below_c = delta_to_c(float(fc_rem_min_of_max) - hi, unit) if hi < 999 else -999.0
                best_gap_c = max(gap_above_c, gap_below_c)
                req_gap_c = rp["out_of_range_after_ss_c"] if is_after_sunset else rp["out_of_range_before_ss_c"]
                if best_gap_c >= req_gap_c:
                    prob_c = 99.3 if (is_after_sunset and best_gap_c >= 4.0) else (98.8 if best_gap_c >= 2.5 else 97.4)
                    dir_txt = (
                        f"{gap_above_c:.1f}°C di atas puncak METAR ({obs_max:.1f}°{unit}) & worst-case 3 model ({fc_rem_max_worst:.1f}°{unit})"
                        if gap_above_c >= gap_below_c
                        else f"{gap_below_c:.1f}°C di bawah proyeksi minimum 3 model ({fc_rem_min_of_max:.1f}°{unit})"
                    )
                    _maybe_append_bet(
                        side="BUY NO",
                        lock_type="OUT_OF_RANGE_NO",
                        prob=prob_c,
                        sim=sim_no,
                        reason_txt=(
                            f"OUT-OF-RANGE NO: Bracket '{label}' berada {dir_txt} "
                            f"(spread {model_spread_c:.1f}°C), sisa {hours_remaining:.1f} jam."
                        ),
                        obs_ref=obs_max,
                        obs_ref_rounded=obs_max_rounded,
                        fc_ref=fc_rem_max_worst,
                    )

            # Kasus D: MATHEMATICAL LOCK NO (LOWEST) — obs_min_rounded sudah < lo dengan guard pembulatan
            if kind == "lowest" and obs_min_rounded is not None and obs_min_rounded < lo:
                count_below = sum(1 for _, tv, _, _ in day_temps if polymarket_round_half_up(tv) < lo)
                safe_round_margin = True
                if unit == "F" and not obs_min_has_t:
                    safe_round_margin = (obs_min_rounded <= lo - 2)
                elif obs_min_has_t:
                    safe_round_margin = (delta_to_c((lo - 0.5) - obs_min, unit) >= 0.15 or count_below >= 2)
                if safe_round_margin:
                    prob_d = 99.6 if (count_below >= 2 or obs_min_rounded <= lo - 2) else 99.2
                    _maybe_append_bet(
                        side="BUY NO",
                        lock_type="MATHEMATICAL_LOCK_NO",
                        prob=prob_d,
                        sim=sim_no,
                        reason_txt=(
                            f"LOCK MATEMATIS LOWEST: METAR resmi {icao} hari ini SUDAH menyentuh minimum {obs_min:.1f}°{unit} "
                            f"(bulat {obs_min_rounded}°{unit}, {count_below}× obs < {lo:g}°{unit}) di bawah '{label}' → BUY NO."
                        ),
                        obs_ref=obs_min,
                        obs_ref_rounded=obs_min_rounded,
                        fc_ref=fc_rem_min_worst,
                    )

            # Kasus E: OUT-OF-RANGE NO (LOWEST) — selaras 1:1 dengan 8-Gate (sisi bawah `gap_below_c` MAUPUN sisi atas `gap_above_c`)
            already_math_no_lo = (obs_min_rounded is not None and obs_min_rounded < lo)
            if (
                kind == "lowest"
                and not already_math_no_lo
                and target_date == local_today_str
                and not metar_stale
                and obs_min is not None
                and fc_rem_min_worst is not None
                and -0.5 <= hours_remaining <= (rp["lowest_max_hrs_rem"] + 0.5)
                and local_hour >= (rp["lowest_min_hour"] - 0.5)
                and model_spread_c <= rp["detect_oor_spread_c"]
                and sim_no["best_ask"] >= rp["lowest_min_ask"]
            ):
                worst_floor = min(float(obs_min), float(fc_rem_min_worst))
                gap_below_c = delta_to_c(worst_floor - hi, unit) if hi < 999 else -999.0
                fc_rem_max_of_min = max(rem_min_by_model.values()) if rem_min_by_model else float(fc_rem_min_worst)
                gap_above_c = delta_to_c(lo - float(fc_rem_max_of_min), unit) if lo > -999 else -999.0
                best_gap_c = max(gap_below_c, gap_above_c)
                if best_gap_c >= rp["out_of_range_lowest_c"]:
                    prob_e = 99.2 if best_gap_c >= 4.0 else (98.7 if best_gap_c >= 2.5 else 97.2)
                    dir_txt = (
                        f"{gap_below_c:.1f}°C di bawah min METAR ({obs_min:.1f}°{unit}) & worst-case 3 model ({fc_rem_min_worst:.1f}°{unit})"
                        if gap_below_c >= gap_above_c
                        else f"{gap_above_c:.1f}°C di atas proyeksi terhangat 3 model ({fc_rem_max_of_min:.1f}°{unit})"
                    )
                    _maybe_append_bet(
                        side="BUY NO",
                        lock_type="OUT_OF_RANGE_NO",
                        prob=prob_e,
                        sim=sim_no,
                        reason_txt=(
                            f"OUT-OF-RANGE LOWEST NO: Bracket '{label}' berada {dir_txt} "
                            f"(spread {model_spread_c:.1f}°C), sisa {hours_remaining:.1f} jam."
                        ),
                        obs_ref=obs_min,
                        obs_ref_rounded=obs_min_rounded,
                        fc_ref=fc_rem_min_worst,
                    )

            # Kasus F: LATE-DAY LOCK YES (LOWEST)
            if (
                kind == "lowest"
                and target_date == local_today_str
                and not metar_stale
                and len(day_temps) >= 6
                and obs_min_rounded is not None
                and lo <= obs_min_rounded <= hi
                and -0.5 <= hours_remaining <= rp["lowest_max_hrs_rem"]
                and local_hour >= rp["lowest_min_hour"]
                and (not is_late_night_peak or (fc_peak_hour is not None and local_hour >= fc_peak_hour))
                and latest_temp is not None
                and fc_rem_min_worst is not None
                and model_spread_c <= rp["detect_model_spread_c"]
                and pressure_change_rem >= -4.0
                and sim_yes["best_ask"] >= rp["lowest_min_ask"]
            ):
                margin_above_trough_c = delta_to_c(min(latest_temp, fc_rem_min_worst) - obs_min, unit)
                near_lower_flip = (lo > -999 and obs_min_has_t and delta_to_c(obs_min - (lo - 0.5), unit) < 0.15)
                if margin_above_trough_c >= rp["lowest_detect_above_c"] and not near_lower_flip:
                    prob_f = 99.2 if (margin_above_trough_c >= 3.0 and hours_remaining <= 3.5) else (
                        98.7 if margin_above_trough_c >= 2.0 else 97.2
                    )
                    _maybe_append_bet(
                        side="BUY YES",
                        lock_type="LATE_DAY_LOCK_YES_LOWEST",
                        prob=prob_f,
                        sim=sim_yes,
                        reason_txt=(
                            f"LOCK MALAM LOWEST: Jam {local_now.strftime('%H:%M')} lokal (sisa {hours_remaining:.1f}j menuju 23:59). "
                            f"Minimum METAR hari ini {obs_min:.1f}°{unit} (bulat {obs_min_rounded}°{unit}), suhu malam masih {latest_temp:.1f}°{unit} "
                            f"& worst-case terdingin 3 model ECMWF/GFS sisa malam {fc_rem_min_worst:.1f}°{unit} "
                            f"(margin {margin_above_trough_c:.1f}°C di atas minimum, spread {model_spread_c:.1f}°C, ΔP {pressure_change_rem:+.1f} hPa)."
                        ),
                        obs_ref=obs_min,
                        obs_ref_rounded=obs_min_rounded,
                        fc_ref=fc_rem_min_worst,
                    )

        # Klasifikasi Jendela Matang berbasis profil risiko aktif + jam puncak dinamis lintas musim (`fc_peak_hour`)
        has_math_lock_ev = any(
            b["slug"] == ev.get("slug") and b["lock_type"] == "MATHEMATICAL_LOCK_NO"
            for b in high_prob_bets
        )
        if kind == "highest":
            is_time_mature = (
                target_date == local_today_str
                and (
                    local_hour >= dyn_high_start_hr
                    or (
                        not is_late_night_peak
                        and (
                            is_after_sunset
                            or (hours_since_sunset is not None and hours_since_sunset >= float(rp["mature_before_ss_h"]))
                        )
                    )
                )
            )
            win_lbl = "LOCK_MATEMATIS" if has_math_lock_ev else (
                "WARM_FRONT_MALAM" if (is_late_night_peak and is_time_mature) else (
                    "PASCA_SUNSET" if (is_after_sunset and not is_late_night_peak) else (
                        "JENDELA_HIGHEST_SORE" if is_time_mature else "BELUM_MATANG"
                    )
                )
            )
        else:
            is_time_mature = (
                target_date == local_today_str
                and (local_hour >= rp["lowest_min_hour"] or hours_remaining <= rp["lowest_max_hrs_rem"])
            )
            win_lbl = "LOCK_MATEMATIS" if has_math_lock_ev else (
                "COLD_FRONT_MALAM" if (is_late_night_peak and is_time_mature) else (
                    "JENDELA_LOWEST_MALAM" if is_time_mature else "BELUM_MATANG"
                )
            )
        is_mature_window = bool(has_math_lock_ev or is_time_mature)

        # Double-check tahap CLOB live: jika sudah ada pemenang YES >= $0.985 dan tidak ada bracket lain yang bisa dibeli NO, lewati!
        if not x.get("is_kept_position") and brackets_summary:
            ev_v_live = float(x.get("volume_24h") or 0.0)
            has_clob_yes_lock = any(
                float(b.get("yes_best_bid") or 0.0) >= 0.985
                or (float(b.get("yes_ask") or 0.0) >= 0.995 and float(b.get("yes_best_bid") or 0.0) >= 0.98)
                for b in brackets_summary
            )
            if has_clob_yes_lock:
                has_other_no = False
                for b in brackets_summary:
                    if float(b.get("yes_best_bid") or 0.0) >= 0.985:
                        continue
                    no_taker_ok = (0.05 <= float(b.get("no_ask") or 0.0) <= 0.985 and float(b.get("no_safe_buy_usd") or 0.0) >= 5.0)
                    no_sniper_ok = (
                        ev_v_live >= 3000.0
                        and float(b.get("volume_24h") or 0.0) >= 300.0
                        and 0.50 <= float(b.get("no_best_bid") or 0.0) <= 0.955
                        and float(b.get("no_ask") or 0.0) > float(b.get("no_best_bid") or 0.0) + 0.015
                        and float(b.get("no_bid_depth_5c_usd") or 0.0) >= 8.0
                    )
                    if no_taker_ok or no_sniper_ok:
                        has_other_no = True
                        break
                if not has_other_no:
                    settled_skipped_clob += 1
                    continue

        enriched_events.append({
            "event_title": ev.get("title"),
            "slug": ev.get("slug"),
            "url": f"https://polymarket.com/event/{ev.get('slug')}",
            "icao": icao,
            "timezone": meteo.get("timezone"),
            "utc_offset_seconds": utc_offset_sec,
            "target_date": target_date,
            "local_today": local_today_str,
            "local_now": local_now.strftime("%Y-%m-%d %H:%M"),
            "local_hour": local_hour,
            "sunset_local": sunset_local,
            "is_after_sunset": is_after_sunset,
            "hours_since_sunset": hours_since_sunset,
            "fc_peak_hour": fc_peak_hour,
            "fc_peak_local": fc_peak_local,
            "hours_since_peak": hours_since_peak,
            "fc_peak_warning": fc_peak_warning,
            "hours_remaining": round(hours_remaining, 1),
            "is_mature_window": is_mature_window,
            "window_label": win_lbl,
            "kind": kind,
            "unit": unit,
            "volume_24h": round(x["volume_24h"], 0),
            "metar_count_today": len(day_temps),
            "metar_age_min": metar_age_min,
            "metar_stale": metar_stale,
            "has_t_group": has_t_group_any,
            "metar_last5": [f"{tm}={val:.1f}" for tm, val, _, _ in sorted(day_temps, reverse=True)[:5]],
            "metar_raw_last3": metar_raw_last3,
            "metar_obs_max": round(obs_max, 1) if obs_max is not None else None,
            "metar_obs_min": round(obs_min, 1) if obs_min is not None else None,
            "metar_obs_max_rounded": obs_max_rounded,
            "metar_obs_min_rounded": obs_min_rounded,
            "latest_temp": round(latest_temp, 1) if latest_temp is not None else None,
            "latest_local_time": latest_local_time,
            "trend_3h": trend_3h,
            "cloud_cover_pct": cloud_now,
            "cloud_rem_min_pct": cloud_rem_min,
            "cloud_rem_max_pct": cloud_rem_max,
            "precip_prob_rem_max_pct": precip_prob_rem_max,
            "wind_kmh": wind_now,
            "wind_dir_now_deg": wdir_now,
            "wind_dir_rem_shift_deg": wind_dir_rem_shift,
            "pressure_now_hpa": pres_now,
            "pressure_change_rem_hpa": pressure_change_rem,
            "humidity_pct": hum_now,
            "fc_rem_max": round(fc_rem_max, 1) if fc_rem_max is not None else None,
            "fc_rem_min": round(fc_rem_min, 1) if fc_rem_min is not None else None,
            "fc_rem_max_worst": round(fc_rem_max_worst, 1) if fc_rem_max_worst is not None else None,
            "fc_rem_min_worst": round(fc_rem_min_worst, 1) if fc_rem_min_worst is not None else None,
            "fc_rem_models": rem_max_by_model if kind == "highest" else rem_min_by_model,
            "model_spread_c": model_spread_c,
            "fc_full_max": round(fc_full_max, 1) if fc_full_max is not None else None,
            "fc_full_min": round(fc_full_min, 1) if fc_full_min is not None else None,
            "projected_rounded": projected_rounded,
            "brackets": [b for b in brackets_summary if b["yes_ask"] > 0.01 or b["no_ask"] < 0.99],
        })

    # Urutkan kandidat terbaik berdasarkan EV positif, probabilitas tertinggi, dan profit aman
    high_prob_bets.sort(
        key=lambda b: (b["ev_usd"] > 0, b["est_win_prob_pct"], b["ev_usd"], b["sim_100"]["safe_net_profit_usd"]),
        reverse=True,
    )

    mature_count = sum(1 for e in enriched_events if e.get("is_mature_window"))
    total_settled_skipped = int(fetch_stats.get("settled_skipped_gamma") or 0) + settled_skipped_clob
    return {
        "scanned_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scan_seconds": round(time.time() - t0, 2),
        "budget_usd": budget_usd,
        "risk_profile": rp_name,
        "max_position_pct": pos_cap_pct,
        "events_analyzed": len(enriched_events),
        "mature_events_count": mature_count,
        "settled_skipped_count": total_settled_skipped,
        "high_prob_bets_count": len(high_prob_bets),
        "high_prob_bets": high_prob_bets[:25],
        "events": enriched_events,
    }


def validate_and_filter_gemini_picks(
    parsed: Dict[str, Any],
    dataset: Dict[str, Any],
    min_win_prob_pct: Optional[float] = None,
    risk_profile: str = "strict",
    portfolio_context: Optional[Dict[str, Any]] = None,
    max_position_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """
    8-Gate Deterministic Safety Firewall setelah Gemini menjawab:
    - Menolak halusinasi bracket/angka atau klaim overconfident LLM.
    - Menimpa SEMUA metrik keuangan (VWAP, Limit Max, Safe Buy USD, Profit, EV) langsung dari orderbook CLOB nyata.
    - Mendukung 4 profil risiko: `strict` (~99%), `aggressive` (>=96%), `bold` (>=94%), `turbo` (>=91%).
    - Menerapkan batas maks per posisi berbasis % Total Portofolio (`max_position_pct`, default 10%).
    - Upgrade #1 (Maker Sniper 0% Fee): Jika semua syarat cuaca & kesehatan Bid lolos tetapi Ask terlalu mahal / spread lebar,
      otomatis ubah ke order pasif Maker `post_only=True` (0% fee) di `best_bid + 1 tick` jika edge EV >= +1.5%.
    - Upgrade #2 (Multi-Bracket Ladder): Mengizinkan hingga 3 bracket aman di 1 kota matang dengan batas kumulatif kota
      proporsional terhadap cap posisi & plafon profil.
    """
    rp = get_risk_profile(risk_profile or dataset.get("risk_profile") or "strict")
    rp_name = rp["name"]
    min_prob = float(min_win_prob_pct) if min_win_prob_pct is not None else float(rp["min_win_prob_pct"])
    pos_cap_pct = clamp_max_position_pct(
        max_position_pct if max_position_pct is not None else dataset.get("max_position_pct")
    )
    pos_cap_frac = pos_cap_pct / 100.0

    ev_by_title = {(e.get("event_title") or "").strip().lower(): e for e in dataset.get("events", [])}
    ev_by_url = {(e.get("url") or "").strip().lower(): e for e in dataset.get("events", [])}
    ev_by_icao_kind: Dict[Tuple[str, str], Dict[str, Any]] = {}
    token_to_slug: Dict[str, str] = {}
    for e in dataset.get("events", []):
        key = ((e.get("icao") or "").upper(), e.get("kind") or "highest")
        if key not in ev_by_icao_kind:
            ev_by_icao_kind[key] = e
        eslug = str(e.get("slug") or "")
        for b in (e.get("brackets") or []):
            if b.get("yes_token_id"):
                token_to_slug[str(b["yes_token_id"])] = eslug
            if b.get("no_token_id"):
                token_to_slug[str(b["no_token_id"])] = eslug

    # Hitung eksposur eksisting per kota dari portofolio aktif + open orders (untuk Multi-Bracket Ladder City Cap)
    used_city_usd: Dict[str, float] = {}
    city_pick_count: Dict[str, int] = {}
    if isinstance(portfolio_context, dict):
        for ap in (portfolio_context.get("active_positions") or []):
            aid = str(ap.get("asset_id") or "")
            c_slug = token_to_slug.get(aid) or ""
            if not c_slug:
                ap_url = (ap.get("url") or "").strip().lower()
                ap_ev = ev_by_url.get(ap_url) or ev_by_title.get((ap.get("title") or "").strip().lower())
                if ap_ev:
                    c_slug = str(ap_ev.get("slug") or "")
            if c_slug:
                used_city_usd[c_slug] = round(used_city_usd.get(c_slug, 0.0) + float(ap.get("cost_usd") or 0.0), 2)
        for oo in (portfolio_context.get("open_orders") or []):
            if str(oo.get("side") or "BUY").upper() != "BUY":
                continue
            oid_tok = str(oo.get("token_id") or oo.get("asset_id") or "")
            c_slug = token_to_slug.get(oid_tok) or ""
            if c_slug:
                used_city_usd[c_slug] = round(used_city_usd.get(c_slug, 0.0) + float(oo.get("remaining_usd") or oo.get("cost_usd") or 0.0), 2)

    prelim_passed: List[Dict[str, Any]] = []
    verified: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    seen_keys = set()

    for orig_idx, raw_p in enumerate(parsed.get("top_picks") or []):
        title_k = (raw_p.get("event_title") or "").strip().lower()
        url_k = (raw_p.get("url") or "").strip().lower()
        icao_k = (raw_p.get("icao") or "").strip().upper()
        ev = ev_by_url.get(url_k) or ev_by_title.get(title_k)
        if ev is None and icao_k:
            guess_kind = "lowest" if "lowest" in title_k else "highest"
            ev = ev_by_icao_kind.get((icao_k, guess_kind))
        if ev is None:
            rejected.append({
                "event_title": raw_p.get("event_title"),
                "bracket": raw_p.get("bracket"),
                "action": raw_p.get("action"),
                "reject_reason": "Event tidak ditemukan di data live CLOB (kemungkinan halusinasi).",
            })
            continue

        action_raw = (raw_p.get("action") or "").upper()
        if "YES" in action_raw:
            side = "YES"
            action_norm = "BUY YES"
        elif "NO" in action_raw:
            side = "NO"
            action_norm = "BUY NO"
        else:
            rejected.append({
                "event_title": ev.get("event_title"),
                "bracket": raw_p.get("bracket"),
                "action": raw_p.get("action"),
                "reject_reason": "Aksi bukan BUY YES / BUY NO.",
            })
            continue

        # Cocokkan bracket persis
        b_label_req = (raw_p.get("bracket") or "").strip().lower()
        bracket_obj = None
        for b in ev.get("brackets", []):
            if (b.get("label") or "").strip().lower() == b_label_req:
                bracket_obj = b
                break
        if bracket_obj is None:
            rejected.append({
                "event_title": ev.get("event_title"),
                "bracket": raw_p.get("bracket"),
                "action": action_norm,
                "reject_reason": "Bracket tidak ditemukan di orderbook CLOB aktif.",
            })
            continue

        ev_slug = str(ev.get("slug") or "")
        dedup_key = (ev_slug, bracket_obj["label"], action_norm)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        pfx = "yes" if side == "YES" else "no"
        best_ask = float(bracket_obj.get(f"{pfx}_ask") or 0.0)
        best_bid = float(bracket_obj.get(f"{pfx}_best_bid") or 0.0)
        bid_ask_spread = float(bracket_obj.get(f"{pfx}_spread") if bracket_obj.get(f"{pfx}_spread") is not None else (max(0.0, best_ask - best_bid) if best_bid > 0 else 1.0))
        bid_depth_5c = float(bracket_obj.get(f"{pfx}_bid_depth_5c_usd") or 0.0)
        safe_limit = float(bracket_obj.get(f"{pfx}_safe_limit") or 0.0)
        safe_liq_usd = float(bracket_obj.get(f"{pfx}_safe_liq_usd") or 0.0)
        exec_tick_size = float(bracket_obj.get("tick_size") or 0.01)

        lo = float(bracket_obj["lo"])
        hi = float(bracket_obj["hi"])
        kind = ev.get("kind", "highest")
        unit = ev.get("unit", "C")
        obs_max = ev.get("metar_obs_max")
        obs_min = ev.get("metar_obs_min")
        obs_max_r = ev.get("metar_obs_max_rounded")
        obs_min_r = ev.get("metar_obs_min_rounded")
        fc_rem_max_w = ev.get("fc_rem_max_worst")
        fc_rem_min_w = ev.get("fc_rem_min_worst")
        spread_c = float(ev.get("model_spread_c") or 0.0)
        hrs_rem = float(ev.get("hours_remaining") or 99.0)
        loc_hr = float(ev.get("local_hour") or 0.0)
        hrs_since_ss = ev.get("hours_since_sunset")
        after_sunset = bool(ev.get("is_after_sunset"))
        metar_stale = bool(ev.get("metar_stale"))
        trend_3h = ev.get("trend_3h")

        try:
            ai_prob = float(raw_p.get("win_probability_pct") or 0.0)
        except (TypeError, ValueError):
            ai_prob = 0.0

        # Cek apakah ini 100% MATHEMATICAL LOCK dari METAR resmi
        is_math_lock = (
            (kind == "highest" and side == "NO" and obs_max_r is not None and obs_max_r > hi)
            or (kind == "lowest" and side == "NO" and obs_min_r is not None and obs_min_r < lo)
        )
        lock_tag = "MATHEMATICAL_LOCK" if is_math_lock else (
            "LOWEST_EVENING_LOCK" if kind == "lowest" else (
                "POST_SUNSET_LOCK" if after_sunset else "LATE_AFTERNOON_COOLING_LOCK"
            )
        )

        # Pass 1: Evaluasi 8-Gate pada kapasitas individu berbasis TOTAL PORTOFOLIO & cap `max_position_pct` (default 10%)
        ctx_bankroll = float((portfolio_context or {}).get("total_bankroll_usd") or 0.0)
        total_bankroll = ctx_bankroll if ctx_bankroll > 0.0 else float(dataset.get("budget_usd") or 100.0)
        is_high_conf_city = is_math_lock or after_sunset or (kind == "lowest" and loc_hr >= rp["lowest_min_hour"])
        raw_city_cap_pct = rp["city_cap_high_pct"] if is_high_conf_city else rp["city_cap_pre_pct"]
        city_cap_pct = min(raw_city_cap_pct, pos_cap_frac * (2.0 if is_high_conf_city else 1.5))
        city_cap_usd = round(total_bankroll * city_cap_pct, 2)

        alloc_pct = min(get_alloc_pct(lock_tag, risk_profile=rp_name), pos_cap_frac)
        alloc_cap_usd = round(min(total_bankroll * alloc_pct, city_cap_usd), 2)
        min_buy = 5.0 if total_bankroll >= 40.0 else 2.0
        min_prof = round(max(0.05, min(0.20, alloc_cap_usd * 0.008)), 2)

        raw_safe_lvls = bracket_obj.get(f"_{pfx}_safe_levels")
        fee_meta = bracket_obj.get("_fee_meta") or {}
        if raw_safe_lvls:
            sim_alloc = simulate_buy_100(raw_safe_lvls, fee_meta, budget=alloc_cap_usd)
            safe_buy_usd = float(sim_alloc["safe_buy_usd"])
            safe_vwap = float(sim_alloc["safe_vwap"])
            safe_shares = float(sim_alloc["safe_shares"])
            safe_profit = float(sim_alloc["safe_net_profit_usd"])
            safe_be_pct = float(sim_alloc["safe_breakeven_prob_pct"])
            full_safe = bool(sim_alloc["full_budget_safe"])
        else:
            raw_buy = float(bracket_obj.get(f"{pfx}_safe_buy_usd") or 0.0)
            ratio = min(1.0, alloc_cap_usd / raw_buy) if raw_buy > 0 else 0.0
            safe_buy_usd = round(raw_buy * ratio, 2)
            safe_vwap = float(bracket_obj.get(f"{pfx}_safe_vwap") or 0.0)
            safe_shares = round(float(bracket_obj.get(f"{pfx}_safe_shares") or 0.0) * ratio, 2)
            safe_profit = round(float(bracket_obj.get(f"{pfx}_safe_profit") or 0.0) * ratio, 2)
            safe_be_pct = float(bracket_obj.get(f"{pfx}_safe_breakeven_pct") or 100.0)
            full_safe = safe_buy_usd >= alloc_cap_usd * 0.98

        # Pisahkan kegagalan METEOROLOGI/BID (mutlak ditolak) vs kegagalan HARGA ASK/SPREAD (bisa diselamatkan Maker Sniper 0% Fee!)
        meteo_fails: List[str] = []
        ask_fails: List[str] = []

        # Gate 1: Ambang probabilitas sesuai profil risiko (MUTLAK)
        if ai_prob < min_prob:
            meteo_fails.append(f"Probabilitas {ai_prob:.1f}% < ambang {rp['label']} ({min_prob:.1f}%)")

        # Gate 2: Likuiditas ask & profit minimum Taker
        if safe_buy_usd < min_buy or safe_profit < min_prof or best_ask <= 0.0 or best_ask > 0.985:
            ask_fails.append(f"Likuiditas aman (${safe_buy_usd:.2f}) atau profit (${safe_profit:.2f}) terlalu kecil / ask ${best_ask:.3f} > $0.985")

        # Gate 3: Expected Value positif & margin edge vs breakeven + taker fee
        ev_usd, ev_pct = calc_expected_value(ai_prob, safe_buy_usd, safe_profit)
        if ev_usd <= 0.0 or (ai_prob - safe_be_pct) < rp["min_ev_edge_pct"]:
            ask_fails.append(f"EV tidak positif (${ev_usd:+.2f}, prob {ai_prob:.1f}% vs breakeven+fee {safe_be_pct:.1f}%)")

        # Gate 4: Data METAR harus segar (kecuali lock matematis yang sudah tercatat) (MUTLAK)
        if not is_math_lock and metar_stale:
            meteo_fails.append(f"Data METAR basi ({ev.get('metar_age_min')} menit > 90 menit)")

        # Gate 5: Anti-overconfidence vs konsensus pasar (MUTLAK)
        min_mkt_ask = rp["lowest_min_ask"] if (kind == "lowest" and loc_hr >= rp["lowest_min_hour"]) else rp["highest_min_ask"]
        if not is_math_lock and best_ask < min_mkt_ask:
            meteo_fails.append(f"Kontradiksi pasar: harga CLOB ${best_ask:.3f} (< {int(min_mkt_ask*100)}%) tanpa bukti lock matematis METAR")

        # Gate 6: Jendela matang dinamis (`fc_peak_hour` lintas musim) & proteksi exact bracket BUY YES (MUTLAK)
        if kind == "highest" and side == "YES" and hi < 999:
            fc_pk = ev.get("fc_peak_hour")
            is_warm_front_night = (fc_pk is not None and float(fc_pk) >= 19.0)
            if fc_pk is not None:
                pk_f = float(fc_pk)
                if 11.0 <= pk_f <= 18.5:
                    dyn_yes_hr = max(11.5, pk_f + float(rp["peak_yes_offset_h"]))
                elif pk_f < 11.0:
                    dyn_yes_hr = float(rp["early_peak_yes_h"])
                else:
                    dyn_yes_hr = min(22.0, pk_f + 0.5)
            else:
                dyn_yes_hr = float(rp["yes_late_aft_hour"])
            in_post_ss = (
                (after_sunset or hrs_rem <= 3.0)
                and (not is_warm_front_night or (fc_pk is not None and loc_hr >= float(fc_pk)))
            )
            in_late_aft = (
                not in_post_ss
                and not is_warm_front_night
                and loc_hr >= dyn_yes_hr
                and hrs_since_ss is not None
                and hrs_since_ss >= -rp["yes_late_aft_before_ss_h"]
            )
            if not (in_post_ss or in_late_aft):
                pk_txt = f", puncak fc {ev.get('fc_peak_local')}" if ev.get("fc_peak_local") else ""
                wf_txt = " [WARM FRONT MALAM]" if is_warm_front_night else ""
                meteo_fails.append(f"Belum masuk jendela matang Highest (lokal {ev.get('local_now')}{pk_txt}, sunset {ev.get('sunset_local')}{wf_txt}) — exact bracket '{bracket_obj['label']}' masih bisa terlampaui")
            if fc_rem_max_w is not None and fc_rem_max_w >= hi + 0.3:
                meteo_fails.append(f"Prakiraan worst-case ECMWF/GFS ({fc_rem_max_w}°{unit}) berpotensi melampaui batas atas {hi:g}°{unit}")
            if obs_max is not None and ev.get("latest_temp") is not None and fc_rem_max_w is not None:
                drop_c = delta_to_c(obs_max - max(float(ev["latest_temp"]), float(fc_rem_max_w)), unit)
                req_drop = rp["yes_post_ss_drop_c"] if in_post_ss else rp["yes_late_aft_drop_c"]
                if drop_c < req_drop:
                    meteo_fails.append(f"Suhu belum turun cukup jauh dari puncak (margin {drop_c:.1f}°C < {req_drop:.1f}°C)")
            if in_late_aft:
                if trend_3h is None or delta_to_c(float(trend_3h), unit) > rp["yes_late_aft_trend_c"]:
                    meteo_fails.append(f"Pra-sunset wajib tren 3 jam aktif mendingin (<= {rp['yes_late_aft_trend_c']:.1f}°C)")
                if spread_c > rp["yes_late_aft_spread_c"]:
                    meteo_fails.append(f"Pra-sunset wajib spread 3 model <= {rp['yes_late_aft_spread_c']:.1f}°C (aktual {spread_c:.1f}°C)")
                if best_ask < rp["yes_late_aft_min_ask"]:
                    meteo_fails.append(f"Pra-sunset wajib konsensus pasar >= ${rp['yes_late_aft_min_ask']:.2f} (aktual ${best_ask:.3f})")

        if kind == "lowest" and side == "YES" and lo > -999:
            fc_pk_lo = ev.get("fc_peak_hour")
            is_cold_front_night = (fc_pk_lo is not None and float(fc_pk_lo) >= 19.0)
            if loc_hr < rp["lowest_min_hour"] and hrs_rem > rp["lowest_max_hrs_rem"]:
                meteo_fails.append(f"Belum masuk jendela matang Lowest malam (>= {int(rp['lowest_min_hour']):02d}:00 lokal; sekarang {ev.get('local_now')})")
            if is_cold_front_night and loc_hr < float(fc_pk_lo):
                meteo_fails.append(f"COLD FRONT MALAM terdeteksi (lembah suhu diprediksi jam {ev.get('fc_peak_local')}; sekarang {ev.get('local_now')}) — suhu masih bisa jatuh di bawah minimum hari ini")
            if fc_rem_min_w is not None and fc_rem_min_w <= lo - 0.3:
                meteo_fails.append(f"Prakiraan terdingin 3 model ({fc_rem_min_w}°{unit}) berpotensi menembus bawah {lo:g}°{unit}")
            if obs_min is not None and ev.get("latest_temp") is not None and fc_rem_min_w is not None:
                above_c = delta_to_c(min(float(ev["latest_temp"]), float(fc_rem_min_w)) - obs_min, unit)
                if above_c < rp["lowest_above_c"]:
                    meteo_fails.append(f"Suhu malam terlalu dekat minimum subuh (margin {above_c:.1f}°C < {rp['lowest_above_c']:.1f}°C)")

        # Gate 7: Multi-model ECMWF/GFS spread & margin jarak aman (untuk non-mathematical lock) (MUTLAK)
        if not is_math_lock:
            if spread_c > rp["max_model_spread_c"]:
                meteo_fails.append(f"Model ECMWF vs GFS berbeda tajam ({spread_c:.1f}°C > {rp['max_model_spread_c']:.1f}°C)")
            req_no_m = rp["no_margin_c"]
            if kind == "highest" and side == "NO" and fc_rem_max_w is not None:
                models_vals = list((ev.get("fc_rem_models") or {}).values())
                fc_rem_min_of_max = min(models_vals) if models_vals else fc_rem_max_w
                obs_max_safe = float(obs_max) if obs_max is not None else -999.0
                gap_above_c = delta_to_c(lo - max(obs_max_safe, float(fc_rem_max_w)), unit)
                gap_below_c = delta_to_c(float(fc_rem_min_of_max) - hi, unit)
                if gap_above_c < req_no_m and gap_below_c < req_no_m:
                    meteo_fails.append(
                        f"Margin ke prakiraan multi-model terlalu sempit (jarak atas {gap_above_c:.1f}°C, bawah {gap_below_c:.1f}°C; butuh >= {req_no_m:.1f}°C)"
                    )
            if kind == "lowest" and side == "NO" and fc_rem_min_w is not None:
                models_vals = list((ev.get("fc_rem_models") or {}).values())
                fc_rem_max_of_min = max(models_vals) if models_vals else fc_rem_min_w
                obs_min_safe = float(obs_min) if obs_min is not None else 999.0
                gap_below_c = delta_to_c(min(obs_min_safe, float(fc_rem_min_w)) - hi, unit)
                gap_above_c = delta_to_c(lo - float(fc_rem_max_of_min), unit)
                if gap_below_c < req_no_m and gap_above_c < req_no_m:
                    meteo_fails.append(
                        f"Margin lowest ke prakiraan multi-model terlalu sempit (< {req_no_m:.1f}°C)"
                    )

        # Gate 8: Exit Liquidity & Bid-Ask Spread Guard (Bid health MUTLAK; spread lebar bisa diselamatkan Maker Sniper)
        if not is_math_lock:
            if best_bid < rp["min_best_bid"]:
                meteo_fails.append(f"Best Bid terlalu rendah (${best_bid:.3f} < ${rp['min_best_bid']:.2f}) — tidak didukung konsensus sisi jual")
            if bid_depth_5c < rp["min_bid_depth_5c"]:
                meteo_fails.append(f"Likuiditas keluar (Bid 5¢) terlalu tipis (${bid_depth_5c:.1f} < ${rp['min_bid_depth_5c']:.0f}) — sulit cut-loss jika cuaca berubah")
            if bid_ask_spread > rp["max_bid_ask_spread"]:
                ask_fails.append(f"Spread terlalu lebar (${bid_ask_spread:.3f} > ${rp['max_bid_ask_spread']:.3f}; bid ${best_bid:.3f} vs ask ${best_ask:.3f}) — risiko fake-ask/tidak likuid")

        execution_mode = "taker_or_config"
        post_only_forced = False

        # Upgrade #1 (MAKER SNIPER 0% FEE): Jika meteorologi & kesehatan Bid 100% LOLOS namun Ask kemahalan / spread lebar!
        # Filter Volume Nyata: wajib event >= $3.000 & bracket >= $300 agar tidak antre di pasar sepi ($0-$90/hari)!
        if not meteo_fails and ask_fails:
            ev_vol_f = float(ev.get("volume_24h") or 0.0)
            brk_vol_f = float(bracket_obj.get("volume_24h") or 0.0)
            if ev_vol_f < 3000.0 or brk_vol_f < 300.0:
                ask_fails.append(
                    f"Volume pasar terlalu sepi untuk Maker Sniper (bracket ${brk_vol_f:.0f} < $300 / event ${ev_vol_f:.0f} < $3.000) — risiko antrian tidak pernah terisi"
                )
            else:
                min_maker_bid = 0.50 if is_math_lock else float(rp["min_best_bid"])
                max_maker_ev_px = (ai_prob - 1.5) / 100.0
                if best_bid >= min_maker_bid and best_ask > (best_bid + exec_tick_size):
                    raw_mpx = min(best_bid + exec_tick_size, best_ask - exec_tick_size, max_maker_ev_px, 0.965)
                    maker_px = round_price_to_tick(raw_mpx, exec_tick_size)
                    maker_edge = round(ai_prob - (maker_px * 100.0), 2)
                    if 0.50 <= maker_px <= 0.965 and maker_px >= best_bid and maker_px < best_ask and maker_edge >= 1.5:
                        m_shares = math.floor((alloc_cap_usd / maker_px) * 100.0) / 100.0
                        m_cost = round(m_shares * maker_px, 2)
                        m_prof = round(m_shares * (1.0 - maker_px), 2)
                        m_ev_usd, m_ev_pct = calc_expected_value(ai_prob, m_cost, m_prof)
                        if m_cost >= min_buy and m_prof >= min_prof and m_ev_usd > 0.0:
                            execution_mode = "maker_sniper"
                            post_only_forced = True
                            safe_buy_usd = m_cost
                            safe_vwap = maker_px
                            safe_limit = maker_px
                            safe_liq_usd = m_cost
                            safe_shares = m_shares
                            safe_profit = m_prof
                            safe_be_pct = round(maker_px * 100.0, 2)
                            ev_usd, ev_pct = m_ev_usd, m_ev_pct
                            full_safe = True
                            ask_fails = []

        reasons_fail = meteo_fails + ask_fails
        if reasons_fail:
            rejected.append({
                "event_title": ev.get("event_title"),
                "icao": ev.get("icao"),
                "bracket": bracket_obj["label"],
                "action": action_norm,
                "ai_prob_pct": ai_prob,
                "best_ask": best_ask,
                "best_bid": best_bid,
                "bid_ask_spread": bid_ask_spread,
                "reject_reason": " · ".join(reasons_fail),
            })
            continue

        # LOLOS SEMUA 8 GATE (Pass 1)! Simpan ke antrian Pass 2 agar Taker Instan SELALU diprioritaskan di atas Maker Sniper untuk kuota kota!
        prelim_passed.append({
            "orig_idx": orig_idx,
            "ev": ev,
            "ev_slug": ev_slug,
            "bracket_obj": bracket_obj,
            "pfx": pfx,
            "action_norm": action_norm,
            "raw_p": raw_p,
            "raw_safe_lvls": raw_safe_lvls,
            "fee_meta": fee_meta,
            "lock_tag": lock_tag,
            "is_math_lock": is_math_lock,
            "execution_mode": execution_mode,
            "post_only_forced": post_only_forced,
            "total_bankroll": total_bankroll,
            "min_buy": min_buy,
            "min_prof": min_prof,
            "city_cap_pct": city_cap_pct,
            "city_cap_usd": city_cap_usd,
            "alloc_pct": alloc_pct,
            "alloc_cap_usd": alloc_cap_usd,
            "ai_prob": ai_prob,
            "best_ask": best_ask,
            "best_bid": best_bid,
            "bid_ask_spread": bid_ask_spread,
            "bid_depth_5c": bid_depth_5c,
            "exec_tick_size": exec_tick_size,
            "spread_c": spread_c,
            "safe_limit": safe_limit,
            "safe_buy_usd": safe_buy_usd,
            "safe_vwap": safe_vwap,
            "safe_shares": safe_shares,
            "safe_profit": safe_profit,
            "safe_be_pct": safe_be_pct,
            "safe_liq_usd": safe_liq_usd,
            "full_safe": full_safe,
            "ev_usd": ev_usd,
            "ev_pct": ev_pct,
        })

    # Pass 2: Urutkan Taker Instan (0) DULU baru Maker Sniper Pasif (1) sesuai urutan Gemini, lalu terapkan Shared City Cap 50%/55% & maks 3 bracket/kota!
    prelim_passed.sort(key=lambda c: (1 if c["post_only_forced"] else 0, c["orig_idx"]))
    for c in prelim_passed:
        ev = c["ev"]
        ev_slug = c["ev_slug"]
        bracket_obj = c["bracket_obj"]
        pfx = c["pfx"]
        action_norm = c["action_norm"]
        raw_p = c["raw_p"]
        post_only_forced = c["post_only_forced"]
        execution_mode = c["execution_mode"]
        total_bankroll = c["total_bankroll"]
        min_buy = c["min_buy"]
        min_prof = c["min_prof"]
        city_cap_pct = c["city_cap_pct"]
        city_cap_usd = c["city_cap_usd"]
        alloc_pct = c["alloc_pct"]
        ai_prob = c["ai_prob"]
        best_ask = c["best_ask"]
        best_bid = c["best_bid"]
        bid_ask_spread = c["bid_ask_spread"]
        bid_depth_5c = c["bid_depth_5c"]
        exec_tick_size = c["exec_tick_size"]
        spread_c = c["spread_c"]
        safe_limit = c["safe_limit"]
        safe_buy_usd = c["safe_buy_usd"]
        safe_vwap = c["safe_vwap"]
        safe_shares = c["safe_shares"]
        safe_profit = c["safe_profit"]
        safe_be_pct = c["safe_be_pct"]
        safe_liq_usd = c["safe_liq_usd"]
        full_safe = c["full_safe"]
        ev_usd = c["ev_usd"]
        ev_pct = c["ev_pct"]

        city_used_now = float(used_city_usd.get(ev_slug, 0.0))
        rem_city_usd = round(max(0.0, city_cap_usd - city_used_now), 2)
        if city_pick_count.get(ev_slug, 0) >= 3:
            rejected.append({
                "event_title": ev.get("event_title"),
                "icao": ev.get("icao"),
                "bracket": bracket_obj["label"],
                "action": action_norm,
                "ai_prob_pct": ai_prob,
                "best_ask": best_ask,
                "best_bid": best_bid,
                "bid_ask_spread": bid_ask_spread,
                "reject_reason": "Batas Multi-Bracket Ladder (maks 3 bracket per kota) tercapai.",
            })
            continue
        if rem_city_usd < min_buy:
            rejected.append({
                "event_title": ev.get("event_title"),
                "icao": ev.get("icao"),
                "bracket": bracket_obj["label"],
                "action": action_norm,
                "ai_prob_pct": ai_prob,
                "best_ask": best_ask,
                "best_bid": best_bid,
                "bid_ask_spread": bid_ask_spread,
                "reject_reason": f"Batas kumulatif kota ({int(city_cap_pct*100)}% = ${city_cap_usd:.0f}, terpakai ${city_used_now:.2f}) sudah penuh.",
            })
            continue

        final_alloc_cap = round(min(c["alloc_cap_usd"], rem_city_usd), 2)
        if final_alloc_cap < safe_buy_usd - 0.01:
            if post_only_forced:
                safe_shares = math.floor((final_alloc_cap / safe_limit) * 100.0) / 100.0
                safe_buy_usd = round(safe_shares * safe_limit, 2)
                safe_profit = round(safe_shares * (1.0 - safe_limit), 2)
                safe_liq_usd = safe_buy_usd
                ev_usd, ev_pct = calc_expected_value(ai_prob, safe_buy_usd, safe_profit)
                full_safe = True
            elif c["raw_safe_lvls"]:
                sim_rescaled = simulate_buy_100(c["raw_safe_lvls"], c["fee_meta"], budget=final_alloc_cap)
                safe_buy_usd = float(sim_rescaled["safe_buy_usd"])
                safe_vwap = float(sim_rescaled["safe_vwap"])
                safe_shares = float(sim_rescaled["safe_shares"])
                safe_profit = float(sim_rescaled["safe_net_profit_usd"])
                safe_be_pct = float(sim_rescaled["safe_breakeven_prob_pct"])
                full_safe = bool(sim_rescaled["full_budget_safe"])
                ev_usd, ev_pct = calc_expected_value(ai_prob, safe_buy_usd, safe_profit)
            else:
                ratio_r = (final_alloc_cap / safe_buy_usd) if safe_buy_usd > 0 else 0.0
                safe_buy_usd = round(safe_buy_usd * ratio_r, 2)
                safe_shares = round(safe_shares * ratio_r, 2)
                safe_profit = round(safe_profit * ratio_r, 2)
                ev_usd, ev_pct = calc_expected_value(ai_prob, safe_buy_usd, safe_profit)
            if safe_buy_usd < min_buy or safe_profit < min_prof or ev_usd <= 0.0:
                rejected.append({
                    "event_title": ev.get("event_title"),
                    "icao": ev.get("icao"),
                    "bracket": bracket_obj["label"],
                    "action": action_norm,
                    "ai_prob_pct": ai_prob,
                    "best_ask": best_ask,
                    "best_bid": best_bid,
                    "bid_ask_spread": bid_ask_spread,
                    "reject_reason": f"Sisa kuota kota (${rem_city_usd:.2f}) terlalu kecil untuk profit/EV minimum.",
                })
                continue

        actual_alloc_pct = round((safe_buy_usd / total_bankroll) * 100.0, 1) if total_bankroll > 0 else 0.0
        used_city_usd[ev_slug] = round(city_used_now + safe_buy_usd, 2)
        city_pick_count[ev_slug] = city_pick_count.get(ev_slug, 0) + 1

        exec_token_id = str(bracket_obj.get(f"{pfx}_token_id") or "")
        exec_neg_risk = bool(bracket_obj.get("neg_risk", True))
        exec_min_order_size = float(bracket_obj.get("min_order_size") or 5.0)
        ev_target_date = str(ev.get("target_date") or "")

        caution_default = (
            f"MAKER SNIPER 0% FEE: Antre pasif Post-Only @ ${safe_limit:.3f} (vs Ask ${best_ask:.3f}, TTL 45m + Auto Re-Quote). "
            f"Alokasi {actual_alloc_pct:.1f}% modal (kota terpakai ${used_city_usd[ev_slug]:.2f}/${city_cap_usd:.0f})."
            if post_only_forced
            else (
                f"Alokasi {actual_alloc_pct:.1f}% dari modal ${total_bankroll:.0f} (maks {int(alloc_pct*100)}%, profil {rp['label']}; "
                f"kota ${used_city_usd[ev_slug]:.2f}/${city_cap_usd:.0f}). Limit Order <= ${safe_limit:.3f}, spread ${bid_ask_spread:.3f}, bid depth ${bid_depth_5c:.0f}."
            )
        )

        verified.append({
            "rank": len(verified) + 1,
            "event_title": ev.get("event_title"),
            "slug": ev_slug,
            "target_date": ev_target_date,
            "url": ev.get("url"),
            "icao": ev.get("icao"),
            "hours_remaining": ev.get("hours_remaining"),
            "bracket": bracket_obj["label"],
            "action": action_norm,
            "token_id": exec_token_id,
            "neg_risk": exec_neg_risk,
            "tick_size": exec_tick_size,
            "min_order_size": exec_min_order_size,
            "order_key": f"{ev_slug}|{ev_target_date}|{bracket_obj['label']}|{action_norm}",
            "lock_verified": c["lock_tag"],
            "risk_profile": rp_name,
            "execution_mode": execution_mode,
            "post_only_forced": post_only_forced,
            "city_cap_pct": round(city_cap_pct * 100.0, 0),
            "city_cap_usd": city_cap_usd,
            "city_used_after_usd": used_city_usd[ev_slug],
            "win_probability_pct": round(ai_prob, 1),
            "best_ask": round(best_ask, 4),
            "vwap_price": round(safe_vwap, 4),
            "max_limit_price": round(safe_limit, 4),
            "best_bid": round(best_bid, 4),
            "bid_ask_spread": round(bid_ask_spread, 4),
            "bid_depth_5c_usd": round(bid_depth_5c, 2),
            "alloc_pct_cap": round(alloc_pct * 100.0, 0),
            "alloc_cap_usd": final_alloc_cap,
            "alloc_pct_actual": actual_alloc_pct,
            "recommended_buy_usd": round(safe_buy_usd, 2),
            "safe_liquidity_usd": round(safe_liq_usd, 2),
            "shares_to_buy": round(safe_shares, 2),
            "fillable_budget": full_safe,
            "est_net_profit_usd": round(safe_profit, 2),
            "breakeven_prob_pct": round(safe_be_pct, 2),
            "ev_usd": ev_usd,
            "ev_pct": ev_pct,
            "model_spread_c": spread_c,
            "risk_level": "Sangat Rendah" if (c["is_math_lock"] or ai_prob >= 99.0) else ("Rendah" if ai_prob >= 98.0 else "Menengah-Rendah"),
            "reasoning_id": raw_p.get("reasoning_id") or "",
            "caution_id": raw_p.get("caution_id") or caution_default,
        })

    parsed["top_picks"] = verified
    parsed["rejected_picks"] = rejected
    parsed["guard_min_prob_pct"] = min_prob
    parsed["risk_profile"] = rp_name
    if not verified and rejected:
        parsed["summary_id"] = (
            f"8-Gate Firewall ({rp['label']}) aktif: {len(rejected)} kandidat awal ditolak otomatis karena belum memenuhi "
            f"syarat (margin >= {rp['no_margin_c']:.1f}°C, prob >= {min_prob:.1f}%, jendela matang, spread <= ${rp['max_bid_ask_spread']:.2f}, atau +EV). "
            f"Saran saat ini: TAHAN MODAL (0 transaksi) sampai muncul peluang valid."
        )
    return parsed


def _event_has_tradable_bracket(ev: Dict[str, Any]) -> bool:
    ev_vol = float(ev.get("volume_24h") or 0.0)
    for b in ev.get("brackets") or []:
        # Jalur Taker normal (tanpa batas volume karena Ask sudah nyata di orderbook)
        if (b.get("yes_safe_buy_usd", 0) >= 5.0 and b.get("yes_safe_profit", 0) >= 0.20 and 0.05 <= b.get("yes_ask", 0) <= 0.985):
            return True
        if (b.get("no_safe_buy_usd", 0) >= 5.0 and b.get("no_safe_profit", 0) >= 0.20 and 0.05 <= b.get("no_ask", 0) <= 0.985):
            return True
        # Jalur Maker Sniper 0% Fee (Bid sehat + ruang antre + volume nyata event >= $3.000 & bracket >= $300)
        brk_vol = float(b.get("volume_24h") or 0.0)
        if ev_vol >= 3000.0 and brk_vol >= 300.0:
            if (0.50 <= float(b.get("yes_best_bid") or 0) <= 0.955 and float(b.get("yes_ask") or 0) > float(b.get("yes_best_bid") or 0) + 0.015 and float(b.get("yes_bid_depth_5c_usd") or 0) >= 8.0):
                return True
            if (0.50 <= float(b.get("no_best_bid") or 0) <= 0.955 and float(b.get("no_ask") or 0) > float(b.get("no_best_bid") or 0) + 0.015 and float(b.get("no_bid_depth_5c_usd") or 0) >= 8.0):
                return True
    return False


def _strip_internal_event_fields(ev: Dict[str, Any]) -> Dict[str, Any]:
    """Hapus field internal (`_*`) sebelum mengirim JSON ke Gemini agar hemat token."""
    out = dict(ev)
    out["brackets"] = [
        {k: v for k, v in b.items() if not k.startswith("_")}
        for b in (ev.get("brackets") or [])
    ]
    return out


def _slim_event_for_gemini(ev: Dict[str, Any]) -> Dict[str, Any]:
    """
    Pangkas bracket mati/tidak likuid sebelum dikirim ke Gemini 4 agar ukuran prompt ~75% lebih ramping
    dan audit selesai dalam 15-35 detik (tetap mempertahankan kandidat Taker & Maker Sniper bervolume nyata).
    """
    out = dict(ev)
    ev_vol = float(ev.get("volume_24h") or 0.0)
    kept = []
    for b in (ev.get("brackets") or []):
        yes_ok = (0.60 <= float(b.get("yes_ask") or 0.0) <= 0.985) and float(b.get("yes_safe_buy_usd") or 0.0) >= 5.0
        no_ok = (0.60 <= float(b.get("no_ask") or 0.0) <= 0.985) and float(b.get("no_safe_buy_usd") or 0.0) >= 5.0
        brk_vol = float(b.get("volume_24h") or 0.0)
        vol_maker_ok = (ev_vol >= 3000.0 and brk_vol >= 300.0)
        yes_maker_ok = (
            vol_maker_ok
            and 0.50 <= float(b.get("yes_best_bid") or 0.0) <= 0.955
            and float(b.get("yes_ask") or 0.0) > float(b.get("yes_best_bid") or 0.0) + 0.015
            and float(b.get("yes_bid_depth_5c_usd") or 0.0) >= 8.0
        )
        no_maker_ok = (
            vol_maker_ok
            and 0.50 <= float(b.get("no_best_bid") or 0.0) <= 0.955
            and float(b.get("no_ask") or 0.0) > float(b.get("no_best_bid") or 0.0) + 0.015
            and float(b.get("no_bid_depth_5c_usd") or 0.0) >= 8.0
        )
        if not (yes_ok or no_ok or yes_maker_ok or no_maker_ok):
            continue
        slim_b = {
            k: v for k, v in b.items()
            if not k.startswith("_") and k not in ("yes_top3", "no_top3", "yes_token_id", "no_token_id", "min_order_size", "neg_risk")
        }
        kept.append(slim_b)
    out["brackets"] = kept
    return out


def validate_position_actions(
    parsed: Dict[str, Any],
    portfolio_context: Optional[Dict[str, Any]],
    dataset: Dict[str, Any],
    min_win_prob_pct: Optional[float] = None,
    risk_profile: str = "strict",
    max_position_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Deterministic Risk Firewall untuk keputusan Manajer Posisi Gemini (HOLD / TAKE_PROFIT / STOP_LOSS / ADD_POSITION):
      - TAKE_PROFIT : wajib profit (best_bid > avg_price) DAN (best_bid >= $0.985 ATAU profit_captured_pct >= 75%).
      - STOP_LOSS   : wajib sedang rugi (best_bid < avg_price), bukan Math Lock menang, dan best_bid >= $0.03.
      - ADD_POSITION: anti-martingale (wajib win_prob >= ambang profil, lolos spread/bid/EV, tidak ada ancaman cuaca),
                      dibatasi ketat maks `max_position_pct`% Total Portofolio per posisi & cap kota proporsional.
      - HOLD        : default aman.
    """
    rp = get_risk_profile(risk_profile or dataset.get("risk_profile") or "strict")
    min_prob = float(min_win_prob_pct) if min_win_prob_pct is not None else float(rp["min_win_prob_pct"])
    pos_cap_pct = clamp_max_position_pct(
        max_position_pct if max_position_pct is not None else dataset.get("max_position_pct")
    )
    pos_cap_frac = pos_cap_pct / 100.0

    pos_list = (portfolio_context or {}).get("active_positions") or []
    pos_by_aid = {str(p.get("asset_id") or ""): p for p in pos_list if p.get("asset_id")}
    pos_by_title = {(p.get("title") or "").strip().lower(): p for p in pos_list}
    total_bankroll = float((portfolio_context or {}).get("total_bankroll_usd") or dataset.get("budget_usd") or 100.0)

    verified_actions: List[Dict[str, Any]] = []
    rejected_actions: List[Dict[str, Any]] = []
    seen_aids = set()

    for raw_a in (parsed.get("position_actions") or []):
        aid_req = str(raw_a.get("asset_id") or "").strip()
        title_req = (raw_a.get("title") or "").strip().lower()
        pos = pos_by_aid.get(aid_req) or pos_by_title.get(title_req)
        if pos is None:
            rejected_actions.append({
                "title": raw_a.get("title"),
                "action": raw_a.get("action"),
                "reject_reason": "Posisi tidak ditemukan pada daftar posisi aktif live (kemungkinan halusinasi).",
            })
            continue

        aid = str(pos.get("asset_id") or "")
        if aid in seen_aids:
            continue
        seen_aids.add(aid)

        act = str(raw_a.get("action") or "HOLD").strip().upper()
        if act not in ("HOLD", "TAKE_PROFIT", "STOP_LOSS", "ADD_POSITION"):
            act = "HOLD"

        avg_px = float(pos.get("avg_price") or 0.0)
        best_bid = float(pos.get("best_bid") or pos.get("current_price") or 0.0)
        best_ask = float(pos.get("best_ask") or pos.get("current_price") or 0.0)
        spread = float(pos.get("bid_ask_spread") if pos.get("bid_ask_spread") is not None else max(0.0, best_ask - best_bid))
        bid_depth_5c = float(pos.get("bid_depth_5c_usd") or 0.0)
        ask_safe_liq = float(pos.get("ask_safe_liq_usd") or 0.0)
        ask_safe_limit = float(pos.get("ask_safe_limit") or min(0.985, best_ask + 0.02))
        cur_size = float(pos.get("current_size") or 0.0)
        cur_cost = float(pos.get("cost_usd") or 0.0)
        unr_pnl = float(pos.get("unrealized_pnl_usd") or 0.0)
        prof_cap_pct = float(pos.get("profit_captured_pct") or 0.0)
        tick_sz = float(pos.get("tick_size") or 0.01)
        is_math_won = bool(pos.get("is_math_lock_won"))
        is_after_ss = bool(pos.get("is_after_sunset"))
        kind = str(pos.get("kind") or "highest")
        local_hr = float(pos.get("local_hour") or 0.0)
        reasoning = str(raw_a.get("reasoning_id") or "")
        urgency = str(raw_a.get("urgency") or "LOW").upper()
        try:
            ai_prob = float(raw_a.get("win_probability_pct") or 0.0)
        except (TypeError, ValueError):
            ai_prob = 0.0

        base_rec = {
            "asset_id": aid,
            "title": pos.get("title"),
            "outcome": pos.get("outcome"),
            "url": pos.get("url"),
            "icao": pos.get("icao") or "-",
            "action": act,
            "urgency": urgency,
            "current_size": round(cur_size, 4),
            "avg_price": round(avg_px, 4),
            "best_bid": round(best_bid, 4),
            "best_ask": round(best_ask, 4),
            "cost_usd": round(cur_cost, 2),
            "unrealized_pnl_usd": round(unr_pnl, 4),
            "profit_captured_pct": round(prof_cap_pct, 1),
            "win_probability_pct": round(ai_prob, 1),
            "tick_size": tick_sz,
            "neg_risk": bool(pos.get("neg_risk", True)),
            "reasoning_id": reasoning,
        }

        if act == "HOLD":
            verified_actions.append(base_rec)
            continue

        reasons_fail: List[str] = []

        if act == "TAKE_PROFIT":
            if best_bid <= avg_px:
                reasons_fail.append(f"TP ditolak: posisi belum profit (best_bid ${best_bid:.3f} <= avg ${avg_px:.3f})")
            if best_bid < 0.985 and prof_cap_pct < 75.0:
                reasons_fail.append(
                    f"TP terlalu dini: best_bid ${best_bid:.3f} < $0.985 dan profit terkunci baru {prof_cap_pct:.1f}% (< 75%)"
                )
            if cur_size < 1.0:
                reasons_fail.append(f"Ukuran posisi terlalu kecil ({cur_size:.2f} shares)")
            if bid_depth_5c < 2.0 and best_bid < 0.985:
                reasons_fail.append(f"Likuiditas bid terlalu tipis (${bid_depth_5c:.2f}) untuk TP")
            if reasons_fail:
                rejected_actions.append({**base_rec, "reject_reason": " · ".join(reasons_fail)})
                continue
            try:
                sell_pct = max(25.0, min(100.0, float(raw_a.get("sell_pct") or 100.0)))
            except (TypeError, ValueError):
                sell_pct = 100.0
            instant_tp = best_bid >= 0.985
            tgt_px = best_bid if instant_tp else max(best_bid, min(0.99, float(raw_a.get("target_price") or best_bid)))
            verified_actions.append({
                **base_rec,
                "sell_pct": round(sell_pct, 0),
                "sell_shares": math.floor(cur_size * (sell_pct / 100.0) * 100.0) / 100.0,
                "target_price": round(tgt_px, 4),
                "post_only": not instant_tp,
                "est_realized_pnl_usd": round((tgt_px - avg_px) * cur_size * (sell_pct / 100.0), 2),
            })
            continue

        if act == "STOP_LOSS":
            if is_math_won:
                reasons_fail.append("SL diblokir: posisi sudah LOCK MATEMATIS MENANG berdasarkan METAR resmi")
            if best_bid >= avg_px:
                reasons_fail.append(f"SL diblokir: posisi sedang profit (best_bid ${best_bid:.3f} >= avg ${avg_px:.3f})")
            if best_bid < 0.03:
                reasons_fail.append(f"SL diblokir: best_bid sudah terlalu rendah (${best_bid:.3f} < $0.03)")
            if cur_size < 1.0:
                reasons_fail.append(f"Ukuran posisi terlalu kecil ({cur_size:.2f} shares)")
            if reasons_fail:
                rejected_actions.append({**base_rec, "reject_reason": " · ".join(reasons_fail)})
                continue
            sl_limit = round(max(0.02, best_bid - 0.03), 4)
            verified_actions.append({
                **base_rec,
                "sell_pct": 100.0,
                "sell_shares": math.floor(cur_size * 100.0) / 100.0,
                "target_price": sl_limit,
                "post_only": False,
                "urgency": "HIGH",
                "est_realized_pnl_usd": round((best_bid - avg_px) * cur_size, 2),
            })
            continue

        if act == "ADD_POSITION":
            if ai_prob < min_prob:
                reasons_fail.append(f"ADD ditolak (Anti-Martingale): probabilitas {ai_prob:.1f}% < {min_prob:.1f}%")
            if best_ask <= 0.05 or best_ask > 0.985:
                reasons_fail.append(f"ADD ditolak: best_ask ${best_ask:.3f} di luar rentang aman ($0.05–$0.985)")
            if not is_math_won:
                if spread > rp["max_bid_ask_spread"]:
                    reasons_fail.append(f"ADD ditolak: spread terlalu lebar (${spread:.3f} > ${rp['max_bid_ask_spread']:.2f})")
                if best_bid < rp["min_best_bid"]:
                    reasons_fail.append(f"ADD ditolak: best_bid ${best_bid:.3f} < ${rp['min_best_bid']:.2f} (kurang konsensus pasar)")
                if bid_depth_5c < rp["min_bid_depth_5c"]:
                    reasons_fail.append(f"ADD ditolak: bid depth keluar 5¢ terlalu tipis (${bid_depth_5c:.1f} < ${rp['min_bid_depth_5c']:.0f})")
            # Cek EV positif sederhana di atas breakeven ask + margin profil
            be_pct = best_ask * 100.0
            if (ai_prob - be_pct) < rp["min_ev_edge_pct"]:
                reasons_fail.append(f"ADD ditolak: edge EV terlalu tipis (prob {ai_prob:.1f}% vs ask {be_pct:.1f}%)")

            # Cap Per-Posisi berbasis % Total Portofolio (`max_position_pct`) & Cap Kota proporsional
            is_high_conf_window = is_math_won or is_after_ss or (kind == "lowest" and local_hr >= rp["lowest_min_hour"])
            raw_city_cap = rp["city_cap_high_pct"] if is_high_conf_window else rp["city_cap_pre_pct"]
            max_cap_pct = min(raw_city_cap, pos_cap_frac)
            max_cap_usd = round(total_bankroll * max_cap_pct, 2)
            rem_cap_usd = round(max(0.0, max_cap_usd - cur_cost), 2)
            try:
                req_add = float(raw_a.get("add_usd") or rem_cap_usd)
            except (TypeError, ValueError):
                req_add = rem_cap_usd
            safe_add_usd = round(min(req_add, rem_cap_usd, ask_safe_liq if ask_safe_liq > 0 else req_add), 2)
            if safe_add_usd < 5.0:
                reasons_fail.append(
                    f"ADD ditolak: cap maks posisi ({pos_cap_pct:.0f}% portofolio = ${max_cap_usd:.2f}, terpakai ${cur_cost:.2f}) "
                    f"atau likuiditas ask (${ask_safe_liq:.2f}) tersisa ${safe_add_usd:.2f} < $5"
                )
            if reasons_fail:
                rejected_actions.append({**base_rec, "reject_reason": " · ".join(reasons_fail)})
                continue
            verified_actions.append({
                **base_rec,
                "add_usd": safe_add_usd,
                "max_limit_price": round(min(0.985, ask_safe_limit), 4),
                "max_event_cap_pct": round(max_cap_pct * 100.0, 0),
                "max_event_cap_usd": max_cap_usd,
                "post_add_total_usd": round(cur_cost + safe_add_usd, 2),
                "shares_to_add": math.floor((safe_add_usd / best_ask) * 100.0) / 100.0,
            })

    parsed["position_actions"] = verified_actions
    parsed["rejected_position_actions"] = rejected_actions
    return parsed


def call_gemini_analyzer(
    dataset: Dict[str, Any],
    model: str = "gemini-4-carbon",
    portfolio_context: Optional[Dict[str, Any]] = None,
    smart_trigger: bool = False,
    risk_profile: str = "strict",
    max_position_pct: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Focused Meteorological Auditor + Portfolio Manager (TP / SL / ADD / HOLD) & Cost Saver:
    - Mendukung 4 profil risiko: `strict` (~99%), `aggressive` (>=96%), `bold` (>=94%), `turbo` (>=91%).
    - Mendukung cap posisi berbasis % Total Portofolio (`max_position_pct`, default 10%).
    - Mode Default (`smart_trigger=False`): mengirim seluruh kota yang berada di Jendela Matang.
    - Mode Smart Pre-Trigger (`smart_trigger=True`, hemat ~90% kuota API): HANYA memanggil Gemini jika
      detektor deterministik menemukan kandidat potensial (`high_prob_bets > 0`) ATAU posisi aktif perlu diaudit.
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None

    rp = get_risk_profile(risk_profile or dataset.get("risk_profile") or "strict")
    rp_name = rp["name"]
    min_prob = float(rp["min_win_prob_pct"])
    pos_cap_pct = clamp_max_position_pct(
        max_position_pct if max_position_pct is not None else dataset.get("max_position_pct")
    )
    pos_cap_frac = pos_cap_pct / 100.0

    high_prob_bets = dataset.get("high_prob_bets") or []
    bet_slugs = {b.get("slug") for b in high_prob_bets}
    mature_candidates = [
        e for e in sorted(dataset["events"], key=lambda e: e.get("hours_remaining", 99))
        if (e.get("is_mature_window") or e.get("slug") in bet_slugs) and _event_has_tradable_bracket(e)
    ]
    active_positions = (portfolio_context or {}).get("active_positions") or []
    should_audit_positions = bool(active_positions) and bool((portfolio_context or {}).get("should_audit_positions", True))

    if smart_trigger and not high_prob_bets and not should_audit_positions:
        return {
            "model_used": f"{model} (Smart Pre-Trigger — Skip $0)",
            "skipped_gemini": True,
            "smart_trigger_skipped": True,
            "risk_profile": rp_name,
            "mature_audited_count": 0,
            "positions_audited_count": 0,
            "summary_id": (
                f"Smart Pre-Trigger Aktif (Hemat API · {rp['label']}): {len(mature_candidates)} kota matang dipantau, namun 0 kandidat lolos "
                f"pra-saring deterministik 8-Gate & posisi aktif dalam kondisi tenang (Watchdog 30d tetap berjaga). "
                f"Panggilan Gemini dilewati ($0 token) — saran saat ini: TAHAN MODAL."
            ),
            "top_picks": [],
            "rejected_picks": [],
            "position_actions": [],
            "rejected_position_actions": [],
            "guard_min_prob_pct": min_prob,
        }

    if not mature_candidates and not high_prob_bets and not should_audit_positions:
        return {
            "model_used": f"{model} (Hemat Kuota — Skip)",
            "skipped_gemini": True,
            "risk_profile": rp_name,
            "mature_audited_count": 0,
            "positions_audited_count": 0,
            "summary_id": (
                f"Hemat Kuota API Aktif ({rp['label']}): Saat ini 0 kota berada di jendela matang "
                f"dengan likuiditas ≥ $5 dan belum ada perubahan signifikan pada posisi aktif. "
                f"Panggilan Gemini dilewati otomatis — saran saat ini: TAHAN MODAL."
            ),
            "top_picks": [],
            "rejected_picks": [],
            "position_actions": [],
            "rejected_position_actions": [],
            "guard_min_prob_pct": min_prob,
        }

    # Di mode Smart Pre-Trigger, kirim hanya kota kandidat high_prob_bets (pangkas token input drastis!)
    events_for_gemini = (
        [e for e in mature_candidates if e.get("slug") in bet_slugs]
        if smart_trigger else mature_candidates
    )

    ctx_bankroll = float((portfolio_context or {}).get("total_bankroll_usd") or 0.0)
    total_portfolio_usd = round(ctx_bankroll if ctx_bankroll > 0.0 else float(dataset.get("budget_usd") or 100.0), 2)
    max_pos_usd = round(total_portfolio_usd * pos_cap_frac, 2)

    compact_payload: Dict[str, Any] = {
        "scanned_at_utc": dataset["scanned_at_utc"],
        "total_bankroll_usd": total_portfolio_usd,
        "max_position_pct": pos_cap_pct,
        "max_position_usd": max_pos_usd,
        "risk_profile": rp_name,
        "pre_detected_high_prob": high_prob_bets[:25],
        "mature_candidates_only": [_slim_event_for_gemini(e) for e in events_for_gemini[:25]],
    }
    if portfolio_context:
        compact_payload["portfolio_live"] = {
            "account_summary": portfolio_context.get("account_summary") or {},
            "active_positions": active_positions[:15],
            "open_orders": (portfolio_context.get("open_orders") or [])[:15],
        }

    alloc_math = int(round(min(rp["alloc_by_lock"]["MATHEMATICAL_LOCK"], pos_cap_frac) * 100))
    alloc_post = int(round(min(rp["alloc_by_lock"]["POST_SUNSET_LOCK"], pos_cap_frac) * 100))
    alloc_pre = int(round(min(rp["alloc_by_lock"]["LATE_AFTERNOON_COOLING_LOCK"], pos_cap_frac) * 100))
    cap_hi_pct = int(round(min(rp["city_cap_high_pct"], pos_cap_frac * 2.0) * 100))
    cap_pre_pct = int(round(min(rp["city_cap_pre_pct"], pos_cap_frac * 1.5) * 100))
    mode_desc = str(rp.get("prompt_desc") or f"MODE {rp['label']}: probabilitas >= {min_prob:.1f}% +EV.")

    prompt = (
        "Kamu adalah Chief Quantitative Trader, Portfolio Manager & Meteorological Auditor untuk Polymarket Weather Markets.\n"
        f"PROFIL RISIKO AKTIF: {rp['label']} — {mode_desc}\n"
        f"MISI UTAMA: PERTUMBUHAN MODAL KONSISTEN + DISIPLIN RISIKO. `total_bankroll_usd` (${total_portfolio_usd:.2f}) adalah **TOTAL PORTOFOLIO** (kas + nilai posisi aktif). "
        f"BATAS KETAT UKURAN 1 POSISI: maks **{pos_cap_pct:.0f}% Total Portofolio (${max_pos_usd:.2f})** per transaksi/bracket.\n"
        "Kamu punya DUA tugas:\n"
        f"  (A) Evaluasi `pre_detected_high_prob` DAN `mature_candidates_only` untuk PELUANG BARU (`top_picks`):\n"
        "      - **DEFAULT-APPROVE `pre_detected_high_prob`**: Kandidat di `pre_detected_high_prob` SUDAH lolos kalkulasi deterministik 3 model, orderbook, & EV positif. "
        "MASUKKAN kandidat tersebut ke `top_picks` secara default, dan HANYA boleh mem-VETO jika kamu menemukan **RED-FLAG METEOROLOGI NYATA & SPESIFIK** (mis. awan bubar drastis pra-sunset, pergeseran angin >= 60°, tekanan anjlok <= -3.5 hPa, front malam, atau bias model > 2°C terhadap METAR aktual). "
        "JANGAN pernah mem-VETO kandidat `pre_detected_high_prob` hanya karena keraguan umum — 8-Gate Firewall sudah memvalidasi angka matematisnya!\n"
        f"      - Selain `pre_detected_high_prob`, aktif cari peluang valid tambahan di `mature_candidates_only` (baik `BUY NO` maupun `BUY YES`) yang memenuhi probabilitas >= {min_prob:.1f}% +EV & likuiditas sehat. Jika benar-benar tidak ada kandidat layak, barulah jawab `\"top_picks\": []`.\n"
        "  (B) Jika ada `portfolio_live.active_positions`, bertindaklah seperti TRADER MANUSIA profesional untuk memutuskan aksi tiap posisi aktif (`position_actions`):\n"
        "      - `HOLD` (DEFAULT! Jangan churning/over-trading karena fluktuasi 1-2¢ jika cuaca masih aman).\n"
        "      - `TAKE_PROFIT`: HANYA jika posisi sudah profit DAN (`best_bid >= 0.985` ATAU `profit_captured_pct >= 75%`) agar modal cepat berputar ke kota lain.\n"
        "      - `STOP_LOSS`: HANYA jika ada ANCAMAN METEOROLOGI NYATA (METAR terbaru atau 3 model ECMWF/GFS berbalik mengancam bracket!) dan posisi sedang rugi (`best_bid < avg_price`). JANGAN pernah SL posisi yang sudah Lock Matematis menang!\n"
        f"      - `ADD_POSITION`: Boleh tambah posisi (scale-in) HANYA jika keyakinan meteorologi >= {min_prob:.1f}% & cuaca tetap kokoh (BUKAN martingale saat cuaca memburuk!), dengan total modal posisi tsb WAJIB <= {pos_cap_pct:.0f}% Total Portofolio (${max_pos_usd:.2f}).\n\n"
        "ATURAN RESOLUSI, LIKUIDITAS 2 ARAH, POSITION SIZING & AUDIT METEOROLOGI:\n"
        "1. Resolusi resmi: routine METAR `aviationweather.gov` (SPECI diabaikan), grup T+8 digit (0.1°C) mengalahkan body TT/DD, "
        "pembulatan half-up (16.5->17, -8.5->-8), resolve saat METAR pertama hari berikutnya terbit.\n"
        "2. AUDIT RED-FLAG NYATA pada `metar_raw_last3`, `wind_dir_now_deg`, `wind_dir_rem_shift_deg`, `cloud_rem_min_pct`..`cloud_rem_max_pct`, "
        "`pressure_change_rem_hpa`, dan `precip_prob_rem_max_pct`:\n"
        "   - Tolak `HIGHEST` pra-sunset bila awan berpotensi bubar tajam (`cloud_cover_pct >= 70%` turun ke `cloud_rem_min_pct <= 25%`) "
        "     atau pergeseran arah angin tajam (`wind_dir_rem_shift_deg >= 60°` / angin darat-foehn) yang mengancam bracket!\n"
        "   - Tolak `LOWEST` malam bila `pressure_change_rem_hpa <= -3.5 hPa` atau langit mendadak cerah (`cloud_rem_min_pct <= 15%`) + angin tenang "
        "     yang memicu pendinginan radiatif / cold front sebelum 23:59 lokal!\n"
        "3. JENDELA MATANG DINAMIS LINTAS MUSIM (`fc_peak_local`, `hours_since_peak`, `fc_peak_warning`) SESUAI PROFIL AKTIF:\n"
        "   - Cek `fc_peak_local` (jam puncak/lembah suhu terkonservatif dari 3 model ECMWF+GFS+best_match) dan `hours_since_peak`:\n"
        "     * Musim dingin (puncak ~12:00–13:00, sunset ~15:30) boleh matang lebih cepat setelah melewati `fc_peak_local`; musim panas (puncak ~16:00–17:00) WAJIB sabar menunggu lewat `fc_peak_local`.\n"
        "     * WAJIB VETO `BUY YES` (Highest maupun Lowest) jika `fc_peak_warning` berisi `WARM_FRONT_MALAM` atau `COLD_FRONT_MALAM` (ekstrem suhu diprediksi >= 19:00 malam) dan jam lokal belum melampaui `fc_peak_local`!\n"
        f"   - `HIGHEST` exact/bounded BUY YES: Pasca-sunset (tanpa Warm Front Malam) butuh turun >= {rp['yes_post_ss_drop_c']:.1f}°C; pra-sunset (setelah melewati `fc_peak_local`) butuh turun >= {rp['yes_late_aft_drop_c']:.1f}°C, "
        f"tren 3j <= {rp['yes_late_aft_trend_c']:.1f}°C, spread <= {rp['yes_late_aft_spread_c']:.1f}°C, pasar >= ${rp['yes_late_aft_min_ask']:.2f}.\n"
        f"   - `LOWEST` BUY YES: Jendela >= {int(rp['lowest_min_hour']):02d}:00 lokal (tanpa Cold Front Malam), margin di atas minimum subuh >= {rp['lowest_above_c']:.1f}°C, pasar >= ${rp['lowest_min_ask']:.2f}.\n"
        f"   - `BUY NO` non-Math-Lock: wajib jarak margin ke prakiraan multi-model >= {rp['no_margin_c']:.1f}°C.\n"
        "   - LOCK MATEMATIS 99.5%+ (24 jam): `metar_obs_max_rounded > hi` (highest BUY NO) atau `metar_obs_min_rounded < lo` (lowest BUY NO).\n"
        f"4. MULTI-MODEL CONSENSUS (ECMWF + GFS + best_match): VETO jika `model_spread_c > {rp['max_model_spread_c']:.1f}°C`, atau jika ada bias model 2-3°C terhadap observasi METAR aktual!\n"
        f"5. LIKUIDITAS 2 ARAH, MAKER SNIPER 0% FEE & ANTI FAKE-ASK: Untuk non-Lock Matematis, WAJIB `best_bid >= ${rp['min_best_bid']:.2f}` dan `bid_depth_5c_usd >= ${rp['min_bid_depth_5c']:.0f}`! "
        f"Jika meteorologi sangat kuat (>= {min_prob:.1f}%) & sisi Bid sehat tetapi `best_ask` kemahalan ($0.97–$0.99) atau spread lebar (> ${rp['max_bid_ask_spread']:.2f}), "
        "KAMU TETAP BOLEH memasukkannya ke `top_picks` — 8-Gate Firewall otomatis mengubahnya menjadi antrian pasif **Maker Sniper Post-Only (0% fee)** di `best_bid + 1 tick` bila edge EV >= +1.5%!\n"
        f"6. MULTI-BRACKET LADDER & SMART POSITION SIZING (% dari Total Portofolio `${total_portfolio_usd:.2f}`):\n"
        f"   - BATAS PER POSISI: Setiap 1 posisi/bracket WAJIB <= **{pos_cap_pct:.0f}% Total Portofolio (${max_pos_usd:.2f})**! (Math-Lock maks {alloc_math}%, Pasca-Sunset/Malam maks {alloc_post}%, Pra-Sunset maks {alloc_pre}%).\n"
        f"   - MULTI-BRACKET LADDER: Pada 1 kota matang, kamu BOLEH memilih beberapa bracket aman sekaligus (urutkan dari EV tertinggi di `top_picks`!). Firewall membatasi gabungan 1 kota maks {cap_hi_pct}% (malam/Math-Lock) atau {cap_pre_pct}% (pra-sunset).\n"
        f"   - Tambah posisi (`ADD_POSITION`): total modal posisi tsb tetap WAJIB <= {pos_cap_pct:.0f}% Total Portofolio (${max_pos_usd:.2f}).\n\n"
        "Jawab HANYA dalam JSON ketat:\n"
        "{\n"
        '  "summary_id": "ringkasan audit peluang baru & manajemen posisi aktif (sebutkan red-flag awan/angin/tekanan/spread/PnL jika ada, 2-3 kalimat)",\n'
        '  "top_picks": [\n'
        "    {\n"
        '      "rank": 1,\n'
        '      "event_title": "persis seperti di data",\n'
        '      "url": "https://polymarket.com/event/...",\n'
        '      "icao": "SAEZ",\n'
        '      "hours_remaining": 3.2,\n'
        '      "bracket": "31°C",\n'
        '      "action": "BUY YES atau BUY NO",\n'
        '      "win_probability_pct": 99.3,\n'
        '      "vwap_price": 0.96,\n'
        '      "max_limit_price": 0.98,\n'
        f'      "recommended_buy_usd": {max_pos_usd},\n'
        '      "safe_liquidity_usd": 145.6,\n'
        '      "shares_to_buy": 11.0,\n'
        '      "fillable_budget": true,\n'
        '      "est_net_profit_usd": 0.44,\n'
        '      "risk_level": "Sangat Rendah | Rendah",\n'
        '      "reasoning_id": "analisis berbasis rawOb METAR, arah angin/awan/tekanan, 3 model ECMWF/GFS, likuiditas bid/ask & spread, dan alokasi % portofolio",\n'
        '      "caution_id": "risiko sisa"\n'
        "    }\n"
        "  ],\n"
        '  "position_actions": [\n'
        "    {\n"
        '      "asset_id": "persis seperti asset_id di portfolio_live.active_positions",\n'
        '      "title": "persis seperti title posisi",\n'
        '      "outcome": "Yes atau No",\n'
        '      "action": "HOLD | TAKE_PROFIT | STOP_LOSS | ADD_POSITION",\n'
        '      "urgency": "LOW | MEDIUM | HIGH",\n'
        '      "target_price": 0.99,\n'
        '      "sell_pct": 100,\n'
        '      "add_usd": 0,\n'
        '      "win_probability_pct": 99.0,\n'
        '      "reasoning_id": "alasan trader manusia berbasis METAR terbaru, prakiraan sisa jam, harga Bid/Ask, dan PnL saat ini"\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"DATA LIVE ({len(events_for_gemini[:25])} kota matang, {len(active_positions[:15])} posisi aktif):\n"
        f"{json.dumps(compact_payload, ensure_ascii=False)}"
    )

    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
        },
    }
    models_to_try = list(dict.fromkeys([
        model, "gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen", "gemini-3.5-flash-lite"
    ]))
    last_err = ""
    for m_name in models_to_try:
        url = f"{GEMINI_API_BASE}/{m_name}:generateContent"
        try:
            resp = http_json(url, payload=body, timeout=50, extra_headers={"x-goog-api-key": api_key})
            text = resp["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
            parsed["model_used"] = m_name
            parsed["skipped_gemini"] = False
            parsed["smart_trigger_used"] = bool(smart_trigger)
            parsed["risk_profile"] = rp_name
            parsed["max_position_pct"] = pos_cap_pct
            parsed["mature_audited_count"] = len(events_for_gemini[:25])
            parsed["positions_audited_count"] = len(active_positions[:15])
            parsed = validate_and_filter_gemini_picks(
                parsed,
                dataset,
                risk_profile=rp_name,
                portfolio_context=portfolio_context,
                max_position_pct=pos_cap_pct,
            )
            parsed = validate_position_actions(
                parsed,
                portfolio_context,
                dataset,
                risk_profile=rp_name,
                max_position_pct=pos_cap_pct,
            )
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


def refresh_single_icao_metar_summary(
    icao: str,
    target_date: str,
    unit: str = "C",
    utc_offset_sec: int = 0,
) -> Optional[Dict[str, Any]]:
    """
    Tarik METAR terbaru HANYA untuk 1 bandara ICAO (<0.5 detik) untuk Audit Darurat SL Watchdog 30d.
    Mematuhi aturan resolusi resmi Polymarket (SPECI diabaikan, T-group 0.1°C, pembulatan half-up, zona waktu lokal).
    """
    ic = (icao or "").strip().upper()
    if not ic or ic == "-" or not target_date:
        return None
    metar_map = fetch_metar_batch([ic])
    obs_raw = metar_map.get(ic) or []
    if not obs_raw:
        return None

    now_utc = dt.datetime.now(dt.timezone.utc)
    local_tz = dt.timezone(dt.timedelta(seconds=int(utc_offset_sec or 0)))
    local_now = now_utc.astimezone(local_tz)
    u = "F" if str(unit or "C").upper() == "F" else "C"

    day_temps: List[Tuple[str, float, str, bool]] = []
    recent_temps: List[Tuple[dt.datetime, float, bool, str]] = []
    for ob in obs_raw:
        raw_ob_txt = (ob.get("rawOb") or "").strip()
        ob_utc = parse_metar_obs_time_utc(raw_ob_txt, ob.get("reportTime"), ob.get("obsTime"))
        if ob_utc is None:
            continue
        temp_c, has_t = parse_metar_temp_c(raw_ob_txt, ob.get("temp"))
        if temp_c is None:
            continue
        temp_u = c_to_unit(temp_c, u)
        ob_local = ob_utc.astimezone(local_tz)
        recent_temps.append((ob_local, temp_u, has_t, raw_ob_txt))
        if ob_local.strftime("%Y-%m-%d") == target_date:
            day_temps.append((ob_local.strftime("%H:%M"), temp_u, raw_ob_txt, has_t))

    if not recent_temps:
        return None
    recent_temps.sort(key=lambda z: z[0], reverse=True)
    latest_dt = recent_temps[0][0]
    latest_temp = recent_temps[0][1]
    metar_age_min = round((local_now - latest_dt).total_seconds() / 60.0, 1)

    trend_3h = None
    if len(recent_temps) >= 2:
        target_prev_dt = latest_dt - dt.timedelta(hours=3)
        best_prev = None
        best_diff_sec = 1e12
        for ob_t, ob_v, _, _ in recent_temps[1:]:
            elapsed_h = (latest_dt - ob_t).total_seconds() / 3600.0
            if 1.5 <= elapsed_h <= 4.5:
                diff_s = abs((ob_t - target_prev_dt).total_seconds())
                if diff_s < best_diff_sec:
                    best_diff_sec = diff_s
                    best_prev = ob_v
        if best_prev is not None:
            trend_3h = round(latest_temp - best_prev, 1)

    obs_max = max((v for _, v, _, _ in day_temps), default=None)
    obs_min = min((v for _, v, _, _ in day_temps), default=None)
    return {
        "icao": ic,
        "local_now": local_now.strftime("%Y-%m-%d %H:%M"),
        "metar_obs_max": round(obs_max, 1) if obs_max is not None else None,
        "metar_obs_min": round(obs_min, 1) if obs_min is not None else None,
        "metar_obs_max_rounded": polymarket_round_half_up(obs_max) if obs_max is not None else None,
        "metar_obs_min_rounded": polymarket_round_half_up(obs_min) if obs_min is not None else None,
        "latest_temp": round(latest_temp, 1),
        "metar_age_min": metar_age_min,
        "trend_3h": trend_3h,
        "metar_raw_last3": [raw_s[:140] for _, _, _, raw_s in recent_temps[:3] if raw_s],
        "metar_count_today": len(day_temps),
    }


def call_gemini_emergency_sl_audit(
    pos_enriched: Dict[str, Any],
    account_summary: Dict[str, Any],
    model: str = "gemini-4-carbon",
    drop_reason: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Audit DARURAT khusus 1 posisi (Watchdog 30 detik, selesai ~6-12 detik):
    Hanya boleh memutuskan `HOLD` atau `STOP_LOSS` berdasarkan METAR terbaru + prakiraan 3 model
    + orderbook Bid/Ask. Hasil tetap wajib melewati Risk Firewall `validate_position_actions`.
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None

    payload = {
        "alert_trigger": drop_reason or "Penurunan tajam harga best_bid >= 6¢",
        "account_summary": account_summary,
        "target_position": pos_enriched,
    }
    prompt = (
        "Kamu adalah Chief Risk Officer & Meteorological Emergency Auditor untuk Polymarket Weather.\n"
        "WATCHDOG 30 DETIK mendeteksi penurunan tajam `best_bid` pada 1 posisi aktif di bawah ini.\n"
        "Tugasmu CEPAT & OBJEKTIF: periksa `target_position.weather_live` (METAR resmi terbaru, tren 3 jam, "
        "worst-case 3 model ECMWF/GFS, sisa jam, sunset, arah angin/awan/tekanan) vs harga `best_bid` & `avg_price`.\n"
        "Pilih HANYA SALAH SATU keputusan:\n"
        "  - `STOP_LOSS`: HANYA jika ada ANCAMAN METEOROLOGI NYATA (suhu METAR aktual atau 3 model berbalik mengancam bracket!) "
        "DAN posisi sedang rugi (`best_bid < avg_price`) DAN `is_math_lock_won` adalah false.\n"
        "  - `HOLD`: Jika penurunan harga hanya noise / orderbook tipis sementara data METAR & 3 model masih aman, "
        "ATAU posisi sudah `is_math_lock_won: true`.\n"
        "JANGAN pernah menyarankan `TAKE_PROFIT` atau `ADD_POSITION` di audit darurat ini.\n\n"
        "Jawab HANYA dalam JSON ketat:\n"
        "{\n"
        '  "summary_id": "ringkasan 1-2 kalimat keputusan darurat",\n'
        '  "position_actions": [\n'
        "    {\n"
        '      "asset_id": "persis sama dengan target_position.asset_id",\n'
        '      "title": "persis sama dengan target_position.title",\n'
        '      "outcome": "persis sama dengan target_position.outcome",\n'
        '      "action": "HOLD | STOP_LOSS",\n'
        '      "urgency": "HIGH | LOW",\n'
        '      "win_probability_pct": 50.0,\n'
        '      "reasoning_id": "alasan berbasis rawOb METAR terbaru, suhu aktual vs batas bracket, dan sisa jam"\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"DATA DARURAT 1 POSISI:\n{json.dumps(payload, ensure_ascii=False)}"
    )

    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
        },
    }
    models_to_try = list(dict.fromkeys([
        model, "gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen", "gemini-3.5-flash-lite"
    ]))
    last_err = ""
    for m_name in models_to_try:
        url = f"{GEMINI_API_BASE}/{m_name}:generateContent"
        try:
            resp = http_json(url, payload=body, timeout=30, extra_headers={"x-goog-api-key": api_key})
            text = resp["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
            # Paksa hanya HOLD atau STOP_LOSS pada audit darurat ini
            for ra in (parsed.get("position_actions") or []):
                if str(ra.get("action") or "").upper() not in ("HOLD", "STOP_LOSS"):
                    ra["action"] = "HOLD"
            parsed["model_used"] = m_name
            fake_ctx = {
                "total_bankroll_usd": float(account_summary.get("total_equity_usd") or 100.0),
                "active_positions": [pos_enriched],
            }
            parsed = validate_position_actions(parsed, fake_ctx, {"budget_usd": fake_ctx["total_bankroll_usd"]}, min_win_prob_pct=98.5)
            return parsed
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
            if exc.code in (404, 429, 500, 503):
                continue
            break
        except Exception as exc:
            last_err = str(exc)
            continue

    print(f"[warn] Gagal Audit SL Darurat Gemini ({model}): {last_err}", file=sys.stderr)
    return {"error": last_err, "model_used": model}


def print_weather_report(dataset: Dict[str, Any], gemini_res: Optional[Dict[str, Any]]) -> None:
    print("=" * 82)
    print(
        f"POLYMARKET WEATHER BOT (24 JAM · 8-GATE 99% + SIZING) | {dataset['scanned_at_utc']} | {dataset['scan_seconds']}s | "
        f"Event: {dataset['events_analyzed']} (Matang: {dataset.get('mature_events_count', 0)})"
    )
    print("=" * 82)

    if gemini_res and not gemini_res.get("error"):
        print(f"\n>>> HASIL ANALISA GEMINI AI ({gemini_res.get('model_used')}) + 8-GATE FIREWALL <<<")
        print("Ringkasan:", gemini_res.get("summary_id", ""))
        picks = gemini_res.get("top_picks") or []
        if not picks:
            print("  [TAHAN MODAL] 0 rekomendasi lolos standar ketat >= 98.5% + likuiditas 2 arah + EV positif.")
        for i, p in enumerate(picks, 1):
            rec_usd = p.get("recommended_buy_usd", 0.0)
            lim_p = p.get("max_limit_price", p.get("vwap_price"))
            safe_liq = p.get("safe_liquidity_usd", "-")
            print(
                f"\n  #{p.get('rank', i)} [{p.get('action')} · {p.get('lock_verified', 'VERIFIED')}] {p.get('event_title')} — '{p.get('bracket')}' ({p.get('icao')}, sisa {p.get('hours_remaining')}j)\n"
                f"     Win Prob   : {p.get('win_probability_pct')}% (Breakeven+Fee: {p.get('breakeven_prob_pct')}%, EV: {p.get('ev_usd'):+.2f} USD / {p.get('ev_pct'):+.2f}%)\n"
                f"     Alokasi    : ${rec_usd} ({p.get('alloc_pct_actual')}% dari total modal ${dataset['budget_usd']:.0f}, maks {int(p.get('alloc_pct_cap', 25))}%) | Limit <= ${lim_p} ({p.get('shares_to_buy')} sh)\n"
                f"     Likuiditas : Ask Aman ${safe_liq} | Bid 5¢ ${p.get('bid_depth_5c_usd', '-')} | Spread ${p.get('bid_ask_spread', '-')}\n"
                f"     Profit     : +${p.get('est_net_profit_usd')} (berdasar nominal alokasi) | Risiko: {p.get('risk_level')}\n"
                f"     Alasan     : {p.get('reasoning_id')}\n"
                f"     Waspada    : {p.get('caution_id')}\n"
                f"     Link       : {p.get('url')}"
            )
        rej = gemini_res.get("rejected_picks") or []
        if rej:
            print(f"\n  [8-Gate Firewall Menolak {len(rej)} Kandidat Berisiko]:")
            for r in rej:
                print(f"    - TOLAK [{r.get('action')}] {r.get('event_title')} '{r.get('bracket')}': {r.get('reject_reason')}")
    elif gemini_res and gemini_res.get("error"):
        print(f"\n[Error Gemini API] {gemini_res.get('error')}")
    else:
        print("\n[Info] GEMINI_API_KEY belum diatur di .env — menampilkan hasil Detektor Meteorologi + METAR Resmi:")

    print(f"\n>>> DETEKTOR LOCK-IN KETAT (>= 98.5% + SIZING + LIKUIDITAS 2 ARAH · Total Modal ${dataset['budget_usd']:.0f}) <<<")
    if not dataset["high_prob_bets"]:
        print("  Belum ditemukan bet lock-in dengan margin fisika 99%, likuiditas 2 arah sehat & EV positif saat ini.")
        return

    for i, b in enumerate(dataset["high_prob_bets"][:10], 1):
        s = b["sim_100"]
        print(
            f"\n#{i} [{b['side']} · {b['lock_type']}] {b['event_title']} — Bracket: '{b['bracket']}' ({b['icao']})\n"
            f"   Waktu Lokal : {b['local_now']} (sunset {b.get('sunset_local') or '-'}, sisa {b['hours_remaining']} jam)\n"
            f"   Data Cuaca  : METAR={b['metar_obs_max']}°{b['unit']} (bulat {b['metar_obs_max_rounded']}°{b['unit']}) | "
            f"Terbaru={b['latest_temp']}°{b['unit']} | Worst-Case 3 Model={b['fc_rem_max']}°{b['unit']} (Spread {b['model_spread_c']}°C)\n"
            f"   Peluang/EV  : Est. Menang {b['est_win_prob_pct']}% vs Breakeven+Fee {b['breakeven_prob_pct']}% (Edge {b['edge_pct']:+.1f}%, EV {b['ev_usd']:+.2f} USD)\n"
            f"   Order Aman  : Beli ${s['safe_buy_usd']} ({b.get('alloc_pct_actual')}% modal, maks {int(b.get('alloc_pct_cap', 25))}%) @ Limit <= ${s['safe_limit_price']} "
            f"(Spread ${b.get('bid_ask_spread')}, Bid5¢ ${b.get('bid_depth_5c_usd')}) -> PROFIT BERSIH: +${s['safe_net_profit_usd']:.2f} (+{s['safe_roi_pct']}%)\n"
            f"   Alasan      : {b['reason']}\n"
            f"   Link        : {b['url']}"
        )


def main() -> None:
    load_dotenv_simple(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

    parser = argparse.ArgumentParser(description="Polymarket 24h Weather Bot + Gemini 4 Carbon 8-Gate 99% Analyzer")
    parser.add_argument("--max-events", type=int, default=35, help="Jumlah event cuaca teraktif (default: 35)")
    parser.add_argument("--capital", type=float, default=100.0, help="Total modal bankroll USD (default: 100)")
    parser.add_argument("--gemini-model", type=str, default="gemini-4-carbon", help="Model Gemini API (default: gemini-4-carbon)")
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
            # Bersihkan internal _* sebelum tulis JSON
            clean_ds = dict(dataset)
            clean_ds["events"] = [_strip_internal_event_fields(e) for e in dataset.get("events", [])]
            with open(args.json_out, "w", encoding="utf-8") as f:
                json.dump(clean_ds, f, indent=2, ensure_ascii=False)

        if not args.watch:
            break
        time.sleep(max(30, args.interval))


if __name__ == "__main__":
    main()
