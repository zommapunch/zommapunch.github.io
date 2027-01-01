#!/usr/bin/env python3
"""Fetch MCX prices and the MCX instrument list, and write mcx.json.

Two sources, one fetcher.

1. MCX India's own quote feed (the same endpoint the MCX "Get Quote" page
   calls), for gold and silver. MCX blocks plain requests and datacentre IPs
   with Akamai, so this uses curl_cffi with Chrome TLS impersonation.
2. Fyers, behind FYERS_ENABLED and a token, for everything MCX India does not
   serve here: the instrument list for every MCX contract, a quote for any
   instrument on demand, and history. The list comes from Fyers' own symbol
   master (public, no token) rather than a list written by hand.

Fyers is on demand, never polled. Its Standard plan allows 50 quote requests a
minute and 5,000 a day, so the master is fetched once a day for the list and a
quote or history call happens only for an instrument someone actually opens.

Writes mcx.json next to this script's parent directory (repo root) unless
--out is given.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.parse
import urllib.request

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

# ---- Fyers, behind FYERS_ENABLED -------------------------------------------------
# Same switch and same variables as the depth recorder's flagged source: off by
# default, and every call goes through fyers_get, which refuses before it dials.
FY_MASTER_URL = "https://public.fyers.in/sym_details/MCX_COM.csv"
FY_API = "https://api-t1.fyers.in/api/v3"
FY_ENABLED = os.environ.get("FYERS_ENABLED", "").strip().lower() in ("1", "true", "yes")
FY_CID = os.environ.get("FYERS_CLIENT_ID", "").strip()
FY_TOKEN = os.environ.get("FYERS_ACCESS_TOKEN", "").strip()
FY_BATCH = 50            # Standard plan's per-request symbol limit
FY_STALE_AFTER_S = 300   # in session, a quote older than this is not live


class FyersDisabled(RuntimeError):
    pass


def fyers_get(path, params=None, timeout=20):
    if not FY_ENABLED:
        raise FyersDisabled("FYERS_ENABLED is off")
    if not FY_CID or not FY_TOKEN:
        raise FyersDisabled("token stale, needs login")
    url = FY_API + path
    if params:
        url += "?" + urllib.parse.urlencode(params, safe=":,")
    req = urllib.request.Request(url, headers={
        "Authorization": "%s:%s" % (FY_CID, FY_TOKEN),
        "Accept": "application/json",
        "User-Agent": "zommaedge-mcx/1",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = {}
        if e.code in (401, 403) or body.get("code") in (-8, -15, -16, -17):
            raise FyersDisabled("token stale, needs login (http %s, code %s)"
                                % (e.code, body.get("code")))
        raise
    if body.get("s") == "error":
        raise RuntimeError("fyers error: %s" % (body.get("message") or body))
    return body


def fy_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_master(text):
    """Rows from MCX_COM.csv. No header; 21 columns, the last three reserved.

    1 Fytoken  2 Symbol Details  3 Exchange instrument type  4 Minimum lot size
    5 Tick size  6 ISIN  7 Trading Session  8 Last update date  9 Expiry date
    10 Symbol ticker  11 Exchange  12 Segment  13 Scrip code
    14 Underlying symbol  15 Underlying scrip code  16 Strike price
    17 Option type  18 Underlying FyToken
    """
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        f = line.split(",")
        if len(f) < 18:
            continue
        row = {
            "fytoken": f[0].strip(),
            "name": f[1].strip(),
            "lot": fy_num(f[3]),
            "tick": fy_num(f[4]),
            "session": f[6].strip(),
            "last_update": f[7].strip(),
            "expiry": fy_num(f[8]),
            "ticker": f[9].strip(),
            "underlying": f[13].strip(),
            "strike": fy_num(f[15]),
            "option_type": f[16].strip(),
        }
        if not row["ticker"].startswith("MCX:"):
            continue
        row["kind"] = ("OPT" if row["option_type"] in ("CE", "PE")
                       else "FUT" if row["ticker"].endswith("FUT") else "OTHER")
        out.append(row)
    return out


def session_windows(session):
    """'0900-2355|1815-1915:' -> [[540, 1435], [1095, 1155]] minutes of day."""
    spans = []
    for part in (session or "").replace("|", ";").split(";"):
        part = part.strip().rstrip(":").strip()
        if "-" not in part:
            continue
        a, b = part.split("-", 1)
        if len(a) == 4 and len(b) == 4 and a.isdigit() and b.isdigit():
            spans.append([int(a[:2]) * 60 + int(a[2:]), int(b[:2]) * 60 + int(b[2:])])
    return spans


def in_session(row, now=None):
    """Whether now (IST) is inside the instrument's own session, from the master."""
    now = now or dt.datetime.now(IST)
    mins = now.hour * 60 + now.minute
    for a, b in session_windows(row.get("session")):
        if a <= mins < b:
            return True
    return False


def load_master(cache_dir, force=False):
    """The instrument list, fetched at most once a day. Public: needs no token.

    The master carries its own last-update date, so a file that has not
    refreshed says so instead of passing for a fresh list.
    """
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, "mcx_master.csv")
    meta_path = os.path.join(cache_dir, "mcx_master.json")
    today = dt.datetime.now(IST).strftime("%Y-%m-%d")
    meta = {}
    if os.path.exists(meta_path):
        try:
            meta = json.load(open(meta_path, encoding="utf-8"))
        except Exception:
            meta = {}
    if (not force) and meta.get("fetched_on") == today and os.path.exists(path):
        return parse_master(open(path, encoding="utf-8").read()), meta
    req = urllib.request.Request(FY_MASTER_URL, headers={"User-Agent": "zommaedge-mcx/1"})
    with urllib.request.urlopen(req, timeout=60) as r:
        text = r.read().decode("utf-8", "replace")
    open(path, "w", encoding="utf-8").write(text)
    rows = parse_master(text)
    last = rows[0]["last_update"] if rows else None
    meta = {
        "fetched_on": today,
        "fetched_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "bytes": len(text.encode("utf-8")),
        "rows": len(rows),
        "last_update": last,
        "unchanged": meta.get("last_update") == last,
    }
    json.dump(meta, open(meta_path, "w", encoding="utf-8"), indent=1)
    return rows, meta


def fy_asof(tt):
    if not tt:
        return None
    return dt.datetime.fromtimestamp(int(tt), IST).isoformat(timespec="seconds")


def fyers_quote(tickers, master=None, now=None):
    """Quotes for named MCX tickers, batched at the plan's 50 a request.

    A quote outside the instrument's own session is the last traded price, and
    says so. The API does not tell you the market is closed: it returns tt, the
    time of the last trade, so that time travels with every row and the row is
    labelled closed, or stale when it is in session and the last trade is old.
    """
    tickers = [t if t.startswith("MCX:") else "MCX:" + t for t in tickers]
    by_ticker = {r["ticker"]: r for r in (master or [])}
    rows = []
    for i in range(0, len(tickers), FY_BATCH):
        body = fyers_get("/quotes", {"symbols": ",".join(tickers[i:i + FY_BATCH])})
        for item in body.get("d") or []:
            v = item.get("v") or {}
            sym = item.get("n") or v.get("symbol")
            ref = by_ticker.get(sym, {})
            lp, prev = fy_num(v.get("lp")), fy_num(v.get("prev_close_price"))
            tt = v.get("tt")
            row = {
                "ticker": sym,
                "name": ref.get("name"),
                "lp": lp,
                "ch": fy_num(v.get("ch")),
                "chp": fy_num(v.get("chp")),
                "prev_close": prev,
                "open": fy_num(v.get("open_price")),
                "high": fy_num(v.get("high_price")),
                "low": fy_num(v.get("low_price")),
                "atp": fy_num(v.get("atp")),
                "bid": fy_num(v.get("bid")),
                "ask": fy_num(v.get("ask")),
                "volume": v.get("volume"),
                "as_of": fy_asof(tt),
                "tt": tt,
                "session": ref.get("session"),
                "in_session": in_session(ref, now) if ref else None,
                "src": "fyers",
            }
            if not lp:
                row["nodepth"] = True
            elif row["in_session"] is False:
                row["market"] = "closed - last traded price"
            elif tt:
                age = (now or dt.datetime.now(IST)).timestamp() - int(tt)
                if age > FY_STALE_AFTER_S:
                    row["stale"] = True
                    row["quote_age_s"] = int(age)
            rows.append(row)
    return rows


def fyers_history(ticker, resolution="15", days=30, continuous=True):
    """Candles for one instrument, chunked inside the documented limits.

    Per request: 100 days for resolutions from 1 to 240 minutes, 366 days for
    1D/1W/1M. Those limits are documented for symbols across exchanges with no
    MCX carve-out; that is a documented reading, not a measured one, until a
    token exists to try it.
    """
    ticker = ticker if ticker.startswith("MCX:") else "MCX:" + ticker
    per = 366 if str(resolution).upper() in ("D", "1D", "W", "1W", "M", "1M") else 100
    end = dt.datetime.now(IST)
    start = end - dt.timedelta(days=days)
    bars, cursor = [], start
    while cursor < end:
        stop = min(cursor + dt.timedelta(days=per), end)
        params = {
            "symbol": ticker, "resolution": str(resolution), "date_format": "1",
            "range_from": cursor.strftime("%Y-%m-%d"),
            "range_to": stop.strftime("%Y-%m-%d"),
        }
        if continuous:
            params["cont_flag"] = "1"
        bars.extend(fyers_get("/history", params).get("candles") or [])
        cursor = stop
    seen = {}
    for b in bars:
        if b and len(b) >= 6:
            seen[int(b[0])] = [int(b[0])] + [float(x) for x in b[1:6]]
    return [seen[k] for k in sorted(seen)]


def nearest_contract(master, underlying):
    """The front MCX futures contract for an underlying, from the master."""
    cands = [r for r in master if r["kind"] == "FUT" and r["underlying"] == underlying]
    if not cands:
        return None
    return sorted(cands, key=lambda r: (r.get("expiry") or 0, r["ticker"]))[0]


def fyers_fallback_row(master, symbol, name, unit_label):
    """A GOLD/SILVER row from Fyers, shaped like the MCX India row it replaces."""
    con = nearest_contract(master, symbol)
    if not con:
        return None
    q = fyers_quote([con["ticker"]], master=master)
    if not q or not q[0].get("lp"):
        return None
    f = q[0]
    exp = (dt.datetime.fromtimestamp(int(con["expiry"]), IST).strftime("%d-%b-%Y")
           if con.get("expiry") else None)
    return {
        "symbol": symbol,
        "name": name,
        "expiry": exp,
        "ltp": f["lp"],
        "prev_close": f.get("prev_close"),
        "change": f.get("ch"),
        "change_pct": f.get("chp"),
        "unit": unit_label,
        "quote_unit": con.get("name"),
        "open": f.get("open"),
        "high": f.get("high"),
        "low": f.get("low"),
        "volume": f.get("volume"),
        "open_interest": None,       # not in the documented quote fields
        "as_of": f.get("as_of"),
        "src": "fyers",
        "session": f.get("session"),
        "market": f.get("market"),
        "stale": f.get("stale"),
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
    """The expiry dropdown for one instrument, and why it is empty when it is.

    Returns (list, reason). A refused request and a page with no contracts on it
    both used to come back as an empty list, so a 403 from MCX read as "this
    instrument has no expiries" - an empty field where the truth was a refusal.
    The status code travels back with the answer instead.
    """
    url = f"{BASE}/en/market-data/get-quote/{instrument}/{symbol}/"
    r = session.get(url, timeout=30)
    code = getattr(r, "status_code", None)
    if code is not None and code != 200:
        return [], f"expiries refused {code}"
    page = r.text
    block = re.search(r'id="future-expiry".*?</select>', page, re.S)
    if not block:
        return [], "no expiry dropdown on the page"
    exps = [e.strip() for e in re.findall(r"<option[^>]*>([^<]{4,20})</option>", block.group(0))]
    if not exps:
        return [], "expiry list empty"
    return exps, None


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


def mcx_india_quotes():
    """Gold and silver from MCX India. Returns (quotes, errors).

    curl_cffi is imported here, not at the top: only this source needs the TLS
    stack, so the instrument list and the Fyers source run without it.
    """
    try:
        from curl_cffi import requests
    except ImportError:
        return [], [("*", "curl_cffi missing: the MCX India source cannot run here")]
    session = requests.Session(impersonate="chrome")
    quotes, errors = [], []
    for symbol, name, unit_label, instrument in SYMBOLS:
        try:
            exps, why = expiries_for(session, symbol, instrument)
            if not exps:
                errors.append((symbol, why or "no expiries listed"))
                continue
            expiry = exps[0]  # nearest expiry
            row, as_on = quote_for(session, symbol, expiry)
            ltp = row.get("LTP")
            prev = row.get("PreviousClose")
            if not ltp or ltp <= 0:
                errors.append((symbol, "no traded price"))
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
                "src": "mcx india",
            })
        except Exception as e:
            errors.append((symbol, "%s: %s" % (type(e).__name__, e)))
    return quotes, errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="mcx.json")
    ap.add_argument("--list", action="store_true",
                    help="include the MCX instrument list from the symbol master")
    ap.add_argument("--instruments-only", action="store_true",
                    help="write only the MCX instrument list from the master, no quotes")
    ap.add_argument("--quote", nargs="*", default=[],
                    help="on-demand Fyers quotes for these tickers (e.g. GOLD or MCX:GOLD27FEBFUT)")
    ap.add_argument("--history", help="on-demand Fyers candles for one ticker")
    ap.add_argument("--resolution", default="15")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--per-contract", action="store_true",
                    help="history for this contract only, not the continuous series")
    ap.add_argument("--master-cache", default=".mcx")
    args = ap.parse_args()

    # the list on its own: what the terminal's MCX picker needs, no quote call
    if args.instruments_only:
        rows, meta = load_master(args.master_cache)
        payload = {"master": meta, "instruments": [r for r in rows if r["kind"] == "FUT"]}
        text = json.dumps(payload, indent=1)
        with open(args.out, "w") as fh:
            fh.write(text + "\n")
        print("wrote %s: %d futures, master last update %s"
              % (args.out, len(payload["instruments"]), meta.get("last_update")), file=sys.stderr)
        return 0

    # on demand: one instrument, when someone opens it. Never on the dispatch path.
    if args.quote or args.history:
        try:
            rows, meta = load_master(args.master_cache)
            payload = {"master": meta}
            if args.quote:
                payload["quotes"] = fyers_quote(args.quote, master=rows)
            if args.history:
                payload["ticker"] = args.history
                payload["resolution"] = args.resolution
                payload["bars"] = fyers_history(args.history, args.resolution, args.days,
                                                continuous=not args.per_contract)
        except FyersDisabled as e:
            print(json.dumps({"error": str(e), "state": "no token"}))
            return 3
        print(json.dumps(payload, indent=1))
        return 0

    quotes, errors = mcx_india_quotes()
    for symbol, why in errors:
        print(f"skip {symbol}: {why}", file=sys.stderr)

    # Fyers fills the gap, and only the gap: a symbol MCX India could not price.
    master = None
    if FY_ENABLED and len(quotes) < len(SYMBOLS):
        try:
            master, _meta = load_master(args.master_cache)
        except Exception as e:
            print("master unavailable: %s" % e, file=sys.stderr)
    for symbol, name, unit_label, _instrument in SYMBOLS:
        if any(q["symbol"] == symbol for q in quotes):
            continue
        if master is None:
            continue
        try:
            row = fyers_fallback_row(master, symbol, name, unit_label)
        except FyersDisabled as e:
            print("fyers skipped: %s" % e, file=sys.stderr)
            break
        except Exception as e:
            # A refusal or a bad answer is named and skipped, not left to escape
            # as a traceback: one instrument failing must not decide the run.
            print("fyers failed for %s: %s: %s"
                  % (symbol, type(e).__name__, str(e)[:100]), file=sys.stderr)
            continue
        if row:
            quotes.append(row)
            print("fyers filled %s" % symbol, file=sys.stderr)
        else:
            print("fyers had no contract or no price for %s" % symbol, file=sys.stderr)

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
    if args.list:
        rows, meta = load_master(args.master_cache)
        doc["instruments"] = [r for r in rows if r["kind"] == "FUT"]
        doc["master"] = meta
        print("instrument list: %d futures, master last update %s"
              % (len(doc["instruments"]), meta.get("last_update")), file=sys.stderr)
    with open(args.out, "w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    print(json.dumps(doc, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
