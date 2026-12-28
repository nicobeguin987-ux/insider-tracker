"""Insider tracker: SEC Form 4 open-market buys, House PTR purchases, quarterly 13F buys.

Usage:
    python tracker.py --days 30          # backfill / report the last N days
    python tracker.py                    # daily run: everything new since the last run
    python tracker.py --force-13f        # also report the latest 13Fs even if already seen

The SEC contact is read from the EDGAR_IDENTITY environment variable and never printed.
"""
import argparse
import datetime as dt
import io
import json
import os
import re
import sqlite3
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pdfplumber
import requests
from edgar import Company, get_filings, set_identity

MIN_USD = 250_000
CLUSTER_INSIDERS = 3
CLUSTER_DAYS = 30
FUNDS_13F = {1067983: "Berkshire Hathaway", 1423053: "Citadel Advisors", 1536411: "Duquesne Family Office"}
# Tech investors: their 13F adds and any open-market buy (code P, any size) they report on Form 4.
TECH_FUNDS = {
    1777813: "Atreides (Gavin Baker)", 1541617: "Altimeter (Brad Gerstner)", 1562087: "Thiel Macro (Peter Thiel)",
    1167483: "Tiger Global", 1135730: "Coatue", 1747057: "D1 Capital", 1387322: "Whale Rock", 1798849: "Durable Capital",
    1061165: "Lone Pine", 2045724: "Situational Awareness", 1697748: "ARK Invest", 1602189: "Dragoneer",
    1569049: "Light Street",
}
FUNDS_13F.update(TECH_FUNDS)
WATCH_PEOPLE = {
    1494730: "Elon Musk", 1043298: "Jeff Bezos", 1211060: "Peter Thiel", 1715450: "Chamath Palihapitiya",
    1160077: "Marc Andreessen", 1775157: "Brad Gerstner",
}
# People with no SEC filer ID yet, matched by name on Form 4s (every word must appear).
WATCH_NAMES = {"Palmer Luckey": ["palmer", "luckey"]}

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
REPORTS = ROOT / "reports"
HOUSE_PDFS = DATA / "house_pdfs"  # downloaded, untrusted: parsed as data only
HOUSE_BASE = "https://disclosures-clerk.house.gov/public_disc"


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def usd(x):
    return f"${x:,.0f}"


# ---------------------------------------------------------------- storage

def open_db():
    DATA.mkdir(exist_ok=True)
    db = sqlite3.connect(DATA / "tracker.db")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS f4_seen (accession TEXT PRIMARY KEY, filing_date TEXT);
        CREATE TABLE IF NOT EXISTS f4_buys (
            accession TEXT PRIMARY KEY, filing_date TEXT, insider_cik TEXT, insider TEXT,
            role TEXT, ticker TEXT, issuer TEXT, first_date TEXT, last_date TEXT,
            shares REAL, value REAL, link TEXT);
        CREATE TABLE IF NOT EXISTS house_seen (doc_id TEXT PRIMARY KEY, filing_date TEXT);
        CREATE TABLE IF NOT EXISTS f13_seen (accession TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
    """)
    return db


def meta_get(db, k):
    row = db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row[0] if row else None


def meta_set(db, k, v):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))


# ---------------------------------------------------------------- Form 4

def role_of(owner):
    if owner.is_officer and owner.officer_title:
        return owner.officer_title
    if owner.is_director:
        return "Director"
    if owner.is_ten_pct_owner:
        return "10% owner"
    return "Other"


def parse_form4(filing):
    """Return one aggregated open-market purchase (code P) for the filing, or None."""
    f4 = filing.obj()
    trades = f4.market_trades
    if trades is None or len(trades) == 0 or "Code" not in trades.columns:
        return None
    buys = trades[(trades["Code"] == "P") & (trades["AcquiredDisposed"] == "A")]
    buys = buys[(buys["Shares"].fillna(0) > 0) & (buys["Price"].fillna(0) > 0)]
    if buys.empty:
        return None
    ticker = (f4.issuer.ticker or "").strip().upper()
    if not ticker or ticker in ("NONE", "N/A"):
        return None
    owner = f4.reporting_owners.owners[0]
    shares = float(buys["Shares"].sum())
    value = float((buys["Shares"] * buys["Price"]).sum())
    dates = sorted(str(d)[:10] for d in buys["Date"])
    return dict(accession=filing.accession_no, filing_date=str(filing.filing_date),
                insider_cik=str(owner.cik), insider=owner.name, role=role_of(owner),
                ticker=ticker, issuer=f4.issuer.name, first_date=dates[0], last_date=dates[-1],
                shares=shares, value=value, link=filing.homepage_url)


def scan_form4(db, start, end):
    filings = get_filings(form="4", filing_date=f"{start}:{end}")
    if filings is None:
        return
    seen = {r[0] for r in db.execute("SELECT accession FROM f4_seen")}
    todo = [f for f in filings if f.form == "4" and f.accession_no not in seen]
    log(f"Form 4: {len(todo)} new filings to read ({start} to {end})")
    done = errors = 0
    t0 = time.time()
    with ThreadPoolExecutor(10) as ex:
        futs = {ex.submit(parse_form4, f): f for f in todo}
        for fut in as_completed(futs):
            f = futs[fut]
            try:
                buy = fut.result()
            except Exception:
                errors += 1  # left unseen so the next run retries it
                continue
            if buy:
                db.execute("INSERT OR REPLACE INTO f4_buys VALUES (:accession,:filing_date,:insider_cik,"
                           ":insider,:role,:ticker,:issuer,:first_date,:last_date,:shares,:value,:link)", buy)
            db.execute("INSERT OR IGNORE INTO f4_seen VALUES (?,?)", (f.accession_no, str(f.filing_date)))
            done += 1
            if done % 500 == 0:
                db.commit()
                log(f"  {done}/{len(todo)} read, {time.time() - t0:.0f}s")
    db.commit()
    log(f"Form 4: read {done}, errors {errors}")


def form4_lines(db, start):
    rows = db.execute("SELECT insider, role, ticker, value, shares, link FROM f4_buys "
                      "WHERE filing_date>=? AND value>=? ORDER BY value DESC", (start, MIN_USD)).fetchall()
    return [f"{who} ({role}) | {t} | {usd(v)} | ${v / s:,.2f} | {link}"
            for who, role, t, v, s, link in rows if link]


def find_clusters(db, start):
    """Tickers where >= 3 distinct insiders bought (any size) within a 30-day span ending on/after start."""
    by_ticker = defaultdict(list)
    for row in db.execute("SELECT ticker, insider_cik, insider, role, last_date, value, shares, link FROM f4_buys"):
        by_ticker[row[0]].append(row)
    out = []
    for t, rows in by_ticker.items():
        rows.sort(key=lambda r: r[4])
        best = None
        for i, end_row in enumerate(rows):
            end = dt.date.fromisoformat(end_row[4])
            if end < dt.date.fromisoformat(start):
                continue
            win = [r for r in rows[:i + 1] if (end - dt.date.fromisoformat(r[4])).days < CLUSTER_DAYS]
            if len({r[1] for r in win}) >= CLUSTER_INSIDERS and (not best or len(win) > len(best)):
                best = win
        if best:
            out.append((t, best))
    out.sort(key=lambda c: -len({r[1] for r in c[1]}))
    return out


def clusters(db, start):
    lines = []
    for t, win in find_clusters(db, start):
        n = len({r[1] for r in win})
        lines.append(f"CLUSTER {t}: {n} insiders, {usd(sum(r[5] for r in win))} total, "
                     f"{win[0][4]} to {win[-1][4]}")
        for _, _, who, role, d, v, s, link in win:
            if link:
                lines.append(f"  {who} ({role}) | {t} | {usd(v)} | ${v / s:,.2f} | {link}")
    return lines


# ---------------------------------------------------------------- House PTRs

# A transaction starts on the line holding "<type> <tx date> <notification date> $<low>";
# the asset's "(TICKER) [XX]" sits on that line or wraps onto the next ones.
ROW = re.compile(
    r"^(?P<pre>.*?)\s(?P<tx>P|S|E)(?: \(partial\))?\s+(?P<d1>\d{1,2}/\d{1,2}/\d{4})\s+"
    r"\d{1,2}/\d{1,2}/\d{4}\s+\$(?P<lo>[\d,]+)", re.M)
TICKER = re.compile(r"\((?P<tick>[A-Z][A-Z0-9.\-]{0,6})\)")
ASSET_TYPE = re.compile(r"\[(?P<type>[A-Z]{2})\]")
PRICE = re.compile(r"(?:price of|at|@)\s*\$\s?([\d,]+\.\d{2})|\$\s?([\d,]+\.\d{2})\s*(?:per share|/share)", re.I)
OWNER = {"SP": "spouse", "DC": "dependent", "JT": "joint"}


def house_index(year):
    r = requests.get(f"{HOUSE_BASE}/financial-pdfs/{year}FD.zip", timeout=60,
                     headers={"User-Agent": "insider-tracker"})
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        root = ET.fromstring(z.read(f"{year}FD.xml").decode("utf-8-sig"))
    for m in root:
        if m.findtext("FilingType") != "P":
            continue
        name = " ".join(x for x in (m.findtext("Prefix"), m.findtext("First"), m.findtext("Last")) if x)
        yield dict(doc_id=m.findtext("DocID"), name=name, state=m.findtext("StateDst"),
                   filed=dt.datetime.strptime(m.findtext("FilingDate"), "%m/%d/%Y").date(), year=year)


def parse_ptr(pdf_path):
    with pdfplumber.open(pdf_path) as pdf:
        text = "\n".join(p.extract_text() or "" for p in pdf.pages)
    if not text.strip():
        return None  # scanned paper filing, no text layer
    text = re.sub(r"\[\s*([A-Z]{2})\s*\]", r"[\1]", text)
    rows = list(ROW.finditer(text))
    out = []
    for i, m in enumerate(rows):
        if m.group("tx") != "P":
            continue
        block = text[m.start():rows[i + 1].start() if i + 1 < len(rows) else len(text)]
        asset = block.split("\nF ")[0]  # stop before the "Filing status" detail lines
        tick, kind = TICKER.search(asset), ASSET_TYPE.search(asset)
        if not tick or (kind and kind.group("type") == "OP"):  # no ticker, or an options position
            continue
        price = PRICE.search(block)
        pre = m.group("pre").strip()
        owner = pre.split()[0] if pre.split() and pre.split()[0] in OWNER else None
        out.append(dict(ticker=tick.group("tick"), owner=OWNER.get(owner), date=m.group("d1"),
                        low=int(m.group("lo").replace(",", "")),
                        price=(price.group(1) or price.group(2)) if price else None))
    return out


def scan_house(db, start, report_all):
    HOUSE_PDFS.mkdir(parents=True, exist_ok=True)
    seen = {r[0] for r in db.execute("SELECT doc_id FROM house_seen")}
    years = sorted({start.year, dt.date.today().year})
    reports = [r for y in years for r in house_index(y) if r["filed"] >= start]
    if not report_all:
        reports = [r for r in reports if r["doc_id"] not in seen]
    log(f"House: {len(reports)} PTRs to read")
    lines, scanned, rows = [], [], []
    for r in sorted(reports, key=lambda r: r["filed"]):
        url = f"{HOUSE_BASE}/ptr-pdfs/{r['year']}/{r['doc_id']}.pdf"
        path = HOUSE_PDFS / f"{r['doc_id']}.pdf"
        if not path.exists():
            resp = requests.get(url, timeout=60, headers={"User-Agent": "insider-tracker"})
            if resp.status_code != 200:
                continue  # not posted yet, retried next run
            path.write_bytes(resp.content)
            time.sleep(0.3)
        try:
            trades = parse_ptr(path)
        except Exception:
            continue
        db.execute("INSERT OR IGNORE INTO house_seen VALUES (?,?)", (r["doc_id"], str(r["filed"])))
        if trades is None:
            scanned.append(f"{r['name']} ({r['state']}) | scanned paper report, not machine-readable | {url}")
            rows.append(dict(kind="paper", member=r["name"], state=r["state"], filed=str(r["filed"]), link=url))
            continue
        for t in trades:
            if t["low"] < MIN_USD:
                continue
            who = f"Rep. {r['name']} ({r['state']})" + (f" [{t['owner']}]" if t["owner"] else "")
            price = f"${t['price']}" if t["price"] else "price n/a"
            lines.append((t["low"], f"{who} | {t['ticker']} | {usd(t['low'])}+ | {price} | {url}"))
            rows.append(dict(kind="trade", member=r["name"], state=r["state"], filed=str(r["filed"]),
                             owner=t["owner"] or "self", ticker=t["ticker"], traded=t["date"],
                             value_low=t["low"], price=float(t["price"].replace(",", "")) if t["price"] else None,
                             link=url))
    db.commit()
    return [l for _, l in sorted(lines, reverse=True)], scanned, rows


# ---------------------------------------------------------------- 13F

def latest_two_13f(cik):
    by_period = {}
    for f in Company(cik).get_filings(form="13F-HR"):
        if f.form != "13F-HR":
            continue
        period = str(f.period_of_report)
        by_period.setdefault(period, f)  # newest first, keep latest filing per period
        if len(by_period) == 2:
            break
    periods = sorted(by_period, reverse=True)
    return [by_period[p] for p in periods]


def holdings(filing):
    tbl = filing.obj().infotable
    tbl = tbl[(tbl["PutCall"].fillna("") == "") & (tbl["Type"] == "Shares")]
    g = tbl.groupby("Cusip").agg(Ticker=("Ticker", "first"), Issuer=("Issuer", "first"),
                                 Shares=("SharesPrnAmount", "sum"), Value=("Value", "sum"))
    return g


def f13_buys(fund, fs):
    """New or added positions of at least MIN_USD in the latest 13F vs the prior quarter, largest first."""
    cur = fs[0]
    now = holdings(cur)
    prev = holdings(fs[1]) if len(fs) > 1 else None
    period = str(cur.period_of_report)
    quarter = f"Q{(int(period[5:7]) - 1) // 3 + 1} {period[:4]}"
    buys = []
    for cusip, h in now.iterrows():
        if not h["Shares"] or not h["Ticker"] or str(h["Ticker"]) == "nan":
            continue
        price = h["Value"] / h["Shares"]
        before = prev.loc[cusip, "Shares"] if prev is not None and cusip in prev.index else 0
        added = h["Shares"] - before
        if added <= 0 or added * price < MIN_USD:
            continue
        buys.append(dict(fund=fund, kind="new" if before == 0 else "add", quarter=quarter,
                         filed=str(cur.filing_date), ticker=str(h["Ticker"]), issuer=str(h["Issuer"]),
                         shares_added=float(added), value=float(added * price), price=float(price),
                         link=cur.homepage_url))
    return sorted(buys, key=lambda b: -b["value"])


def scan_13f(db, start, force):
    lines = []
    seen = {r[0] for r in db.execute("SELECT accession FROM f13_seen")}
    for cik, fund in FUNDS_13F.items():
        try:
            fs = latest_two_13f(cik)
        except Exception as e:
            log(f"13F {fund}: {e}")
            continue
        if not fs:
            continue
        cur = fs[0]
        new = cur.accession_no not in seen and cur.filing_date >= start
        if not (new or force):
            continue
        lines += [f"{b['fund']} ({b['kind']}, {b['quarter']}) | {b['ticker']} | {usd(b['value'])} | "
                  f"${b['price']:,.2f} q-end | {b['link']}" for b in f13_buys(fund, fs)]
        db.execute("INSERT OR IGNORE INTO f13_seen VALUES (?)", (cur.accession_no,))
    db.commit()
    return lines


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, help="report the last N days (backfill)")
    ap.add_argument("--force-13f", action="store_true")
    args = ap.parse_args()

    if not os.environ.get("EDGAR_IDENTITY"):
        sys.exit("EDGAR_IDENTITY is not set")
    set_identity(os.environ["EDGAR_IDENTITY"])
    db = open_db()
    today = dt.date.today()
    last = meta_get(db, "last_run")
    if args.days:
        start = today - dt.timedelta(days=args.days)
    elif last:
        start = dt.date.fromisoformat(last)
    else:
        start = today - dt.timedelta(days=3)

    scan_form4(db, start, today)
    house, scanned, _ = scan_house(db, start, report_all=bool(args.days))
    f13 = scan_13f(db, start, args.force_13f)
    f4 = form4_lines(db, str(start))
    cl = clusters(db, str(start))
    meta_set(db, "last_run", str(today))
    db.commit()

    out = [f"# Insider tracker: {start} to {today}", "",
           f"Format: WHO | TICKER | $ | PRICE | LINK. Minimum {usd(MIN_USD)}.", "",
           f"## Clusters ({CLUSTER_INSIDERS}+ insiders buying within {CLUSTER_DAYS} days, any size) [{len([l for l in cl if l.startswith('CLUSTER')])}]",
           *(cl or ["none"]), "",
           f"## Form 4 open-market buys (code P) [{len(f4)}]", *(f4 or ["none"]), "",
           f"## House purchases (bottom of range) [{len(house)}]", *(house or ["none"]), "",
           f"## 13F buys (new or added positions vs prior quarter) [{len(f13)}]",
           *(f13 or ["no new 13F from Berkshire, Citadel or Duquesne in this window"]), ""]
    if scanned:
        out += [f"## House reports filed on paper, not parsed [{len(scanned)}]", *scanned, ""]
    report = "\n".join(out)
    REPORTS.mkdir(exist_ok=True)
    path = REPORTS / f"{today}.md"
    path.write_text(report)
    print(report)
    summary = dict(report=str(path), clusters=len([l for l in cl if l.startswith("CLUSTER")]),
                   form4=len(f4), house=len(house), f13=len(f13))
    (DATA / "last_summary.json").write_text(json.dumps(summary))


if __name__ == "__main__":
    main()
