"""AI Trader deneme — virtual portfolio engine.

Runs in GitHub Actions. Each run:
  1. fetches prices (Yahoo Finance for BIST/US, Binance public data for crypto)
  2. ingests new order files written by the morning Claude run (orders/*.json)
  3. fills pending orders virtually (stocks: next session open, crypto: current price)
  4. values the three portfolios and their buy-and-hold benchmarks
  5. writes data/market.json, state/state.json, state/summary.json, state/history.csv

Set AITRADER_FAKE=1 to run on synthetic prices (offline testing).
"""
from __future__ import annotations

import csv
import glob
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))


def max_weight(pkey, sym):
    """Tek varlık sınırı; geniş endeks ETF'leri ve BTC için config'te istisna olabilir."""
    return CFG.get("max_weight_overrides", {}).get(pkey, {}).get(sym, CFG["max_weight"])


STATE_PATH = os.path.join(ROOT, "state", "state.json")
SUMMARY_PATH = os.path.join(ROOT, "state", "summary.json")
HISTORY_PATH = os.path.join(ROOT, "state", "history.csv")
MARKET_PATH = os.path.join(ROOT, "data", "market.json")
FAKE = os.environ.get("AITRADER_FAKE") == "1"


def now_utc() -> datetime:
    if os.environ.get("AITRADER_NOW"):
        return parse_iso(os.environ["AITRADER_NOW"])
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)  # saat dilimi yoksa UTC kabul et


# ---------------------------------------------------------------- data

def _yahoo_bars(tickers: list[str]) -> dict[str, pd.DataFrame]:
    import yfinance as yf

    out: dict[str, pd.DataFrame] = {}
    pending = list(tickers)
    for attempt in range(3):
        if not pending:
            break
        try:
            df = yf.download(pending, period="1y", interval="1d", group_by="ticker",
                             auto_adjust=False, threads=True, progress=False)
        except Exception as e:  # noqa: BLE001
            print(f"yfinance batch error (attempt {attempt + 1}): {e}", file=sys.stderr)
            time.sleep(10 * (attempt + 1))
            continue
        still = []
        for t in pending:
            try:
                sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
                sub = sub[["Open", "Close", "Volume"]].dropna(subset=["Open", "Close"])
                if len(sub):
                    sub.index = pd.to_datetime(sub.index).tz_localize(None).normalize()
                    out[t] = sub
                else:
                    still.append(t)
            except Exception:  # noqa: BLE001
                still.append(t)
        pending = still
        if pending:
            time.sleep(10 * (attempt + 1))
    if pending:
        print(f"WARNING: no Yahoo data for {pending}", file=sys.stderr)
    return out


def _binance_get(path: str, params: dict):
    import requests

    for base in ("https://data-api.binance.vision", "https://api.binance.com"):
        try:
            r = requests.get(base + path, params=params, timeout=20)
            if r.status_code == 200:
                return r.json()
        except Exception:  # noqa: BLE001
            pass
    return None


def _crypto_data(coins: list[str]) -> tuple[dict[str, pd.DataFrame], dict[str, float]]:
    bars, spot = {}, {}
    yahoo_fallback = []
    for c in coins:
        kl = _binance_get("/api/v3/klines", {"symbol": f"{c}USDT", "interval": "1d", "limit": 365})
        px = _binance_get("/api/v3/ticker/price", {"symbol": f"{c}USDT"})
        if kl and px:
            df = pd.DataFrame(kl).iloc[:, [0, 1, 4, 5]]
            df.columns = ["t", "Open", "Close", "Volume"]
            df.index = pd.to_datetime(df["t"], unit="ms").dt.normalize()
            bars[c] = df[["Open", "Close", "Volume"]].astype(float)
            spot[c] = float(px["price"])
        else:
            yahoo_fallback.append(c)
    if yahoo_fallback:
        yb = _yahoo_bars([f"{c}-USD" for c in yahoo_fallback])
        for c in yahoo_fallback:
            if f"{c}-USD" in yb:
                bars[c] = yb[f"{c}-USD"]
                spot[c] = float(bars[c]["Close"].iloc[-1])
    return bars, spot


def _fake_data(stock_tickers: list[str], coins: list[str]):
    import numpy as np

    end = pd.Timestamp(now_utc().date())
    rng = np.random.default_rng(end.toordinal())
    def series(seed_price, idx):
        r = rng.normal(0.0005, 0.02, len(idx))
        close = seed_price * np.exp(np.cumsum(r))
        open_ = close * (1 + rng.normal(0, 0.005, len(idx)))
        return pd.DataFrame({"Open": open_, "Close": close, "Volume": rng.integers(1e5, 1e6, len(idx))}, index=idx)
    bdays = pd.bdate_range(end - pd.Timedelta(days=365), end)
    days = pd.date_range(end - pd.Timedelta(days=365), end)
    yb = {}
    for t in stock_tickers:
        base = 43.0 if t == "TRY=X" else (10000.0 if t == "XU100.IS" else (100.0 if t.endswith(".IS") else 200.0))
        yb[t] = series(base, bdays)
    cb, spot = {}, {}
    for c in coins:
        cb[c] = series(90000.0 if c == "BTC" else 50.0, days)
        spot[c] = float(cb[c]["Close"].iloc[-1])
    return yb, cb, spot


def load_market() -> dict:
    pf = CFG["portfolios"]
    stock_tickers = {CFG["fx_symbol"]}
    for key in ("bist", "us"):
        p = pf[key]
        stock_tickers.update(s + p["suffix"] for s in p["universe"])
        stock_tickers.add(p["benchmark"])
    coins = list(pf["crypto"]["universe"])
    if FAKE:
        yb, cb, spot = _fake_data(sorted(stock_tickers), coins)
    else:
        yb = _yahoo_bars(sorted(stock_tickers))
        cb, spot = _crypto_data(coins)
    return {"yahoo": yb, "crypto": cb, "spot": spot}


def bars_for(market: dict, pkey: str, sym: str) -> pd.DataFrame | None:
    p = CFG["portfolios"][pkey]
    if p["kind"] == "crypto":
        return market["crypto"].get(sym)
    return market["yahoo"].get(sym + p["suffix"])


def last_price(market: dict, pkey: str, sym: str) -> float | None:
    if CFG["portfolios"][pkey]["kind"] == "crypto":
        return market["spot"].get(sym)
    b = bars_for(market, pkey, sym)
    return float(b["Close"].iloc[-1]) if b is not None and len(b) else None


def fx_try() -> float:
    b = MARKET["yahoo"].get(CFG["fx_symbol"])
    return float(b["Close"].iloc[-1])


def to_usd(pkey: str, amount: float) -> float:
    return amount / fx_try() if CFG["portfolios"][pkey]["currency"] == "TRY" else amount


def indicators(df: pd.DataFrame, last: float | None = None) -> dict:
    c = df["Close"].astype(float)
    if last is not None:
        c = c.copy()
        c.iloc[-1] = last
    def chg(n):
        return round((c.iloc[-1] / c.iloc[-1 - n] - 1) * 100, 2) if len(c) > n else None
    delta = c.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rsi = 100 - 100 / (1 + gain / loss.replace(0, math.nan))
    vol = df["Volume"].astype(float)
    if last is not None and len(vol) > 21:
        vol = vol.iloc[:-1]  # kripto: bugünkü gün henüz bitmedi; hacim oranı tamamlanmış son günden
    def r(x):
        return None if x is None or (isinstance(x, float) and math.isnan(x)) else round(float(x), 4)
    return {
        "last": r(c.iloc[-1]),
        "last_bar_date": str(df.index[-1].date()),
        "chg_1d_pct": chg(1), "chg_5d_pct": chg(5), "chg_20d_pct": chg(20), "chg_60d_pct": chg(60),
        "sma20": r(c.rolling(20).mean().iloc[-1]), "sma50": r(c.rolling(50).mean().iloc[-1]),
        "rsi14": r(rsi.iloc[-1]),
        "high_52w": r(c.tail(252).max()), "low_52w": r(c.tail(252).min()),
        "vol_vs_20d_avg": r(vol.iloc[-1] / vol.tail(20).mean()) if vol.tail(20).mean() else None,
    }


# ---------------------------------------------------------------- state

def load_state() -> dict | None:
    if os.path.exists(STATE_PATH):
        return json.load(open(STATE_PATH, encoding="utf-8"))
    return None


def save_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def bench_price(pkey: str) -> float | None:
    p = CFG["portfolios"][pkey]
    if p["kind"] == "crypto":
        return MARKET["spot"].get(p["benchmark"])
    b = MARKET["yahoo"].get(p["benchmark"])
    if b is None:
        return None
    px = float(b["Close"].iloc[-1])
    return px / fx_try() if p["currency"] == "TRY" else px  # benchmark tracked in USD


def bench_price_at(pkey: str, when: datetime) -> float | None:
    """Kıyasın belirli bir andaki (o güne kadarki son kapanış) USD fiyatı."""
    p = CFG["portfolios"][pkey]
    b = MARKET["crypto"].get(p["benchmark"]) if p["kind"] == "crypto" else MARKET["yahoo"].get(p["benchmark"])
    if b is None or not len(b):
        return None
    d = pd.Timestamp(when.date())
    sub = b[b.index <= d]
    if not len(sub):
        return None
    px = float(sub["Close"].iloc[-1])
    if p["currency"] == "TRY":
        fx = MARKET["yahoo"].get(CFG["fx_symbol"])
        fxs = fx[fx.index <= d] if fx is not None else None
        if fxs is None or not len(fxs):
            return None
        px /= float(fxs["Close"].iloc[-1])
    return px


def p_start(pkey: str) -> datetime:
    return parse_iso(CFG["portfolios"][pkey].get("start_utc", CFG["start_utc"]))


def start_due_portfolios(st: dict, now: datetime) -> None:
    cap = CFG["start_capital_usd"]
    for pkey, p in CFG["portfolios"].items():
        if pkey in st["portfolios"] or now < p_start(pkey):
            continue
        cash = cap * fx_try() if p["currency"] == "TRY" else cap
        st["portfolios"][pkey] = {
            "start_utc": iso(now), "cash": round(cash, 2), "positions": {}, "pending": [], "trades": [],
            "benchmark_start_usd": bench_price(pkey),
        }
        print(f"{p['name']} portföyü başlatıldı.")


# ---------------------------------------------------------------- orders

def _num(x, name: str) -> float:
    try:
        v = float(str(x).replace("%", "").replace(",", ".").strip())
    except (TypeError, ValueError):
        raise ValueError(f"{name} sayı olmalı")
    if not math.isfinite(v):
        raise ValueError(f"{name} geçersiz")
    return v


def clean_order(o) -> dict:
    """Emri doğrula ve normalize et; hatalıysa ValueError (motor asla çökmesin)."""
    if not isinstance(o, dict):
        raise ValueError("emir bir nesne olmalı")
    o = dict(o)
    side = str(o.get("side", "")).lower().strip()
    if side not in ("buy", "sell", "stop"):
        raise ValueError("side buy/sell/stop olmalı")
    o["side"] = side
    o["symbol"] = str(o.get("symbol", "")).upper().strip()
    if side == "buy":
        o["amount_pct"] = min(_num(o.get("amount_pct"), "amount_pct"), 100)
        if o["amount_pct"] <= 0:
            raise ValueError("amount_pct 0'dan büyük olmalı")
        if o.get("stop_pct") is not None:
            o["stop_pct"] = min(max(_num(o["stop_pct"], "stop_pct"), 1), 50)
    elif side == "sell":
        q = o.get("qty_pct")
        o["qty_pct"] = 100.0 if q is None else min(_num(q, "qty_pct"), 100)
        if o["qty_pct"] <= 0:
            raise ValueError("qty_pct 0'dan büyük olmalı")
    else:
        o["stop_pct"] = min(max(_num(o.get("stop_pct"), "stop_pct"), 1), 50)
    return o


def ingest_orders(st: dict, now: datetime) -> None:
    counts = st.setdefault("daily_counts", {})
    lim = CFG["max_orders_per_day"]
    for path in sorted(glob.glob(os.path.join(ROOT, "orders", "*.json"))):
        name = os.path.basename(path)
        if name in st["ingested_files"]:
            continue
        st["ingested_files"].append(name)
        try:
            doc = json.load(open(path, encoding="utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("dosya bir JSON nesnesi olmalı")
        except Exception as e:  # noqa: BLE001
            print(f"bad order file {name}: {e}", file=sys.stderr)
            continue
        # Dolum zamanı AI'ın yazdığı saate değil, motorun dosyayı gördüğü ana bağlı (geriye tarihleme yok).
        try:
            created_dt = min(max(parse_iso(doc.get("created_utc")), now - timedelta(hours=6)), now)
        except Exception:  # noqa: BLE001
            created_dt = now
        created = iso(created_dt)
        day = name[:10]
        blocks = doc.get("portfolios") if isinstance(doc.get("portfolios"), dict) else {}
        for pkey, block in blocks.items():
            if pkey not in st["portfolios"]:
                print(f"{name}: {pkey} portföyü başlamamış, emirler atlandı", file=sys.stderr)
                continue
            orders = block.get("orders") if isinstance(block, dict) else None
            for i, raw in enumerate(orders if isinstance(orders, list) else []):
                base = {"id": f"{name[:-5]}-{pkey}-{i + 1}", "created_utc": created}
                try:
                    o = clean_order(raw)
                except ValueError as err:
                    o = dict(raw) if isinstance(raw, dict) else {"raw": raw}
                    o.update(base, status="rejected", note=f"geçersiz emir: {err}")
                    st["portfolios"][pkey]["trades"].append(o)
                    continue
                o.update(base, status="pending")
                if o["side"] in ("buy", "sell"):
                    key = f"{pkey}:{day}"
                    if counts.get(key, 0) >= lim:
                        o.update({"status": "rejected", "note": f"günlük işlem limiti ({lim}) aşıldı"})
                        st["portfolios"][pkey]["trades"].append(o)
                        continue
                    counts[key] = counts.get(key, 0) + 1
                st["portfolios"][pkey]["pending"].append(o)


def fill_price(pkey: str, order: dict, now: datetime) -> tuple[float, str] | None:
    p = CFG["portfolios"][pkey]
    sym = order["symbol"].upper()
    created = parse_iso(order["created_utc"])
    if p["kind"] == "crypto":
        px = MARKET["spot"].get(sym)
        return (px, iso(now)) if px else None
    b = bars_for(MARKET, pkey, sym)
    if b is None:
        return None
    tz = ZoneInfo(p["tz"])
    hh, mm = map(int, p["open_time"].split(":"))
    for d, row in b.iterrows():
        open_dt = datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
        if open_dt > created and open_dt <= now:
            return float(row["Open"]), iso(open_dt)
    return None


def position_price(pkey: str, pf: dict, sym: str) -> float | None:
    """Güncel fiyat; veri gelmezse son bilinen fiyat (değer bir anda düşmüş görünmesin)."""
    px = last_price(MARKET, pkey, sym)
    if px:
        pf.setdefault("last_px", {})[sym] = px
        return px
    return pf.get("last_px", {}).get(sym)


def portfolio_value_local(pkey: str, pf: dict) -> float:
    v = pf["cash"]
    for sym, qty in pf["positions"].items():
        px = position_price(pkey, pf, sym)
        if px:
            v += qty * px
    return v


def default_stop(pkey: str) -> float:
    return CFG["default_stop_pct"][CFG["portfolios"][pkey]["kind"]]


def ensure_meta(pkey: str, pf: dict) -> None:
    """avg cost + stop level per open position (rebuilt from trades for older state)."""
    if "meta" in pf:
        return
    meta: dict = {}
    for t in pf["trades"]:
        if t.get("status") != "filled":
            continue
        m = meta.setdefault(t["symbol"], {"qty": 0.0, "avg_cost": 0.0, "stop_pct": default_stop(pkey)})
        if t["side"] == "buy":
            m["avg_cost"] = (m["avg_cost"] * m["qty"] + t["price"] * t["qty"]) / (m["qty"] + t["qty"])
            m["qty"] += t["qty"]
            if t.get("stop_pct"):
                m["stop_pct"] = float(t["stop_pct"])
        elif t["side"] == "sell":
            m["qty"] -= t["qty"]
    pf["meta"] = {k: {"avg_cost": round(v["avg_cost"], 6), "stop_pct": v["stop_pct"]}
                  for k, v in meta.items() if k in pf["positions"]}


def market_open(pkey: str, now: datetime) -> bool:
    p = CFG["portfolios"][pkey]
    if p["kind"] == "crypto":
        return True
    loc = now.astimezone(ZoneInfo(p["tz"]))
    oh, om = map(int, p["open_time"].split(":"))
    ch, cm = map(int, p["close_time"].split(":"))
    return loc.weekday() < 5 and (oh, om) <= (loc.hour, loc.minute) < (ch, cm)


def check_stops(pkey: str, pf: dict, now: datetime) -> None:
    p = CFG["portfolios"][pkey]
    if not market_open(pkey, now):
        return
    for sym in list(pf["positions"]):
        m = pf["meta"].get(sym)
        if not m:
            continue
        if p["kind"] != "crypto":
            b = bars_for(MARKET, pkey, sym)
            today = now.astimezone(ZoneInfo(p["tz"])).date()
            if b is None or b.index[-1].date() != today:
                continue
        px = last_price(MARKET, pkey, sym)
        level = m["avg_cost"] * (1 - m["stop_pct"] / 100)
        if px and px <= level:
            qty = pf["positions"].pop(sym)
            gross = qty * px
            fee = gross * p["fee"]
            pf["cash"] = round(pf["cash"] + gross - fee, 4)
            pf["meta"].pop(sym, None)
            pf["trades"].append({"id": f"stop-{iso(now)}-{pkey}-{sym}", "side": "sell", "symbol": sym,
                                 "status": "filled", "qty": qty, "price": px, "fee": round(fee, 4),
                                 "filled_utc": iso(now), "created_utc": iso(now), "auto": "stop",
                                 "reason": f"Zarar durdurma: fiyat ortalama maliyetin %{m['stop_pct']:g} altına indi."})


def execute(pkey: str, pf: dict, now: datetime) -> None:
    p = CFG["portfolios"][pkey]
    universe = set(p["universe"])
    ensure_meta(pkey, pf)
    still, ready, stops = [], [], []
    for o in pf["pending"]:
        o["symbol"] = str(o.get("symbol", "")).upper()
        if o["symbol"] not in universe:
            o.update({"status": "rejected", "note": "sembol izin verilen listede değil"})
            pf["trades"].append(o)
            continue
        if o.get("side") == "stop":
            stops.append(o)
            continue
        fp = fill_price(pkey, o, now)
        if fp:
            ready.append((o, fp))
        elif now - parse_iso(o["created_utc"]) > timedelta(days=CFG["order_expiry_days"]):
            o.update({"status": "expired", "note": "fiyat verisi bulunamadı"})
            pf["trades"].append(o)
        else:
            still.append(o)
    pf["pending"] = still
    ready.sort(key=lambda x: 0 if x[0].get("side") == "sell" else 1)  # sells first
    for o, (px, when) in ready:
        try:
            _fill(pkey, pf, o, px, when)
        except Exception as err:  # noqa: BLE001  tek bir emir motoru durdurmasın
            o.update({"status": "rejected", "note": f"işlenemedi: {err}"})
        pf["cash"] = round(pf["cash"], 4)
        pf["trades"].append(o)
    for o in stops:
        sym = o["symbol"]
        try:
            sp = min(max(float(o.get("stop_pct")), 1), 50)
        except (TypeError, ValueError):
            sp = None
        waiting = [x for x in pf["pending"] if x.get("side") == "buy" and x.get("symbol") == sym]
        if sp is None:
            o.update({"status": "rejected", "note": "stop_pct geçersiz"})
        elif sym in pf["positions"]:
            pf["meta"].setdefault(sym, {"avg_cost": position_price(pkey, pf, sym), "stop_pct": sp})
            pf["meta"][sym]["stop_pct"] = sp
            o.update({"status": "filled", "filled_utc": iso(now), "note": f"zarar durdurma %{sp:g} olarak ayarlandı"})
        elif waiting:
            for x in waiting:
                x["stop_pct"] = sp
            o.update({"status": "filled", "filled_utc": iso(now), "note": f"bekleyen alıma zarar durdurma %{sp:g} eklendi"})
        else:
            o.update({"status": "rejected", "note": "pozisyon yok"})
        pf["trades"].append(o)
    check_stops(pkey, pf, now)


def _fill(pkey: str, pf: dict, o: dict, px: float, when: str) -> None:
    p = CFG["portfolios"][pkey]
    dec = p["qty_decimals"]
    side = o.get("side")
    sym = o["symbol"]
    held = pf["positions"].get(sym, 0.0)
    if side == "sell":
        pct = min(max(float(o.get("qty_pct", 100)), 0), 100)
        qty = held if pct >= 100 else math.floor(held * pct / 100 * 10**dec) / 10**dec
        if qty <= 0:
            o.update({"status": "rejected", "note": "elde pozisyon yok"})
        else:
            gross = qty * px
            fee = gross * p["fee"]
            pf["cash"] += gross - fee
            left = held - qty
            if left <= 10**-dec / 2:
                pf["positions"].pop(sym, None)
                pf["meta"].pop(sym, None)
            else:
                pf["positions"][sym] = round(left, dec)
            o.update({"status": "filled", "qty": qty, "price": px, "fee": round(fee, 4), "filled_utc": when})
    elif side == "buy":
        total = portfolio_value_local(pkey, pf)
        want = total * min(max(float(o.get("amount_pct", 0)), 0), 100) / 100
        room = max_weight(pkey, sym) * total - held * px
        budget = min(want, room, pf["cash"] / (1 + p["fee"]))
        qty = math.floor(budget / px * 10**dec) / 10**dec
        note = []
        if budget < want - 0.01:
            note.append("limit/nakit nedeniyle küçültüldü")
        if qty <= 0 or to_usd(pkey, qty * px) < CFG["min_trade_usd"]:
            o.update({"status": "rejected", "note": "; ".join(note + ["tutar çok küçük"])})
        else:
            gross = qty * px
            fee = gross * p["fee"]
            pf["cash"] -= gross + fee
            pf["positions"][sym] = round(held + qty, dec)
            m = pf["meta"].get(sym) or {"avg_cost": 0.0, "stop_pct": default_stop(pkey)}
            m["avg_cost"] = round((m["avg_cost"] * held + px * qty) / (held + qty), 6)
            if o.get("stop_pct"):
                m["stop_pct"] = min(max(float(o["stop_pct"]), 1), 50)
            pf["meta"][sym] = m
            o.update({"status": "filled", "qty": qty, "price": px, "fee": round(fee, 4),
                      "filled_utc": when, "note": "; ".join(note) or None})
    else:
        o.update({"status": "rejected", "note": "side buy/sell olmalı"})


# ---------------------------------------------------------------- outputs

def write_market(now: datetime) -> None:
    out = {"generated_utc": iso(now), "usdtry": round(fx_try(), 4), "portfolios": {}}
    for pkey, p in CFG["portfolios"].items():
        rows = {}
        for sym in p["universe"]:
            b = bars_for(MARKET, pkey, sym)
            if b is None or len(b) < 2:
                continue
            spot = MARKET["spot"].get(sym) if p["kind"] == "crypto" else None
            rows[sym] = indicators(b, spot)
        bsym = p["benchmark"]
        bb = MARKET["crypto"].get(bsym) if p["kind"] == "crypto" else MARKET["yahoo"].get(bsym)
        out["portfolios"][pkey] = {
            "currency": p["currency"],
            "benchmark": {bsym: indicators(bb) if bb is not None else None},
            "symbols": rows,
        }
    save_json(MARKET_PATH, out)


def summarize(st: dict, now: datetime) -> dict:
    summ = {"generated_utc": iso(now), "usdtry": round(fx_try(), 4),
            "start_utc": st.get("created_utc"), "portfolios": {}}
    rows = []
    for pkey, pf in st["portfolios"].items():
        p = CFG["portfolios"][pkey]
        val_local = portfolio_value_local(pkey, pf)
        val_usd = to_usd(pkey, val_local)
        if not pf.get("benchmark_start_usd"):  # başlangıçta kıyas verisi gelmediyse sonradan tamamla
            pf["benchmark_start_usd"] = bench_price_at(pkey, parse_iso(pf.get("start_utc", st["created_utc"])))
        b0, b1 = pf.get("benchmark_start_usd"), bench_price(pkey)
        bench_usd = CFG["start_capital_usd"] * b1 / b0 if b0 and b1 else None
        positions = []
        for sym, qty in sorted(pf["positions"].items()):
            px = position_price(pkey, pf, sym) or 0
            m = pf.get("meta", {}).get(sym, {})
            positions.append({"symbol": sym, "qty": qty, "price": round(px, 4),
                              "avg_cost": m.get("avg_cost"), "stop_pct": m.get("stop_pct"),
                              "stop_price": round(m["avg_cost"] * (1 - m["stop_pct"] / 100), 4) if m else None,
                              "pnl_pct": round((px / m["avg_cost"] - 1) * 100, 2) if m.get("avg_cost") else None,
                              "value_local": round(qty * px, 2),
                              "weight_pct": round(qty * px / val_local * 100, 1) if val_local else 0})
        summ["portfolios"][pkey] = {
            "name": p["name"], "currency": p["currency"], "start_utc": pf.get("start_utc", st["created_utc"]),
            "value_local": round(val_local, 2), "value_usd": round(val_usd, 2),
            "return_pct": round((val_usd / CFG["start_capital_usd"] - 1) * 100, 2),
            "benchmark": p["benchmark_label"], "benchmark_start_usd": b0,
            "benchmark_value_usd": round(bench_usd, 2) if bench_usd else None,
            "benchmark_return_pct": round((bench_usd / CFG["start_capital_usd"] - 1) * 100, 2) if bench_usd else None,
            "cash_local": round(pf["cash"], 2),
            "positions": positions,
            "pending_orders": pf["pending"],
            "recent_trades": pf["trades"][-15:],
            "trade_count": sum(1 for t in pf["trades"] if t.get("status") == "filled" and t.get("side") in ("buy", "sell")),
        }
        rows.append([iso(now), pkey, round(val_usd, 2), round(bench_usd, 2) if bench_usd else ""])
    save_json(SUMMARY_PATH, summ)
    new = not os.path.exists(HISTORY_PATH)
    with open(HISTORY_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_utc", "portfolio", "value_usd", "benchmark_value_usd"])
        w.writerows(rows)
    return summ


def write_dashboard_data(summ: dict | None, st: dict, now: datetime) -> None:
    """docs/data.json — read by the GitHub Pages dashboard (docs/index.html)."""
    hist = []
    if os.path.exists(HISTORY_PATH):
        for r in csv.DictReader(open(HISTORY_PATH, encoding="utf-8")):
            hist.append({"t": r["time_utc"], "p": r["portfolio"], "v": float(r["value_usd"]),
                         "b": float(r["benchmark_value_usd"]) if r["benchmark_value_usd"] else None})
    views = []
    for path in sorted(glob.glob(os.path.join(ROOT, "orders", "*.json")))[-90:]:
        try:
            doc = json.load(open(path, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        blocks = doc.get("portfolios") if isinstance(doc, dict) else None
        for pkey, block in (blocks.items() if isinstance(blocks, dict) else []):
            if isinstance(block, dict) and block.get("view"):
                views.append({"date": os.path.basename(path)[:-5], "p": pkey, "view": block["view"]})
    ports = {}
    for pkey, p in CFG["portfolios"].items():
        base = {"name": p["name"], "currency": p["currency"], "benchmark": p["benchmark_label"],
                "planned_start_utc": iso(p_start(pkey)), "started": False}
        if summ and pkey in summ["portfolios"]:
            base.update(summ["portfolios"][pkey])
            base["started"] = True
            base["trades"] = st["portfolios"][pkey]["trades"][-200:]
        ports[pkey] = base
    out = {"generated_utc": iso(now), "usdtry": round(fx_try(), 4), "end_utc": CFG["end_utc"],
           "start_capital_usd": CFG["start_capital_usd"], "portfolios": ports,
           "history": hist, "views": views}
    save_json(os.path.join(ROOT, "docs", "data.json"), out)


def main() -> None:
    global MARKET
    now = now_utc()
    MARKET = load_market()
    if CFG["fx_symbol"] not in MARKET["yahoo"]:
        sys.exit("USD/TRY kuru alınamadı — çalıştırma durduruldu")
    write_market(now)
    st = load_state() or {"created_utc": iso(now), "ingested_files": [], "portfolios": {}}
    start_due_portfolios(st, now)
    if not st["portfolios"]:
        print("Deney henüz başlamadı; sadece piyasa verisi yazıldı.")
        write_dashboard_data(None, st, now)
        return
    if now <= parse_iso(CFG["end_utc"]):
        ingest_orders(st, now)
        for pkey, pf in st["portfolios"].items():
            execute(pkey, pf, now)
    elif st.get("ended_utc"):
        print("Deney bitti; sonuçlar donduruldu.")
        return
    else:
        st["ended_utc"] = iso(now)  # bitişten sonraki ilk çalıştırma: son değerleme, sonra dondur
    save_json(STATE_PATH, st)
    summ = summarize(st, now)
    save_json(STATE_PATH, st)  # son bilinen fiyatlar ve tamamlanan kıyas başlangıcı da kalıcı olsun
    write_dashboard_data(summ, st, now)
    for pkey, s in summ["portfolios"].items():
        print(f"{s['name']}: ${s['value_usd']} ({s['return_pct']:+}%) | {s['benchmark']}: "
              f"${s['benchmark_value_usd']} ({s['benchmark_return_pct']}%)")


MARKET: dict = {}

if __name__ == "__main__":
    main()
