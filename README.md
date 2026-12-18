# Polymarket Overnight Auto-Trader & Arbitrage Scanner

Dua alat siap pakai untuk Polymarket berbasis data **real-time** Gamma API & CLOB Orderbook API:

1. **`overnight_bot.py`** — **Auto-Trader Strategi Jam Tidur AS (00:00–06:00 EST = 12:00–18:00 WIB)**
   - Strategi: **Overnight Passive Maker Spread Capture (0% Maker Fee + peluang Liquidity Rewards)**.
   - Otomatis mencari market tenang non-kripto dengan *spread* melebar (`>= 2¢`), memasang **Limit BUY (`post_only=True`, 0% fee)** di antrian terdepan, lalu begitu terisi otomatis memasang **Limit SELL** di sisi berlawanan.
   - 6 lapis pengaman: Default `--mode paper`, `--confirm-live` wajib untuk uang asli, *Hard Budget Cap*, *Max Per-Market*, *Daily Stop-Loss* (`cancel_all`), *Volatility/News Circuit Breaker*, dan *Auto-Cancel* sebelum pasar AS buka.
2. **`scanner.py`** — **Scanner & Planner Arbitrase Murni** (NegRisk Bundle, Binary YES+NO, Ladder Logika) dengan simulasi *orderbook* level-per-level untuk modal \$100.

---

## Panduan Menjalankan Auto-Trader (`overnight_bot.py`)

### Langkah 1: Uji Coba Aman dengan Orderbook Live (`--mode paper`)
Tidak butuh *private key* dan tidak menggerakkan uang asli:
```bash
# Test 1 siklus sekarang juga (mengabaikan filter jam tidur AS)
python3 overnight_bot.py --mode paper --once --ignore-window --budget 100 --max-per-market 25

# Jalankan terus-menerus khusus jam tidur AS (12:00–18:00 WIB / 00:00–06:00 EST)
python3 overnight_bot.py --mode paper --budget 100 --max-per-market 25 --interval 15
```

### Langkah 2: Persiapan Mode Auto-Eksekusi Uang Asli (`--mode live`)
1. Instal SDK resmi Polymarket CLOB:
   ```bash
   pip install -r requirements.txt
   ```
2. Salin `.env.example` menjadi `.env`, lalu isi `POLY_PRIVATE_KEY` (dan `POLY_FUNDER_ADDRESS` + `POLY_SIGNATURE_TYPE` jika memakai proxy wallet). **Jangan pernah membagikan file `.env` ke siapa pun.**
3. Pastikan wallet Polygon Anda memiliki saldo **USDC.e** dan telah melakukan *token approval* USDC + Conditional Tokens di Polymarket (otomatis beres jika Anda pernah melakukan minimal 1 transaksi di web Polymarket).
4. Mulai dengan modal kecil dulu untuk verifikasi:
   ```bash
   python3 overnight_bot.py --mode live --confirm-live --budget 100 --max-per-market 25 --min-spread 0.02 --max-daily-loss 5
   ```
5. Tekan `Ctrl+C` kapan saja — bot akan otomatis membatalkan seluruh *open buy order* (`cancel_all`) sebelum berhenti.

---

## Panduan Bot #2: Weather 24-Jam + Analisa Gemini (`weather_gemini_bot.py`)

Bot ini memantau seluruh *weather predictions* Polymarket yang berakhir dalam 24 jam, menarik **METAR resmi bandara** (`aviationweather.gov` — sumber resolusi langsung Polymarket), prakiraan per jam **Open-Meteo**, dan *orderbook* CLOB *live*, lalu mengirim seluruh paket data ke **Gemini API** untuk mencari bet dengan probabilitas kemenangan mendekati 100%.

### Menjalankan Scan Cuaca Sekali (Live)
```bash
python3 weather_gemini_bot.py --max-events 40 --capital 100
```

### Mengaktifkan Analisa Gemini API Otomatis
Tambahkan `GEMINI_API_KEY` (dari Google AI Studio) ke file `.env` lokal Anda, lalu jalankan:
```bash
python3 weather_gemini_bot.py --max-events 40 --capital 100 --gemini-model gemini-2.5-flash --watch --interval 120
```
