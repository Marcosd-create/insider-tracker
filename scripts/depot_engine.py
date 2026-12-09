#!/usr/bin/env python3
"""
Depot-Engine: automatisches 50.000-€-Test-Depot nach der Insider-Strategie
==========================================================================
Läuft direkt nach insider_tracker.py (gleicher GitHub-Actions-Lauf).

1. Neue Insider-Käufe aus docs/data/trades.json prüfen und nach den Regeln
   in config.json ("depot") virtuell kaufen.
2. Einmal pro Handelstag nach US-Börsenschluss alle Positionen bewerten und
   nach Haltedauer, Stop-Loss oder Gewinnmitnahme verkaufen.
3. Depotwert und S&P-500-Vergleich (SPY) in die Historie schreiben.
4. Während der Handelszeit stündlich Depotwerte für das 1-Tages-Diagramm speichern.

Mehrere Depots (config.json → "depots") laufen parallel mit denselben Kaufsignalen,
aber eigenen Verkaufsregeln, z. B. A: feste Regeln, B: Trailing Stop.

Kurse: Twelve Data (Secret TWELVEDATA_API_KEY). Gratis-Stufe: 8 Credits pro
Minute, 800 pro Tag – die Engine hält sich automatisch daran.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import insider_tracker as it  # noqa: E402  (Hilfsfunktionen + Benachrichtigungen)

ROOT = it.ROOT
DATA_DIR = ROOT / "docs" / "data"
DEPOT_PATH = DATA_DIR / "depot.json"
HISTORY_PATH = DATA_DIR / "history.json"
INTRADAY_EVERY_MIN = 55          # Abstand der Stundenwerte während der Handelszeit
INTRADAY_KEEP_DAYS = 7

DEFAULT_DEPOTS = [
    {"id": "a", "name": "Depot A · feste Regeln", "file": "depot.json", "history": "history.json"},
]

TD_BASE = "https://api.twelvedata.com"
CREDITS_PER_MINUTE = 8
VALUATION_HOUR_UTC = 21          # nach US-Börsenschluss (22:00 Uhr deutscher Zeit im Winter)
SIGNAL_MAX_AGE_DAYS = 3          # ältere Meldungen werden nicht mehr gekauft
PROCESSED_KEEP = 3000
OPEN_DELAY_MIN = 5               # Minuten nach US-Eröffnung, bevor vorgemerkte Orders laufen
PENDING_MAX_DAYS = 5             # Vormerkungen verfallen nach 5 Tagen (z. B. Aktie gestrichen)
NY = ZoneInfo("America/New_York")

DEFAULT_RULES = {
    "start_capital_eur": 50000,
    "position_pct": 5,
    "cluster_multiplier": 2,
    "cluster_window_days": 30,
    "max_positions": 20,
    "min_value_usd": 100000,
    "roles": ["CEO", "CFO", "DIRECTOR"],
    "skip_10b5_1": True,
    "hold_days": 182,
    "stop_loss_pct": -20,
    "take_profit_pct": 50,
    "trailing_stop_pct": None,
    "fee_eur": 1.0,
    "spread_pct": 0.1,
    "benchmark": "SPY",
}

ROLE_PATTERNS = {
    "CEO": r"\bCEO\b|chief executive",
    "CFO": r"\bCFO\b|chief financial",
    "DIRECTOR": r"director",
    "PRESIDENT": r"president",
    "CHAIRMAN": r"chair",
    "10%": r"10%",
}


# --------------------------------------------------------------------------- #
# Twelve Data mit Credit-Begrenzung
# --------------------------------------------------------------------------- #
class TwelveData:
    def __init__(self, api_key: str):
        self.key = api_key
        self.window_start = 0.0
        self.used = 0
        self.fx_cache: float | None = None
        self.quote_cache: dict[str, dict | None] = {}

    def _throttle(self, credits: int) -> None:
        now = time.time()
        if now - self.window_start >= 61:
            self.window_start, self.used = now, 0
        if self.used + credits > CREDITS_PER_MINUTE:
            wait = 61 - (now - self.window_start)
            if wait > 0:
                it.log(f"  Warte {wait:.0f}s (Twelve-Data-Limit) …")
                time.sleep(wait)
            self.window_start, self.used = time.time(), 0
        self.used += credits

    def get(self, path: str, params: dict, credits: int = 1) -> dict:
        """Anfrage an Twelve Data. Bei „zu viele Anfragen“ (429) bis zu 5-mal 61 s warten und wiederholen –
        z. B. wenn die Marktliste gleichzeitig läuft und sich das Minutenlimit teilt."""
        params = dict(params, apikey=self.key)
        url = f"{TD_BASE}/{path}?{urllib.parse.urlencode(params)}"
        data: dict = {}
        for attempt in range(6):
            self._throttle(credits)
            limited = False
            try:
                with urllib.request.urlopen(url, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                limited = isinstance(data, dict) and data.get("status") == "error" and data.get("code") == 429
                if limited and "for the day" in str(data.get("message", "")):
                    raise RuntimeError("Twelve-Data-Tageslimit (800) erreicht – morgen geht es weiter.")
            except urllib.error.HTTPError as err:
                if err.code != 429:
                    raise
                body = ""
                try:
                    body = err.read().decode("utf-8", "replace")
                except Exception:
                    pass
                if "for the day" in body or "daily" in body.lower():
                    raise RuntimeError("Twelve-Data-Tageslimit (800) erreicht – morgen geht es weiter.") from None
                limited = True
            if limited and attempt < 5:
                it.log("  Twelve-Data-Limit erreicht (läuft evtl. gerade die Marktliste?), warte 61 s …")
                time.sleep(61)
                self.window_start, self.used = time.time(), 0
                continue
            if limited:
                raise RuntimeError("Twelve-Data-Limit dauerhaft erreicht – nächster Lauf versucht es erneut.")
            return data
        return data

    def prices(self, symbols: list[str]) -> dict[str, float]:
        """Aktuelle Kurse in USD, in Paketen zu max. 8 Symbolen."""
        out: dict[str, float] = {}
        symbols = list(dict.fromkeys(s for s in symbols if s))
        for i in range(0, len(symbols), CREDITS_PER_MINUTE):
            chunk = symbols[i:i + CREDITS_PER_MINUTE]
            data = self.get("price", {"symbol": ",".join(chunk)}, credits=len(chunk))
            if len(chunk) == 1:
                data = {chunk[0]: data}
            for sym in chunk:
                entry = data.get(sym) if isinstance(data, dict) else None
                price = it.to_float(str(entry.get("price", ""))) if isinstance(entry, dict) else None
                if price and price > 0:
                    out[sym] = price
                else:
                    msg = entry.get("message") if isinstance(entry, dict) else data
                    it.log(f"  Kein Kurs für {sym}: {msg}")
        return out

    def quotes(self, symbols: list[str]) -> dict[str, dict]:
        """Kurs, Vortag und Tagesveränderung, in Paketen zu max. 8 Symbolen. Pro Lauf zwischengespeichert."""
        symbols = [x for x in dict.fromkeys(s for s in symbols if s) if x not in self.quote_cache]
        for i in range(0, len(symbols), CREDITS_PER_MINUTE):
            chunk = symbols[i:i + CREDITS_PER_MINUTE]
            data = self.get("quote", {"symbol": ",".join(chunk)}, credits=len(chunk))
            if len(chunk) == 1:
                data = {chunk[0]: data}
            for sym in chunk:
                entry = data.get(sym) if isinstance(data, dict) else None
                ok = isinstance(entry, dict) and entry.get("status") != "error" and it.to_float(str(entry.get("close", "")))
                if not ok:
                    it.log(f"  Kein Kurs für {sym}: {entry.get('message') if isinstance(entry, dict) else data}")
                self.quote_cache[sym] = entry if ok else None
        return {k: v for k, v in self.quote_cache.items() if v}

    def quote(self, symbol: str) -> dict | None:
        self.quotes([symbol])
        return self.quote_cache.get(symbol)

    def eurusd(self) -> float:
        """Wie viele USD ein Euro kostet."""
        if self.fx_cache is None:
            data = self.get("exchange_rate", {"symbol": "EUR/USD"})
            rate = it.to_float(str(data.get("rate", ""))) if isinstance(data, dict) else None
            if not rate:
                raise RuntimeError(f"Kein EUR/USD-Kurs: {data}")
            self.fx_cache = rate
        return self.fx_cache


# --------------------------------------------------------------------------- #
# Depot-Hilfen
# --------------------------------------------------------------------------- #
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def load_depot_defs() -> list[dict]:
    """Gemeinsame Regeln aus "depot", je Depot überschreibbar unter "depots" → "rules"."""
    cfg = it.load_json(it.CONFIG_PATH, {})
    base = dict(DEFAULT_RULES)
    base.update({k: v for k, v in cfg.get("depot", {}).items() if not k.startswith("_")})
    defs = []
    for d in cfg.get("depots") or DEFAULT_DEPOTS:
        rules = dict(base)
        rules.update({k: v for k, v in (d.get("rules") or {}).items() if not k.startswith("_")})
        defs.append({**d, "rules": rules})
    return defs


def new_depot(rules: dict, td: TwelveData) -> dict:
    """Legt das Depot an und kauft den Vergleichs-ETF virtuell mit demselben Startkapital."""
    capital = float(rules["start_capital_eur"])
    bench = rules["benchmark"]
    fx = td.eurusd()
    price = td.prices([bench]).get(bench)
    if not price:
        raise RuntimeError(f"Kein Startkurs für Vergleichs-ETF {bench}")
    it.log(f"Neues Depot: {capital:,.0f} € · Vergleich {bench} zu {price:.2f} $ · EUR/USD {fx:.4f}")
    return {
        "created": now_utc().isoformat(timespec="seconds"),
        "start_capital_eur": capital,
        "cash_eur": capital,
        "positions": [],
        "transactions": [],
        "processed_signals": [],
        "benchmark": {"symbol": bench, "start_price_usd": price, "start_fx": fx,
                      "shares": capital * fx / price},
        "last_valuation": None,
    }


def role_ok(trade: dict, rules: dict) -> bool:
    text = " ".join(trade.get("roles", []))
    return any(re.search(ROLE_PATTERNS.get(r.upper(), re.escape(r)), text, re.I) for r in rules["roles"])


def is_cluster(trade: dict, trades: list[dict], rules: dict) -> bool:
    """Mindestens zwei verschiedene Insider derselben Firma kaufen innerhalb des Zeitfensters."""
    filed = it.parse_dt(trade["filed"])
    if not filed:
        return False
    window = timedelta(days=rules["cluster_window_days"])
    owners = set()
    for t in trades:
        if t["ticker"] != trade["ticker"] or t["type"] != "P":
            continue
        f = it.parse_dt(t["filed"])
        if f and abs(f - filed) <= window:
            owners.update(o.upper() for o in t["owners"])
    return len(owners) >= 2


def describe_signal(trade: dict) -> str:
    who = " / ".join(trade["owners"]) or "Insider"
    role = trade["roles"][0] if trade["roles"] else "Insider"
    return f"{role} {who} kaufte für {it.fmt_usd(trade['value'])}"


def position_value(pos: dict, price_usd: float, fx: float) -> float:
    return pos["shares"] * price_usd / fx


# --------------------------------------------------------------------------- #
# Börsenzeiten (realistische Ausführung)
# --------------------------------------------------------------------------- #
def ny_now() -> datetime:
    return now_utc().astimezone(NY)


def in_regular_hours() -> bool:
    """Mo–Fr 9:35–16:00 Uhr New York (5 Min. nach Eröffnung, damit der Eröffnungskurs feststeht)."""
    if os.environ.get("FORCE_MARKET") == "open":
        return True
    if os.environ.get("FORCE_MARKET") == "closed":
        return False
    t = ny_now()
    if t.weekday() >= 5:
        return False
    minutes = t.hour * 60 + t.minute
    return 9 * 60 + 30 + OPEN_DELAY_MIN <= minutes < 16 * 60


def live_quote(td: TwelveData, ticker: str) -> dict | None:
    """Kurs nur, wenn heute in New York gehandelt wird (an US-Feiertagen gehört der Kurs zu einem älteren Tag)."""
    q = td.quote(ticker)
    if not q:
        return None
    if os.environ.get("FORCE_MARKET") == "open":
        return q
    if str(q.get("datetime", ""))[:10] != ny_now().date().isoformat():
        return None
    return q


# --------------------------------------------------------------------------- #
# 1) Kaufen
# --------------------------------------------------------------------------- #
def find_candidates(depot: dict, trades: list[dict], rules: dict) -> list[dict]:
    processed = set(depot["processed_signals"])
    cutoff = now_utc() - timedelta(days=SIGNAL_MAX_AGE_DAYS)
    created = it.parse_dt(depot["created"])
    out = []
    for t in sorted(trades, key=it.sort_key):
        if t["id"] in processed:
            continue
        depot["processed_signals"].append(t["id"])
        filed = it.parse_dt(t["filed"])
        if not filed or filed < cutoff or (created and filed < created - timedelta(days=1)):
            continue
        if t["type"] != "P" or not t.get("ticker"):
            continue
        if rules["skip_10b5_1"] and t.get("plan_10b5_1"):
            continue
        if not t.get("watched") and (t["value"] < rules["min_value_usd"] or not role_ok(t, rules)):
            continue
        out.append(t)
    depot["processed_signals"] = depot["processed_signals"][-PROCESSED_KEEP:]
    return out


def execute_buy(depot: dict, t: dict, trades: list[dict], rules: dict, td: TwelveData,
                price: float, how: str) -> str | None:
    ticker = t["ticker"]
    if any(p["ticker"] == ticker for p in depot["positions"]):
        it.log(f"  {ticker}: schon im Depot – übersprungen")
        return None
    if len(depot["positions"]) >= rules["max_positions"]:
        it.log(f"  {ticker}: Depot voll ({rules['max_positions']} Positionen) – übersprungen")
        return None
    cluster = is_cluster(t, trades, rules)
    size = depot["start_capital_eur"] * rules["position_pct"] / 100
    if cluster:
        size *= rules["cluster_multiplier"]
    if depot["cash_eur"] < size:
        if depot["cash_eur"] >= size / 2:
            size = depot["cash_eur"]
        else:
            it.log(f"  {ticker}: zu wenig Bargeld – übersprungen")
            return None

    fx = td.eurusd()
    buy_price = price * (1 + rules["spread_pct"] / 100)
    shares = (size - rules["fee_eur"]) * fx / buy_price
    reason = describe_signal(t) + (" · Cluster-Kauf (mehrere Insider)" if cluster else "")
    pos = {
        "ticker": ticker,
        "name": t["issuer"],
        "shares": round(shares, 6),
        "buy_date": now_utc().isoformat(timespec="seconds"),
        "buy_price_usd": round(buy_price, 4),
        "buy_fx": fx,
        "cost_eur": round(size, 2),
        "reason": f"{reason} · gekauft zum {how}",
        "signal_id": t["id"],
        "signal_url": t.get("url", ""),
        "cluster": cluster,
        "last_price_usd": price,
        "value_eur": round(position_value({"shares": shares}, price, fx), 2),
    }
    depot["positions"].append(pos)
    depot["cash_eur"] = round(depot["cash_eur"] - size, 2)
    depot["transactions"].insert(0, {
        "date": pos["buy_date"], "type": "KAUF", "ticker": ticker, "name": t["issuer"],
        "shares": pos["shares"], "price_usd": pos["buy_price_usd"], "amount_eur": pos["cost_eur"],
        "reason": pos["reason"],
    })
    msg = f"🟢 Depot kauft {ticker} für {size:,.0f} € zum {how} ({price:.2f} $)".replace(",", ".") + f"\n{reason}"
    it.log("  " + msg.replace("\n", " – "))
    return msg


def process_signals(depot: dict, trades: list[dict], rules: dict, td: TwelveData) -> list[str]:
    """Neue Signale: während der Handelszeit sofort kaufen, sonst für die nächste Eröffnung vormerken."""
    events: list[str] = []
    pending = depot.setdefault("pending_buys", [])
    open_now = in_regular_hours()
    for t in find_candidates(depot, trades, rules):
        ticker = t["ticker"]
        if any(p["ticker"] == ticker for p in depot["positions"]) or any(p["ticker"] == ticker for p in pending):
            it.log(f"  {ticker}: schon im Depot oder vorgemerkt – übersprungen")
            continue
        q = live_quote(td, ticker) if open_now else None
        price = it.to_float(str(q.get("close", ""))) if q else None
        if price and price > 0:
            msg = execute_buy(depot, t, trades, rules, td, price, "aktuellen Kurs")
            if msg:
                events.append(msg)
            continue
        pending.append({"ticker": ticker, "queued": now_utc().isoformat(timespec="seconds"), "signal": t})
        msg = f"⏳ Kauf vorgemerkt: {ticker} – Börse geschlossen, Kauf zum nächsten Eröffnungskurs\n{describe_signal(t)}"
        events.append(msg)
        it.log("  " + msg.replace("\n", " – "))
    return events


def execute_pending(depot: dict, trades: list[dict], rules: dict, td: TwelveData) -> list[str]:
    """Vorgemerkte Käufe und Verkäufe zum heutigen Eröffnungskurs ausführen."""
    events: list[str] = []
    if not in_regular_hours():
        return events
    cutoff = now_utc() - timedelta(days=PENDING_MAX_DAYS)

    still: list[dict] = []
    for order in depot.get("pending_sells", []):
        pos = next((p for p in depot["positions"] if p["ticker"] == order["ticker"]), None)
        if not pos:
            continue
        q = live_quote(td, order["ticker"])
        price = it.to_float(str(q.get("open", ""))) if q else None
        if not price or price <= 0:
            still.append(order)
            continue
        events.append(execute_sell(depot, pos, price, td.eurusd(), rules, order["reason"], "Eröffnungskurs"))
    depot["pending_sells"] = still

    still = []
    for order in depot.get("pending_buys", []):
        queued = it.parse_dt(order["queued"])
        if queued and queued < cutoff:
            it.log(f"  {order['ticker']}: Vormerkung abgelaufen")
            continue
        q = live_quote(td, order["ticker"])
        price = it.to_float(str(q.get("open", ""))) if q else None
        if not price or price <= 0:
            still.append(order)
            continue
        msg = execute_buy(depot, order["signal"], trades, rules, td, price, "Eröffnungskurs")
        if msg:
            events.append(msg)
    depot["pending_buys"] = still
    return events


# --------------------------------------------------------------------------- #
# 2) Bewerten und verkaufen
# --------------------------------------------------------------------------- #
def valuation_due(depot: dict) -> bool:
    now = now_utc()
    if now.weekday() >= 5 or now.hour < VALUATION_HOUR_UTC:
        return os.environ.get("FORCE_VALUATION") == "1"
    last = depot.get("last_valuation")
    return os.environ.get("FORCE_VALUATION") == "1" or last != now.date().isoformat()


def execute_sell(depot: dict, pos: dict, price: float, fx: float, rules: dict, reason: str, how: str) -> str:
    now = now_utc()
    value = position_value(pos, price, fx)
    proceeds = value * (1 - rules["spread_pct"] / 100) - rules["fee_eur"]
    profit = proceeds - pos["cost_eur"]
    held = (now - it.parse_dt(pos["buy_date"])).days
    depot["cash_eur"] = round(depot["cash_eur"] + proceeds, 2)
    depot["positions"] = [p for p in depot["positions"] if p is not pos]
    depot["transactions"].insert(0, {
        "date": now.isoformat(timespec="seconds"), "type": "VERKAUF", "ticker": pos["ticker"],
        "name": pos["name"], "shares": pos["shares"], "price_usd": round(price, 4),
        "amount_eur": round(proceeds, 2), "profit_eur": round(profit, 2),
        "profit_pct": round(profit / pos["cost_eur"] * 100, 2), "reason": f"{reason} · verkauft zum {how}",
        "held_days": held,
    })
    icon = "🔴" if profit < 0 else "💰"
    msg = f"{icon} Depot verkauft {pos['ticker']} zum {how}: {profit:+,.0f} € – {reason}".replace(",", ".")
    it.log("  " + msg)
    return msg


def apply_quote(pos: dict, q: dict | None, fx: float) -> float:
    """Aktuellen Kurs, Tagesveränderung und Wert einer Position aktualisieren. Gibt den Kurs zurück."""
    price = it.to_float(str(q.get("close", ""))) if q else None
    if not price:
        price = pos.get("last_price_usd") or pos["buy_price_usd"]
    pos["last_price_usd"] = price
    if q:
        prev = it.to_float(str(q.get("previous_close", "")))
        if prev:
            pos["prev_close_usd"] = prev
            pos["day_change_pct"] = round((price / prev - 1) * 100, 2)
        pos["price_time"] = str(q.get("datetime", ""))
    value = position_value(pos, price, fx)
    pos["value_eur"] = round(value, 2)
    pos["pnl_pct"] = round((value / pos["cost_eur"] - 1) * 100, 2)
    return price


def benchmark_value(depot: dict, quotes: dict[str, dict], fx: float, fallback: float) -> float:
    b = depot["benchmark"]
    q = quotes.get(b["symbol"])
    price = it.to_float(str(q.get("close", ""))) if q else None
    return b["shares"] * price / fx if price else fallback


def update_summary(depot: dict, bench_value: float | None = None) -> float:
    invested = sum(p.get("value_eur", p["cost_eur"]) for p in depot["positions"])
    total = depot["cash_eur"] + invested
    s = depot.setdefault("summary", {})
    s["value_eur"] = round(total, 2)
    s["return_pct"] = round((total / depot["start_capital_eur"] - 1) * 100, 2)
    if bench_value is not None:
        s["benchmark_eur"] = round(bench_value, 2)
        s["benchmark_return_pct"] = round((bench_value / depot["start_capital_eur"] - 1) * 100, 2)
    s.setdefault("benchmark_eur", depot["start_capital_eur"])
    s.setdefault("benchmark_return_pct", 0.0)
    return total


def valuate(depot: dict, rules: dict, td: TwelveData, history: dict) -> list[str]:
    """Nach Börsenschluss bewerten. Verkaufssignale werden für die nächste Eröffnung vorgemerkt."""
    events: list[str] = []
    bench = depot["benchmark"]["symbol"]
    quotes = td.quotes([p["ticker"] for p in depot["positions"]] + [bench])
    fx = td.eurusd()
    today = now_utc()
    pending_sells = depot.setdefault("pending_sells", [])
    trail = rules.get("trailing_stop_pct")
    tp = rules.get("take_profit_pct")
    sl = rules.get("stop_loss_pct")

    for pos in depot["positions"]:
        price = apply_quote(pos, quotes.get(pos["ticker"]), fx)
        pct = pos["pnl_pct"]
        peak = max(pos.get("peak_price_usd") or pos["buy_price_usd"], price)
        pos["peak_price_usd"] = round(peak, 4)
        held = (today - it.parse_dt(pos["buy_date"])).days

        reason = None
        if sl is not None and pct <= sl:
            reason = f"Stop-Loss ({pct:+.1f} % zum Schluss)"
        elif trail and price <= peak * (1 - trail / 100):
            reason = f"Trailing Stop: {(price / peak - 1) * 100:.1f} % unter dem Hoch von {peak:.2f} $ (gesamt {pct:+.1f} %)"
        elif tp is not None and pct >= tp:
            reason = f"Gewinnmitnahme ({pct:+.1f} % zum Schluss)"
        elif held >= rules["hold_days"]:
            reason = f"Haltedauer {held} Tage erreicht ({pct:+.1f} %)"
        if reason and not any(o["ticker"] == pos["ticker"] for o in pending_sells):
            pending_sells.append({"ticker": pos["ticker"], "reason": reason, "queued": today.isoformat(timespec="seconds")})
            msg = f"⏳ Verkauf vorgemerkt: {pos['ticker']} – {reason}. Ausführung zum nächsten Eröffnungskurs."
            events.append(msg)
            it.log("  " + msg)

    last_bench = history["points"][-1]["benchmark_eur"] if history["points"] else depot["start_capital_eur"]
    bench_value = benchmark_value(depot, quotes, fx, last_bench)
    total = update_summary(depot, bench_value)
    depot["summary"]["as_of"] = today.isoformat(timespec="seconds")
    point = {
        "date": today.date().isoformat(),
        "value_eur": round(total, 2),
        "cash_eur": depot["cash_eur"],
        "invested_eur": round(total - depot["cash_eur"], 2),
        "positions": len(depot["positions"]),
        "benchmark_eur": round(bench_value, 2),
        "fx": fx,
    }
    history["points"] = [p for p in history["points"] if p["date"] != point["date"]] + [point]
    depot["last_valuation"] = today.date().isoformat()
    it.log(f"Bewertung: {total:,.0f} € (Vergleich {bench}: {bench_value:,.0f} €)")
    return events


def intraday_due(history: dict) -> bool:
    if os.environ.get("FORCE_INTRADAY") == "1":
        return True
    if not in_regular_hours():
        return False
    pts = history.get("intraday") or []
    last = it.parse_dt(pts[-1]["t"]) if pts else None
    return not last or (now_utc() - last) >= timedelta(minutes=INTRADAY_EVERY_MIN)


def intraday_snapshot(depot: dict, td: TwelveData, history: dict) -> None:
    """Stündlicher Depotwert während der Handelszeit (für das 1-Tages-Diagramm)."""
    bench = depot["benchmark"]["symbol"]
    quotes = td.quotes([p["ticker"] for p in depot["positions"]] + [bench])
    fx = td.eurusd()
    for pos in depot["positions"]:
        apply_quote(pos, quotes.get(pos["ticker"]), fx)
    pts = history.setdefault("intraday", [])
    last_bench = pts[-1]["benchmark_eur"] if pts else depot.get("summary", {}).get("benchmark_eur", depot["start_capital_eur"])
    bench_value = benchmark_value(depot, quotes, fx, last_bench)
    total = update_summary(depot, bench_value)
    now = now_utc()

    # Erster Stundenwert des Tages: Startpunkt = Schlussstand des Vortags um 9:30 Uhr New York,
    # damit das 1-Tages-Diagramm sofort eine Linie zeigt und "heute" sich auf den Vortag bezieht.
    ny = ny_now()
    open_utc = ny.replace(hour=9, minute=30, second=0, microsecond=0).astimezone(timezone.utc)
    has_today = any((it.parse_dt(p["t"]) or now) >= open_utc for p in pts)
    if not has_today:
        prev = [p for p in history.get("points", []) if p["date"] < now.date().isoformat()]
        if prev:
            start_value, start_bench = prev[-1]["value_eur"], prev[-1]["benchmark_eur"]
        else:
            start_value, start_bench = depot["start_capital_eur"], depot["start_capital_eur"]
        pts.append({"t": open_utc.isoformat(timespec="seconds"), "value_eur": round(start_value, 2),
                    "benchmark_eur": round(start_bench, 2), "prev_close": True})
    pts.append({"t": now.isoformat(timespec="seconds"), "value_eur": round(total, 2), "benchmark_eur": round(bench_value, 2)})
    cutoff = now - timedelta(days=INTRADAY_KEEP_DAYS)
    history["intraday"] = [p for p in pts if (it.parse_dt(p["t"]) or now) >= cutoff]


def notify(events: list[str], title: str = "Test-Depot") -> None:
    if not events:
        return
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        server = (os.environ.get("NTFY_SERVER", "").strip() or "https://ntfy.sh").rstrip("/")
        title = f"{title}: 1 Aktion" if len(events) == 1 else f"{title}: {len(events)} Aktionen"
        title = title.encode("latin-1", "replace").decode("latin-1")
        req = urllib.request.Request(f"{server}/{topic}", data="\n\n".join(events).encode("utf-8"),
                                     headers={"Title": title, "Tags": "briefcase"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()


# --------------------------------------------------------------------------- #
def clone_depot(source: dict, source_history: dict) -> tuple[dict, dict]:
    """Neues Depot startet als Kopie eines bestehenden, damit der Vergleich fair ist."""
    depot = json.loads(json.dumps(source))
    depot["pending_sells"] = []
    depot["cloned_from_date"] = now_utc().isoformat(timespec="seconds")
    return depot, json.loads(json.dumps(source_history))


def main() -> int:
    key = os.environ.get("TWELVEDATA_API_KEY", "").strip()
    if not key:
        it.log("TWELVEDATA_API_KEY fehlt – Depot-Engine übersprungen.")
        return 0
    td = TwelveData(key)
    trades = it.load_json(it.TRADES_PATH, {"trades": []}).get("trades", [])
    defs = load_depot_defs()
    loaded: dict[str, tuple[dict, dict]] = {}
    failed = False

    for d in defs:
        depot_path, hist_path = DATA_DIR / d["file"], DATA_DIR / d["history"]
        rules = d["rules"]
        depot = it.load_json(depot_path, None)
        history = it.load_json(hist_path, {"points": []})
        before = json.dumps([depot, history], sort_keys=True)
        it.log(f"— {d['name']} —")
        if not depot:
            first = next(iter(loaded.values()), None)
            if first:
                depot, history = clone_depot(*first)
                it.log(f"Neues Depot als Kopie von {defs[0]['name']} angelegt.")
            else:
                depot = new_depot(rules, td)
        depot["id"], depot["name"], depot["rules"] = d["id"], d["name"], rules
        history.setdefault("points", [])

        events: list[str] = []
        try:
            events += execute_pending(depot, trades, rules, td)
            events += process_signals(depot, trades, rules, td)
            if valuation_due(depot):
                events += valuate(depot, rules, td, history)
            elif intraday_due(history):
                intraday_snapshot(depot, td, history)
            else:
                update_summary(depot)
        except Exception as err:  # Zwischenstand trotzdem speichern, nächster Lauf macht weiter
            it.log(f"Fehler in {d['name']}: {err}")
            failed = True
        depot["transactions"] = depot["transactions"][:500]
        loaded[d["id"]] = (depot, history)

        if json.dumps([depot, history], sort_keys=True) != before:
            it.save_json(depot_path, depot, pretty=False)
            it.save_json(hist_path, history, pretty=False)
        try:
            notify(events, d["name"].split("·")[0].strip())
        except Exception as err:
            it.log(f"Push fehlgeschlagen: {err}")
            failed = True

    it.save_json(DATA_DIR / "depots.json", {"depots": [
        {"id": d["id"], "name": d["name"], "file": d["file"], "history": d["history"]} for d in defs
    ]})
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
