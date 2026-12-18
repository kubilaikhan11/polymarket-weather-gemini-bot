# AGENTS.md — Konteks & Panduan Proyek Polymarket Bots

File ini otomatis dibaca oleh AI coding agent (Antigravity, Gemini, Cursor, Codex, dll.) agar setiap sesi lanjutan langsung memahami arsitektur, keputusan desain, preferensi pengguna, dan jebakan teknis API tanpa mengulang diskusi dari awal.

---

## 1. Preferensi Pengguna & Prinsip Utama
- **Bahasa:** Gunakan **Bahasa Indonesia** yang ringkas, jelas, dan jujur soal risiko (hindari istilah hype atau "arbitrase semu").
- **Zona Waktu Pengguna:** Indonesia (**WIB / UTC+7**). Jam tidur masyarakat AS Timur (**00:00–06:00 EST**) = **12:00–18:00 WIB**.
- **Target Modal Utama:** Sekitar **\$100 USD** (dapat diubah via parameter).
  - Setiap rekomendasi beli **WAJIB** mengecek kedalaman *orderbook* CLOB level-per-level (*walking the book*), *slippage*, potongan *taker fee* 2026, serta menyarankan **nominal beli aman (`recommended_buy_usd`)** dan **batas harga Limit Order (`max_limit_price`)**.
  - **Aturan Kritis Likuiditas:** Jika di harga wajar (maks +2¢ dari *Best Ask*) hanya tersedia \$5 sementara level berikutnya loncat ke \$0,985, **jangan pernah menyarankan beli \$100** — sarankan beli maks \$5 dengan Limit Order!
- **Keamanan Kredensial:**
  - **JANGAN PERNAH** menyimpan atau meng-commit `.env`, `GEMINI_API_KEY`, atau `POLY_PRIVATE_KEY` ke Git/GitHub.
  - Semua bot auto-eksekusi **WAJIB default ke `--mode paper`**. Eksekusi uang asli wajib flag ganda `--mode live --confirm-live`.
- **Target Deployment:** Pengguna menghindari deposit billing GCP (Rp 500rb). Prioritaskan deploy gratis tanpa kartu kredit di **Render.com** (via `render.yaml` + `Dockerfile`) atau dijalankan lokal.

---

## 2. Peta File & Arsitektur Proyek

| File | Fungsi Utama |
| :--- | :--- |
| `weather_gemini_bot.py` | **Bot #2 (Fokus Utama):** Memindai seluruh market `tag_slug=weather` yang berakhir `<24 jam`, menarik METAR resmi (`aviationweather.gov`), prakiraan per jam Open-Meteo (suhu, *sunset*, awan, angin, kelembapan), *orderbook* CLOB live + *Slippage Guard*, lalu mengirim seluruh data ke **Gemini API** untuk saran pembelian detail peluang menang mendekati 100%. |
| `weather_webapp.py` | Web server produksi siap Render / Cloud Run (Python 3 stdlib, tanpa dependensi eksternal, port `8080`, endpoint `/`, `/api/analyze`, `/healthz`, cache 60 detik). |
| `webapp_ui.html` | Antarmuka web dinamis untuk `weather_webapp.py` (tombol *Scan Live + Analisa Gemini*, pengatur modal, jumlah kota, pilihan model, peringatan merah otomatis jika buku tipis). |
| `overnight_bot.py` | **Bot #1:** Auto-trader strategi **Overnight Passive Maker Spread Capture (0% Maker Fee)** di jam tidur AS (`12:00–18:00 WIB`), terintegrasi dengan SDK resmi `py-clob-client` (`post_only=True`, EIP-712 signing) + 6 pengaman risiko (budget cap, maks \$25/market, stop-loss -\$5, *volatility circuit breaker* 4¢, *pre-wake cancel*, default `--mode paper`). |
| `scanner.py` | Scanner arbitrase murni intra-Polymarket (Binary YES+NO, NegRisk Multi-Outcome, Logical Ladder) dengan simulasi *orderbook* level-per-level \$100. |
| `server.py` | API server lokal ringan untuk `scanner.py` (`/api/scan`). |
| `Dockerfile` & `.dockerignore` | Container `python:3.12-slim` siap Render / Cloud Run (`weather_webapp.py`). |
| `render.yaml` | Konfigurasi deploy gratis 1-klik di Render.com (`GEMINI_API_KEY` diisi di dashboard Render). |
| `deploy_gcp.sh` | Script alternatif deploy ke Google Cloud Run (`asia-southeast2`) jika suatu saat billing GCP diaktifkan. |
| `.env.example` & `.gitignore` | Template environment variable dan pelindung agar `.env` & `*.json` tidak pernah ikut ter-commit. |

---

## 3. Fakta & Jebakan Teknis API (Jangan Diulang!)

1. **Polymarket CLOB `/books` Sorting Gotcha:**
   - Response `bids` datang dalam urutan **ascending** (best bid di indeks terakhir) dan `asks` dalam urutan **descending** (best ask di indeks terakhir). **Selalu sort manual** (`bids` descending, `asks` ascending) sebelum menghitung VWAP.
2. **Polymarket 2026 Dynamic Fee (`feeSchedule`):**
   - Polymarket bukan lagi 0% fee untuk semua market. Hitung *taker fee* dari field `feeSchedule` resmi tiap market: `rate * (p * (1 - p)) ** exponent`.
   - **Maker order (`post_only=True`)** selalu **0% fee** (+ peluang *maker rebate* & *Liquidity Rewards*).
3. **Aturan Resolusi Weather Polymarket (Diverifikasi Langsung):**
   - Sumber resmi tercantum langsung di field `resolutionSource` event: `https://aviationweather.gov/api/data/metar?ids=<ICAO>...`.
   - Hanya **routine METAR** yang dihitung; baris diawali **`SPECI` diabaikan**.
   - Jika ada grup remark **`T0xxx`/`T1xxx`** (persepuluh °C), itu mengalahkan suhu integer body `TT/DD`.
   - Pembulatan resmi adalah **half-up**: `math.floor(x + 0.5)` (`16.5 -> 17`, `-8.5 -> -8`).
   - Timestamp observasi wajib dikonversi ke **zona waktu lokal stasiun** (ambil `utc_offset_seconds` dari Open-Meteo).
4. **Performa Jaringan (IPv4, Gzip, Batching):**
   - Paksa IPv4 (`socket.AF_INET`) agar tidak terkena timeout IPv6 di container Linux.
   - Kirim `User-Agent` browser standar & `Accept-Encoding: gzip` ke Gamma/CLOB agar tidak di-*throttle* Cloudflare.
   - Gabungkan permintaan Open-Meteo ke dalam **batch per 20 koordinat** dalam 1 URL GET (memanggil 40 thread paralel ke Open-Meteo akan di-*throttle*).
5. **Gemini API Google AI Studio (2026):**
   - Kunci AI Studio baru bisa berawalan **`AQ.`** dan valid di `https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent` via header `x-goog-api-key` (**jangan** di-redirect paksa ke Vertex AI hanya karena prefix `AQ.`).
   - Model `gemini-2.5-flash` sudah tidak dibuka untuk kunci baru (`HTTP 404`). Gunakan **`gemini-3-flash-preview`** dengan rantai *fallback* otomatis ke `gemini-flash-lite-latest`, `gemini-3.1-flash-lite`, dan `gemini-3.5-flash-lite` pada error `404/429/500/503` atau timeout.

---

## 4. Perintah Cepat untuk Uji & Menjalankan

```bash
# Bot #2 — Scan cuaca 24 jam + Analisa Gemini (CLI)
python3 weather_gemini_bot.py --max-events 35 --capital 100

# Bot #2 — Jalankan Web App Dinamis secara lokal (http://localhost:8080)
python3 weather_webapp.py

# Bot #1 — Uji aman Overnight Maker Spread Capture (--mode paper)
python3 overnight_bot.py --mode paper --budget 100 --max-per-market 25

# Scanner Arbitrase Murni ($100 orderbook walk)
python3 scanner.py --events 220 --capital 100
```

---

## 5. Status Terakhir & Ide Pengembangan Selanjutnya (Backlog)
- **Status Git:** Seluruh kode bersih (0 secret) sudah ter-commit di branch `main` lokal; menunggu push ke repo GitHub `kubilaikhan11/polymarket-weather-gemini-bot`.
- **Rencana Pengembangan Berikutnya (opsional saat pengguna meminta):**
  1. Integrasi `--auto-exec` (mode `paper`/`live` via `py-clob-client`) langsung ke `weather_gemini_bot.py` dengan ambang batas ketat (`win_probability_pct >= 98%` + `Limit Order <= max_limit_price`).
  2. Auto *cut-loss* per posisi di `overnight_bot.py` untuk mengendalikan *inventory risk*.
  3. Notifikasi otomatis ke Telegram Bot / Discord Webhook saat ditemukan peluang `>= 98%` atau saat order terisi.
  4. Perbandingan lintas platform (Polymarket vs Kalshi) untuk arbitrase event jangka pendek.
