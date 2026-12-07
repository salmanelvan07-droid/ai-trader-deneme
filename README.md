# AI Trader deneme

3 aylık, müdahalesiz, **sanal** yapay zekâ trading deneyi (7 Aralık 2026 – 7 Mart 2027).
Üç portföy, her biri 500 $: **BIST**, **ABD**, **Kripto**. Gerçek emir yok.

- `engine.py` — GitHub Actions'ta çalışır: fiyatları çeker, emirleri sanal olarak doldurur, portföyleri değerler.
- `AGENT.md` — her sabah çalışan Claude görevinin talimatları (karar + rapor).
- `orders/` — Claude'un günlük kararları ve gerekçeleri.
- `reports/` — sabah raporları.
- `state/summary.json`, `state/history.csv` — güncel durum ve değer geçmişi.

Kurallar: kaldıraç/açığa satış yok, ağırlık sınırlarını yapay zekâ kendi belirler (şu an: tekil varlık ≤ %25; SPY/DIA ≤ %100, QQQ/IWM ≤ %60, BTC ≤ %60, ETH ≤ %30), portföy başına günde ≤ 3 emir,
komisyon BIST %0,2 / ABD %0 / kripto %0,1. Kıyaslar: BIST 100, SPY, BTC al-tut.
