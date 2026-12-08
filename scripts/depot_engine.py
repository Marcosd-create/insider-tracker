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

Kurse: Twelve Data (Secret TWELVEDATA_API_KEY). Gratis-Stufe: 8 Credits pro
Minute, 800 pro Tag – die Engine hält sich automatisch daran.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import insider_tracker as it  # noqa: E402  (Hilfsfunktionen + Benachrichtigungen)

ROOT = it.ROOT
DEPOT_PATH = ROOT / "docs" / "data" / "depot.json"
HISTORY_PATH = ROOT / "docs" / "data" / "history.json"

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
        params = dict(params, apikey=self.key)
        url = f"{TD_BASE}/{path}?{urllib.parse.urlencode(params)}"
        for attempt in range(3):
            self._throttle(credits)
            with urllib.request.urlopen(url, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("status") == "error" and data.get("code") == 429 and attempt < 2:
                it.log("  Limit erreicht, warte 61s …")
                time.sleep(61)
                self.window_start, self.used = time.time(), 0
                continue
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

    def quote(self, symbol: str) -> dict | None:
        data = self.get("quote", {"symbol": symbol})
        if not isinstance(data, dict) or data.get("status") == "error":
            it.log(f"  Kein Kurs für {symbol}: {data.get('message') if isinstance(data, dict) else data}")
            return None
        return data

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


def load_rules() -> dict:
    rules = dict(DEFAULT_RULES)
    rules.update({k: v for k, v in it.load_json(it.CONFIG_PATH, {}).get("depot", {}).items() if not k.startswith("_")})
    return rules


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


def valuate(depot: dict, rules: dict, td: TwelveData, history: dict) -> list[str]:
    """Nach Börsenschluss bewerten. Verkaufssignale werden für die nächste Eröffnung vorgemerkt."""
    events: list[str] = []
    bench = depot["benchmark"]["symbol"]
    tickers = [p["ticker"] for p in depot["positions"]] + [bench]
    prices = td.prices(tickers)
    fx = td.eurusd()
    today = now_utc()
    pending_sells = depot.setdefault("pending_sells", [])

    for pos in depot["positions"]:
        price = prices.get(pos["ticker"], pos.get("last_price_usd"))
        pos["last_price_usd"] = price
        value = position_value(pos, price, fx)
        pos["value_eur"] = round(value, 2)
        pct = (value / pos["cost_eur"] - 1) * 100
        pos["pnl_pct"] = round(pct, 2)
        held = (today - it.parse_dt(pos["buy_date"])).days

        reason = None
        if pct <= rules["stop_loss_pct"]:
            reason = f"Stop-Loss ({pct:+.1f} % zum Schluss)"
        elif pct >= rules["take_profit_pct"]:
            reason = f"Gewinnmitnahme ({pct:+.1f} % zum Schluss)"
        elif held >= rules["hold_days"]:
            reason = f"Haltedauer {held} Tage erreicht"
        if reason and not any(o["ticker"] == pos["ticker"] for o in pending_sells):
            pending_sells.append({"ticker": pos["ticker"], "reason": reason, "queued": today.isoformat(timespec="seconds")})
            msg = f"⏳ Verkauf vorgemerkt: {pos['ticker']} – {reason}. Ausführung zum nächsten Eröffnungskurs."
            events.append(msg)
            it.log("  " + msg)

    invested = sum(p["value_eur"] for p in depot["positions"])
    total = depot["cash_eur"] + invested
    b = depot["benchmark"]
    bench_price = prices.get(bench)
    bench_value = b["shares"] * bench_price / fx if bench_price else (history["points"][-1]["benchmark_eur"] if history["points"] else depot["start_capital_eur"])
    point = {
        "date": today.date().isoformat(),
        "value_eur": round(total, 2),
        "cash_eur": depot["cash_eur"],
        "invested_eur": round(invested, 2),
        "positions": len(depot["positions"]),
        "benchmark_eur": round(bench_value, 2),
        "fx": fx,
    }
    history["points"] = [p for p in history["points"] if p["date"] != point["date"]] + [point]
    depot["last_valuation"] = today.date().isoformat()
    depot["summary"] = {
        "value_eur": point["value_eur"],
        "return_pct": round((total / depot["start_capital_eur"] - 1) * 100, 2),
        "benchmark_eur": point["benchmark_eur"],
        "benchmark_return_pct": round((bench_value / depot["start_capital_eur"] - 1) * 100, 2),
        "as_of": today.isoformat(timespec="seconds"),
    }
    it.log(f"Bewertung: {total:,.0f} € (Vergleich {bench}: {bench_value:,.0f} €)")
    return events


def refresh_summary(depot: dict) -> None:
    """Zusammenfassung nach Käufen aktualisieren (ohne neue Kurse)."""
    invested = sum(p.get("value_eur", p["cost_eur"]) for p in depot["positions"])
    total = depot["cash_eur"] + invested
    s = depot.setdefault("summary", {})
    s.update({
        "value_eur": round(total, 2),
        "return_pct": round((total / depot["start_capital_eur"] - 1) * 100, 2),
    })
    s.setdefault("benchmark_eur", depot["start_capital_eur"])
    s.setdefault("benchmark_return_pct", 0.0)


def notify(events: list[str]) -> None:
    if not events:
        return
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        server = (os.environ.get("NTFY_SERVER", "").strip() or "https://ntfy.sh").rstrip("/")
        title = "Test-Depot: 1 Aktion" if len(events) == 1 else f"Test-Depot: {len(events)} Aktionen"
        req = urllib.request.Request(f"{server}/{topic}", data="\n\n".join(events).encode("utf-8"),
                                     headers={"Title": title, "Tags": "briefcase"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()


# --------------------------------------------------------------------------- #
def main() -> int:
    key = os.environ.get("TWELVEDATA_API_KEY", "").strip()
    if not key:
        it.log("TWELVEDATA_API_KEY fehlt – Depot-Engine übersprungen.")
        return 0
    rules = load_rules()
    td = TwelveData(key)
    depot = it.load_json(DEPOT_PATH, None)
    before = json.dumps(depot, sort_keys=True)
    history = it.load_json(HISTORY_PATH, {"points": []})
    if not depot:
        depot = new_depot(rules, td)
    depot["rules"] = rules

    trades = it.load_json(it.TRADES_PATH, {"trades": []}).get("trades", [])
    events = execute_pending(depot, trades, rules, td)
    events += process_signals(depot, trades, rules, td)
    if valuation_due(depot):
        events += valuate(depot, rules, td, history)
        it.save_json(HISTORY_PATH, history, pretty=False)
    else:
        refresh_summary(depot)
    depot["transactions"] = depot["transactions"][:500]

    if json.dumps(depot, sort_keys=True) != before:
        it.save_json(DEPOT_PATH, depot, pretty=False)
    try:
        notify(events)
    except Exception as err:
        it.log(f"Push fehlgeschlagen: {err}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
