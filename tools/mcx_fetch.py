#!/usr/bin/env python3
"""Fetch MCX gold and silver last traded prices and write mcx.json.

Source: MCX India's own quote feed (the same endpoint the MCX "Get Quote"
page calls). MCX blocks plain requests and datacentre IPs with Akamai, so
this uses curl_cffi with Chrome TLS impersonation.

Writes mcx.json next to this script's parent directory (repo root) unless
--out is given.
"""
import argparse
import datetime as dt
import json
import re
import sys

from curl_cffi import requests

BASE = "https://www.mcxindia.com"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# symbol -> (display name, unit label shown to readers, get-quote path segment)
SYMBOLS = [
    ("GOLD", "Gold", "per 10 g", "FUTCOM"),
    ("SILVER", "Silver", "per 1 kg", "FUTCOM"),
]

HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
}


def parse_dotnet_date(value):
    """MCX returns dates as /Date(1797009659893)/ (epoch ms, UTC)."""
    if not value:
        return None
    m = re.search(r"\((\d+)", str(value))
    if not m:
        return None
    ms = int(m.group(1))
    if ms <= 0:
        return None
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc).astimezone(IST)


def expiries_for(session, symbol, instrument):
    url = f"{BASE}/en/market-data/get-quote/{instrument}/{symbol}/"
    page = session.get(url, timeout=30).text
    block = re.search(r'id="future-expiry".*?</select>', page, re.S)
    if not block:
        return []
    return [e.strip() for e in re.findall(r"<option[^>]*>([^<]{4,20})</option>", block.group(0))]


def quote_for(session, symbol, expiry):
    r = session.get(
        f"{BASE}/GetQuote",
        params={"Commodity": symbol, "Expiry": expiry, "culture": "en"},
        headers=HEADERS,
        timeout=25,
    )
    r.raise_for_status()
    payload = r.json()
    rows = payload.get("Data") or []
    if not rows:
        raise RuntimeError(f"no quote row for {symbol} {expiry}")
    row = rows[0]
    return row, parse_dotnet_date((payload.get("Summary") or {}).get("AsOn"))


def load_days(path):
    """Carry the per-session high/low we have already seen, so a later run can
    report the previous session's high and low from MCX's own numbers."""
    try:
        with open(path) as fh:
            prev = json.load(fh)
        days = prev.get("days") or {}
        return days if isinstance(days, dict) else {}
    except Exception:
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="mcx.json")
    args = ap.parse_args()

    session = requests.Session(impersonate="chrome")
    quotes = []
    for symbol, name, unit_label, instrument in SYMBOLS:
        exps = expiries_for(session, symbol, instrument)
        if not exps:
            print(f"skip {symbol}: no expiries listed", file=sys.stderr)
            continue
        expiry = exps[0]  # nearest expiry
        row, as_on = quote_for(session, symbol, expiry)
        ltp = row.get("LTP")
        prev = row.get("PreviousClose")
        if not ltp or ltp <= 0:
            print(f"skip {symbol}: no traded price", file=sys.stderr)
            continue
        quotes.append({
            "symbol": symbol,
            "name": name,
            "expiry": row.get("ExpiryDate") or expiry,
            "ltp": float(ltp),
            "prev_close": float(prev) if prev else None,
            "change": float(row.get("AbsoluteChange") or 0),
            "change_pct": float(row.get("PercentChange") or 0),
            "unit": unit_label,
            "quote_unit": (row.get("PriceQuoteUnit") or "").strip(),
            "open": row.get("Open"),
            "high": row.get("High"),
            "low": row.get("Low"),
            "volume": row.get("Volume"),
            "open_interest": row.get("OpenInterest"),
            "as_of": as_on.isoformat() if as_on else None,
        })

    if not quotes:
        print("no quotes fetched, not writing output", file=sys.stderr)
        return 1

    # MCX's public quote feed has no previous-day high/low of its own. Keep each
    # symbol's session high and low as we see it, then report the last completed
    # session's high and low as PDH/PDL. Per symbol: never mix gold with silver.
    days = load_days(args.out)
    today = dt.datetime.now(IST).date().isoformat()
    for q in quotes:
        sym_days = days.setdefault(q["symbol"], {})
        if not isinstance(sym_days, dict):
            sym_days = days[q["symbol"]] = {}
        d = (q.get("as_of") or "")[:10] or today
        rec = sym_days.setdefault(d, {})
        if q.get("high"):
            rec["high"] = max(rec.get("high", 0), float(q["high"]))
        if q.get("low"):
            rec["low"] = min(rec.get("low", float("inf")), float(q["low"]))
        days[q["symbol"]] = dict(sorted(sym_days.items())[-10:])
        prior = [k for k in days[q["symbol"]] if k < today]
        prev_day = days[q["symbol"]][prior[-1]] if prior else {}
        q["pdh"] = prev_day.get("high")
        q["pdl"] = prev_day.get("low")
        q["pd_date"] = prior[-1] if prior else None

    doc = {
        "source": "MCX India quote feed",
        "source_url": f"{BASE}/en/market-data/get-quote/FUTCOM/GOLD/",
        "fetched_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "days": days,
        "quotes": quotes,
    }
    with open(args.out, "w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    print(json.dumps(doc, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
