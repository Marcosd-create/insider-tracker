#!/usr/bin/env python3
"""
Insider-Tracker
===============
Holt neue Form-4-Meldungen (Insider-Trades) direkt von SEC EDGAR,
filtert Käufe am offenen Markt (Transaktionscode "P") und schickt
Benachrichtigungen per E-Mail und/oder ntfy-Push.

Läuft per GitHub Actions alle 15 Minuten. Nutzt nur die Python-Standardbibliothek.

Umgebungsvariablen (als GitHub-Secrets hinterlegen):
  SEC_USER_AGENT  Pflicht. Format: "Name kontakt@mail.de" (verlangt die SEC)
  SMTP_USER       optional, z. B. deine Gmail-Adresse
  SMTP_PASS       optional, App-Passwort für SMTP_USER
  SMTP_HOST       optional, Standard: smtp.gmail.com
  SMTP_PORT       optional, Standard: 465
  MAIL_TO         optional, Empfänger (Standard: SMTP_USER)
  NTFY_TOPIC      optional, geheimer Themenname in der ntfy-App
  NTFY_SERVER     optional, Standard: https://ntfy.sh
  SITE_URL        optional, Adresse deiner Webseite (für Links in Nachrichten)
"""
from __future__ import annotations

import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "data" / "state.json"
TRADES_PATH = ROOT / "docs" / "data" / "trades.json"
STATUS_PATH = ROOT / "docs" / "data" / "status.json"

FEED_URL = (
    "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4"
    "&company=&dateb=&owner=include&start={start}&count=100&output=atom"
)
ATOM = "{http://www.w3.org/2005/Atom}"
FORM_TYPES = {"4", "4/A"}
MAX_FEED_PAGES = 20          # max. 2.000 Feed-Einträge pro Lauf
FIRST_RUN_PAGES = 2          # beim allerersten Lauf nur die neuesten 200
REQUEST_PAUSE = 0.15         # SEC erlaubt max. 10 Anfragen pro Sekunde
RECENT_KEEP = 600            # so viele zuletzt gesehene Meldungsnummern merken

TYPE_LABELS = {"P": "Kauf", "S": "Verkauf"}

DEFAULT_CONFIG = {
    "min_value_usd": 100000,
    "notify_min_value_usd": 250000,
    "include_sales": False,
    "skip_10b5_1_plans": False,
    "watch_owners": [],
    "watch_tickers": [],
    "max_trades_stored": 1000,
}


# --------------------------------------------------------------------------- #
# Hilfsfunktionen
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    print(msg, flush=True)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, data, pretty: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=1 if pretty else None)
    path.write_text(text + "\n", encoding="utf-8")


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update({k: v for k, v in load_json(CONFIG_PATH, {}).items() if not k.startswith("_")})
    return cfg


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def sort_key(trade: dict) -> datetime:
    return parse_dt(trade.get("filed")) or datetime.min.replace(tzinfo=timezone.utc)


def fetch(url: str, retries: int = 4) -> bytes:
    """Lädt eine URL von der SEC – mit Pause und Wiederholungen."""
    ua = os.environ.get("SEC_USER_AGENT", "").strip()
    if not ua:
        sys.exit("Fehler: SEC_USER_AGENT fehlt (Format: 'Name kontakt@mail.de').")
    delay = 2.0
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            time.sleep(REQUEST_PAUSE)
            return data
        except urllib.error.HTTPError as err:
            if err.code in (403, 429, 500, 502, 503, 504) and attempt < retries - 1:
                log(f"  SEC antwortet {err.code}, neuer Versuch in {delay:.0f}s …")
                time.sleep(delay)
                delay *= 2
                continue
            raise
        except urllib.error.URLError:
            if attempt < retries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            raise
    raise RuntimeError("unreachable")


# --------------------------------------------------------------------------- #
# 1) Feed mit den neuesten Meldungen lesen
# --------------------------------------------------------------------------- #
def parse_feed(xml_bytes: bytes) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    entries = []
    for entry in root.findall(f"{ATOM}entry"):
        title = (entry.findtext(f"{ATOM}title") or "").strip()
        cat = entry.find(f"{ATOM}category")
        form = (cat.get("term", "") if cat is not None else "").strip()
        if not form:
            form = title.split(" - ", 1)[0].strip()
        match = re.search(r"accession-number=(\d{10}-\d{2}-\d{6})", entry.findtext(f"{ATOM}id") or "")
        link = entry.find(f"{ATOM}link")
        href = link.get("href", "") if link is not None else ""
        if not match or not href:
            continue
        entries.append({
            "accession": match.group(1),
            "form": form,
            "updated": (entry.findtext(f"{ATOM}updated") or "").strip(),
            "index_url": href,
        })
    return entries


def collect_new_filings(state: dict) -> tuple[list[dict], dict]:
    """Geht den Feed von neu nach alt durch, bis bekannte Meldungen kommen."""
    seen = set(state.get("recent", []))
    last_dt = parse_dt(state.get("last_seen"))
    max_pages = MAX_FEED_PAGES if last_dt else FIRST_RUN_PAGES

    new: dict[str, dict] = {}
    all_new_accessions: list[str] = []
    newest = last_dt
    reached_known = False

    for page in range(max_pages):
        entries = parse_feed(fetch(FEED_URL.format(start=page * 100)))
        if not entries:
            break
        for e in entries:
            dt = parse_dt(e["updated"])
            if e["accession"] in seen or (last_dt and dt and dt < last_dt):
                reached_known = True
                continue
            if dt and (newest is None or dt > newest):
                newest = dt
            if e["accession"] not in all_new_accessions:
                all_new_accessions.append(e["accession"])
            if e["form"] in FORM_TYPES:
                new.setdefault(e["accession"], e)
        if reached_known or len(entries) < 100:
            break
    else:
        if last_dt:
            log(f"Warnung: mehr als {max_pages * 100} neue Feed-Einträge – ältere wurden übersprungen.")

    new_state = {
        "last_seen": newest.isoformat() if newest else state.get("last_seen"),
        "recent": (all_new_accessions + state.get("recent", []))[:RECENT_KEEP],
    }
    filings = sorted(new.values(), key=lambda e: e["updated"])
    return filings, new_state


# --------------------------------------------------------------------------- #
# 2) Einzelne Form-4-Meldung auswerten
# --------------------------------------------------------------------------- #
def filing_txt_url(index_url: str, accession: str) -> str:
    return f"{index_url.rsplit('/', 1)[0]}/{accession}.txt"


def extract_ownership_xml(raw: bytes) -> bytes | None:
    for m in re.finditer(rb"<XML>(.*?)</XML>", raw, re.S | re.I):
        chunk = m.group(1).strip()
        if b"<ownershipDocument" in chunk:
            return chunk
    return None


def val(node: ET.Element | None, path: str) -> str:
    if node is None:
        return ""
    el = node.find(path)
    if el is None:
        return ""
    inner = el.find("value")
    target = inner if inner is not None else el
    return (target.text or "").strip()


def is_true(s: str) -> bool:
    return s.strip().lower() in ("1", "true")


def to_float(s: str) -> float | None:
    try:
        return float(s.replace(",", "").replace("$", ""))
    except (ValueError, AttributeError):
        return None


def parse_form4(xml_bytes: bytes, meta: dict) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    issuer = val(root, "issuer/issuerName")
    ticker = val(root, "issuer/issuerTradingSymbol").upper()

    owners, roles = [], []
    for ro in root.findall("reportingOwner"):
        name = val(ro, "reportingOwnerId/rptOwnerName")
        if name:
            owners.append(name)
        rel = ro.find("reportingOwnerRelationship")
        if rel is None:
            continue
        if is_true(val(rel, "isOfficer")):
            roles.append(val(rel, "officerTitle") or "Officer")
        if is_true(val(rel, "isDirector")):
            roles.append("Director")
        if is_true(val(rel, "isTenPercentOwner")):
            roles.append("10%-Eigentümer")
        if is_true(val(rel, "isOther")):
            roles.append(val(rel, "otherText") or "Sonstige")
    roles = list(dict.fromkeys(roles))
    plan = is_true(val(root, "aff10b5One"))

    groups: dict[str, dict] = {}
    for tx in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = val(tx, "transactionCoding/transactionCode").upper()
        if code not in TYPE_LABELS:
            continue
        shares = to_float(val(tx, "transactionAmounts/transactionShares")) or 0.0
        price = to_float(val(tx, "transactionAmounts/transactionPricePerShare")) or 0.0
        g = groups.setdefault(code, {"shares": 0.0, "value": 0.0, "dates": [], "after": None})
        g["shares"] += shares
        g["value"] += shares * price
        date = val(tx, "transactionDate")
        if date:
            g["dates"].append(date[:10])
        after = to_float(val(tx, "postTransactionAmounts/sharesOwnedFollowingTransaction"))
        if after is not None:
            g["after"] = after

    trades = []
    for code, g in groups.items():
        if g["shares"] <= 0:
            continue
        pct = None
        if g["after"] is not None:
            before = g["after"] - g["shares"] if code == "P" else g["after"] + g["shares"]
            if before > 0:
                raw_pct = (g["shares"] / before) * 100 * (1 if code == "P" else -1)
                pct = round(raw_pct, 1 if abs(raw_pct) >= 1 else 3)
        dates = sorted(g["dates"])
        trades.append({
            "id": f"{meta['accession']}-{code}",
            "accession": meta["accession"],
            "form": meta.get("form", "4"),
            "filed": meta.get("updated", ""),
            "trade_date": dates[0] if dates else "",
            "trade_date_end": dates[-1] if dates else "",
            "ticker": ticker,
            "issuer": issuer,
            "owners": owners,
            "roles": roles,
            "type": code,
            "label": TYPE_LABELS[code],
            "shares": round(g["shares"]),
            "value": round(g["value"], 2),
            "avg_price": round(g["value"] / g["shares"], 4) if g["shares"] else 0,
            "shares_after": round(g["after"]) if g["after"] is not None else None,
            "position_change_pct": pct,
            "new_position": g["after"] is not None and code == "P" and g["after"] - g["shares"] <= 0,
            "plan_10b5_1": plan,
            "url": meta.get("index_url", ""),
        })
    return trades


# --------------------------------------------------------------------------- #
# 3) Filtern
# --------------------------------------------------------------------------- #
def is_watched(trade: dict, cfg: dict) -> bool:
    names = " | ".join(trade["owners"]).upper()
    if any(w.strip().upper() in names for w in cfg["watch_owners"] if w.strip()):
        return True
    return trade["ticker"] in {t.strip().upper() for t in cfg["watch_tickers"]}


def keep_trade(trade: dict, cfg: dict) -> bool:
    if trade["type"] == "S" and not (cfg["include_sales"] or trade["watched"]):
        return False
    if cfg["skip_10b5_1_plans"] and trade["plan_10b5_1"] and not trade["watched"]:
        return False
    return trade["watched"] or trade["value"] >= cfg["min_value_usd"]


def should_notify(trade: dict, cfg: dict) -> bool:
    return trade["watched"] or trade["value"] >= cfg["notify_min_value_usd"]


# --------------------------------------------------------------------------- #
# 4) Benachrichtigen
# --------------------------------------------------------------------------- #
def fmt_usd(v: float) -> str:
    if v >= 1e9:
        return f"{v / 1e9:.2f}".replace(".", ",") + " Mrd. $"
    if v >= 1e6:
        return f"{v / 1e6:.1f}".replace(".", ",") + " Mio. $"
    return f"{v:,.0f}".replace(",", ".") + " $"


def fmt_num(v: float) -> str:
    return f"{v:,.0f}".replace(",", ".")


def fmt_price(v: float) -> str:
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " $"


def describe(trade: dict) -> str:
    owner = " / ".join(trade["owners"]) or "Unbekannt"
    roles = ", ".join(trade["roles"])
    head = f"{'🟢 KAUF' if trade['type'] == 'P' else '🔴 VERKAUF'}  {trade['ticker'] or '?'} ({trade['issuer']})"
    if trade["watched"]:
        head = "⭐ " + head
    pos = ""
    if trade["new_position"]:
        pos = " · neue Position"
    elif trade["position_change_pct"] is not None:
        p = trade["position_change_pct"]
        pos = f" · Position {p:+.{1 if abs(p) >= 1 else 3}f} %".replace(".", ",")
    lines = [
        head,
        f"{owner}{' – ' + roles if roles else ''}",
        f"{fmt_num(trade['shares'])} Aktien à {fmt_price(trade['avg_price'])} = {fmt_usd(trade['value'])}{pos}",
        f"Handelstag: {trade['trade_date']} · gemeldet: {trade['filed'][:10]}"
        + (" · 10b5-1-Plan (vorab geplant)" if trade["plan_10b5_1"] else ""),
        trade["url"],
    ]
    return "\n".join(lines)


def send_email(trades: list[dict], site_url: str) -> None:
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    if not (user and password):
        return
    to = os.environ.get("MAIL_TO", "").strip() or user
    host = os.environ.get("SMTP_HOST", "").strip() or "smtp.gmail.com"
    port = int(os.environ.get("SMTP_PORT", "").strip() or 465)

    top = trades[0]
    if len(trades) == 1:
        subject = f"Insider-{top['label']}: {top['ticker']} – {fmt_usd(top['value'])}"
    else:
        subject = f"{len(trades)} neue Insider-Trades (größter: {top['ticker']}, {fmt_usd(top['value'])})"
    body = "\n\n".join(describe(t) for t in trades)
    if site_url:
        body += f"\n\nAlle Trades: {site_url}"
    body += "\n\nKeine Anlageberatung. Daten: SEC EDGAR, Form 4."

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    msg.set_content(body)
    with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)
    log(f"E-Mail gesendet ({len(trades)} Trades).")


def send_ntfy(trades: list[dict], site_url: str) -> None:
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    server = (os.environ.get("NTFY_SERVER", "").strip() or "https://ntfy.sh").rstrip("/")
    shown = trades[:5]
    body = "\n\n".join(describe(t).rsplit("\n", 1)[0] for t in shown)
    if len(trades) > len(shown):
        body += f"\n\n… und {len(trades) - len(shown)} weitere"
    top = trades[0]
    title = (f"Insider-{top['label']}: {top['ticker']} {fmt_usd(top['value'])}"
             if len(trades) == 1 else f"{len(trades)} neue Insider-Trades")
    headers = {
        "Title": title.encode("latin-1", "replace").decode("latin-1"),
        "Tags": "chart_with_upwards_trend",
        "Priority": "high" if any(t["watched"] for t in trades) else "default",
    }
    click = site_url or (top["url"] if len(trades) == 1 else "")
    if click:
        headers["Click"] = click
    req = urllib.request.Request(f"{server}/{topic}", data=body.encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()
    log(f"Push gesendet ({len(trades)} Trades).")


# --------------------------------------------------------------------------- #
# Hauptablauf
# --------------------------------------------------------------------------- #
def main() -> int:
    cfg = load_config()
    state = load_json(STATE_PATH, {})
    store = load_json(TRADES_PATH, {"trades": []})

    filings, new_state = collect_new_filings(state)
    log(f"{len(filings)} neue Form-4-Meldungen gefunden.")

    found: list[dict] = []
    errors = 0
    for f in filings:
        try:
            raw = fetch(filing_txt_url(f["index_url"], f["accession"]))
            xml = extract_ownership_xml(raw)
            if not xml:
                continue
            for trade in parse_form4(xml, f):
                trade["watched"] = is_watched(trade, cfg)
                if keep_trade(trade, cfg):
                    found.append(trade)
        except Exception as err:  # eine kaputte Meldung soll den Lauf nicht stoppen
            errors += 1
            log(f"  Fehler bei {f['accession']}: {err}")

    known = {t["id"] for t in store.get("trades", [])}
    added = [t for t in found if t["id"] not in known]
    if added:
        merged = sorted(added + store.get("trades", []), key=sort_key, reverse=True)
        save_json(TRADES_PATH, {"trades": merged[: cfg["max_trades_stored"]]}, pretty=False)
    save_json(STATE_PATH, new_state)
    save_json(STATUS_PATH, {
        "last_check": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "new_filings": len(filings),
        "new_trades": len(added),
        "errors": errors,
    })
    log(f"{len(added)} neue Trades gespeichert, {errors} Fehler.")

    to_notify = sorted(
        (t for t in added if should_notify(t, cfg)),
        key=lambda t: (not t["watched"], -t["value"]),
    )
    notify_failed = False
    if to_notify:
        site_url = os.environ.get("SITE_URL", "").strip()
        for sender in (send_email, send_ntfy):
            try:
                sender(to_notify, site_url)
            except Exception as err:
                notify_failed = True
                log(f"Benachrichtigung fehlgeschlagen ({sender.__name__}): {err}")
    return 1 if notify_failed else 0


if __name__ == "__main__":
    sys.exit(main())
