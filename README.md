# AI Trader deneme

3 aylık, müdahalesiz, **sanal** yapay zekâ trading deneyi (7 Aralık 2026 – 7 Mart 2027).
Üç portföy, her biri 500 $: **BIST**, **ABD**, **Kripto**. Gerçek emir yok.

- `engine.py` — GitHub Actions'ta çalışır: fiyatları çeker, emirleri sanal olarak doldurur, portföyleri değerler.
- `AGENT.md` — her sabah çalışan Claude görevinin talimatları (karar + rapor).
- `orders/` — Claude'un günlük kararları ve gerekçeleri.
- `reports/` — sabah raporları.
- `state/summary.json`, `state/history.csv` — güncel durum ve değer geçmişi.

Kurallar: kaldıraç/açığa satış yok, tek varlık ≤ %20 (istisna: SPY/QQQ/DIA/IWM ≤ %50, BTC ≤ %40), portföy başına günde ≤ 3 emir,
komisyon BIST %0,2 / ABD %0 / kripto %0,1. Kıyaslar: BIST 100, SPY, BTC al-tut.
