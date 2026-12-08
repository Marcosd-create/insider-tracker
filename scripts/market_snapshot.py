#!/usr/bin/env python3
"""
Marktliste: Kurse und Tagesveränderung der ca. 100 größten US-Aktien
====================================================================
Läuft per eigenem GitHub-Workflow (markt.yml) dreimal pro Handelstag und
schreibt docs/data/market.json. Daraus zeigt die App die Aktienliste und die
Top-5-Gewinner und -Verlierer des Tages.

Gratis-Stufe von Twelve Data: 8 Credits pro Minute. Damit App und Depot
nebenbei noch Kurse abfragen können, nutzt dieses Skript nur 6 pro Minute
(ca. 17 Minuten für 100 Aktien, ca. 100 Credits pro Lauf).
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import depot_engine as de  # noqa: E402
import insider_tracker as it  # noqa: E402

MARKET_PATH = de.DATA_DIR / "market.json"

# Ungefähr die größten US-Aktien (S&P 100 und bekannte Wachstumswerte)
DEFAULT_SYMBOLS = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "TSLA", "LLY", "JPM",
    "V", "UNH", "XOM", "MA", "JNJ", "PG", "HD", "COST", "ABBV", "WMT",
    "NFLX", "BAC", "CRM", "ORCL", "CVX", "MRK", "KO", "AMD", "PEP", "ADBE",
    "TMO", "LIN", "ACN", "MCD", "CSCO", "ABT", "WFC", "DIS", "INTU", "IBM",
    "QCOM", "GE", "DHR", "TXN", "AMGN", "PM", "CAT", "VZ", "NOW", "ISRG",
    "PFE", "UBER", "CMCSA", "AMAT", "GS", "SPGI", "RTX", "NEE", "T", "LOW",
    "HON", "UNP", "BKNG", "AXP", "PGR", "BLK", "SYK", "MS", "PLD", "TJX",
    "C", "LMT", "VRTX", "BA", "SCHW", "MDT", "ADP", "DE", "CB", "ADI",
    "REGN", "PANW", "GILD", "BMY", "LRCX", "SBUX", "MU", "KLAC", "NKE", "SO",
    "INTC", "MO", "PLTR", "ANET", "CRWD", "COIN", "PYPL", "ABNB", "SHOP", "SPY",
]


def main() -> int:
    key = os.environ.get("TWELVEDATA_API_KEY", "").strip()
    if not key:
        it.log("TWELVEDATA_API_KEY fehlt – Marktliste übersprungen.")
        return 0
    cfg = it.load_json(it.CONFIG_PATH, {})
    symbols = list(cfg.get("market_symbols") or DEFAULT_SYMBOLS)
    # Aktien aus den Depots kommen automatisch dazu
    for name in ("depot.json", "depot_b.json"):
        for p in it.load_json(de.DATA_DIR / name, {}).get("positions", []):
            if p["ticker"] not in symbols:
                symbols.append(p["ticker"])

    de.CREDITS_PER_MINUTE = 6
    td = de.TwelveData(key)
    try:
        td.quotes(symbols)
    except Exception as err:  # Teilergebnis trotzdem speichern
        it.log(f"Abbruch beim Abrufen: {err} – speichere, was bisher da ist.")
    quotes = {k: v for k, v in td.quote_cache.items() if v}

    items = []
    for rank, sym in enumerate(symbols, 1):
        q = quotes.get(sym)
        if not q:
            continue
        price = it.to_float(str(q.get("close", "")))
        prev = it.to_float(str(q.get("previous_close", "")))
        items.append({
            "symbol": sym,
            "name": q.get("name") or sym,
            "exchange": q.get("exchange", ""),
            "currency": q.get("currency", "USD"),
            "price": price,
            "change": round(price - prev, 4) if price and prev else None,
            "changePct": round((price / prev - 1) * 100, 2) if price and prev else None,
            "volume": it.to_float(str(q.get("volume", ""))),
            "rank": rank,
            "date": str(q.get("datetime", ""))[:10],
        })
    old = it.load_json(MARKET_PATH, {"items": []})
    if len(items) < len(old.get("items", [])) // 2:
        # Wenig neue Kurse: alte Werte für die fehlenden Aktien behalten
        have = {i["symbol"] for i in items}
        items += [i for i in old["items"] if i["symbol"] not in have]
        items.sort(key=lambda i: i.get("rank", 999))
    if not items:
        it.log("Keine Kurse erhalten.")
        return 1
    it.save_json(MARKET_PATH, {
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "items": items,
    }, pretty=False)
    it.log(f"Marktliste: {len(items)} von {len(symbols)} Aktien gespeichert.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
