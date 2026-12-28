"""Write the dashboard's data files (rolling last 30 days) to data/dashboard/*.json.

Run after tracker.py:  python export_dashboard.py
"""
import datetime as dt
import json
import os

import yfinance as yf
from edgar import set_identity

import tracker

WINDOW_DAYS = 30
OUT = tracker.DATA / "dashboard"
F13_CACHE = tracker.DATA / "f13_cache.json"


def check_flag(price, value):
    # Code P filings that are probably not open-market common stock, or a typo in the filing.
    if price > 5_000:
        return "check filing: price over $5,000"
    if value >= 1_000_000_000:
        return "check filing: over $1B"
    return ""


def form4_rows(db, start):
    rows = db.execute("SELECT filing_date, insider, role, ticker, issuer, value, shares, first_date, last_date, link "
                      "FROM f4_buys WHERE filing_date>=? AND value>=? ORDER BY value DESC",
                      (str(start), tracker.MIN_USD)).fetchall()
    return [dict(accession=link.rsplit("/", 1)[-1].replace("-index.html", ""), filed=f, insider=who, role=role,
                 ticker=t, issuer=iss, value=round(v, 2), price=round(v / s, 2), shares=s,
                 traded=d1 if d1 == d2 else f"{d1} to {d2}", flag=check_flag(v / s, v), link=link)
            for f, who, role, t, iss, v, s, d1, d2, link in rows if link]


def cluster_rows(db, start):
    issuers = dict(db.execute("SELECT ticker, issuer FROM f4_buys"))
    summary, buys = [], []
    for t, win in tracker.find_clusters(db, str(start)):
        summary.append(dict(ticker=t, issuer=issuers.get(t, ""), insiders=len({r[1] for r in win}),
                            buys=len(win), total=round(sum(r[5] for r in win), 2),
                            first=win[0][4], last=win[-1][4]))
        for _, _, who, role, d, v, s, link in win:
            if link:
                buys.append(dict(ticker=t, insider=who, role=role, traded=d, value=round(v, 2),
                                 price=round(v / s, 2), link=link))
    return summary, buys


def f13_rows():
    cache = json.loads(F13_CACHE.read_text()) if F13_CACHE.exists() else {}
    rows, fresh = [], {}
    for cik, fund in tracker.FUNDS_13F.items():
        fs = tracker.latest_two_13f(cik)
        if not fs:
            continue
        acc = fs[0].accession_no
        fresh[acc] = cache.get(acc) or tracker.f13_buys(fund, fs)
        rows += fresh[acc]
    F13_CACHE.write_text(json.dumps(fresh))
    return sorted(rows, key=lambda r: -r["value"])


def watch_rows(db, start, f13):
    # One entry per watched person or fund: Form 4 buys of any size, plus the fund's largest 13F adds.
    watched = {**{c: (n, "person") for c, n in tracker.WATCH_PEOPLE.items()},
               **{c: (n, "fund") for c, n in tracker.TECH_FUNDS.items()}}
    buys = {}
    for f, cik, who, role, t, iss, v, s, d1, d2, link in db.execute(
            "SELECT filing_date, insider_cik, insider, role, ticker, issuer, value, shares, first_date, last_date, link "
            "FROM f4_buys WHERE filing_date>=? ORDER BY filing_date DESC", (str(start),)):
        key = int(cik) if cik and int(cik) in watched else next(
            (n for n, words in tracker.WATCH_NAMES.items() if all(w in who.lower() for w in words)), None)
        if key is not None and link:
            buys.setdefault(key, []).append(dict(filed=f, insider=who, role=role, ticker=t, issuer=iss,
                                                      value=round(v, 2), price=round(v / s, 2),
                                                      traded=d1 if d1 == d2 else f"{d1} to {d2}", link=link))
    watched.update({n: (n, "person") for n in tracker.WATCH_NAMES})
    out = []
    for cik, (name, kind) in watched.items():
        adds = [r for r in f13 if r["fund"] == name][:8]
        out.append(dict(name=name, kind=kind, cik=cik, buys=buys.get(cik, []), f13=adds,
                        quarter=adds[0]["quarter"] if adds else "",
                        profile=f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}" if isinstance(cik, int)
                        else "https://www.sec.gov/edgar/search/#/q=" + "%20".join(tracker.WATCH_NAMES[cik])))
        if not isinstance(cik, int):
            out[-1]["cik"] = None
    return out


def yahoo(t):
    return t.strip().upper().replace(".", "-").replace("/", "-")


def prices(files):
    # Daily closes for every ticker shown, from its earliest filing date, plus SPY for comparison.
    since = {}
    def want(t, d):
        if t and d:
            since[t] = min(since.get(t, d), d)
    for r in files["form4"] + files["house"]:
        want(r["ticker"], r["filed"])
    for c in files["clusters"]:
        want(c["ticker"], c["last"])
    for w in files["watch"]:
        for r in w["buys"] + w["f13"]:
            want(r["ticker"], r["filed"])
    others = [r for r in files["f13"] if r["fund"] != "Citadel Advisors"]
    for r in files["f13"][:400] + others:
        want(r["ticker"], r["filed"])
    if not since:
        return {}
    start = min(since.values())
    syms = sorted({yahoo(t) for t in since} | {"SPY"})
    df = yf.download(syms, start=start, progress=False, auto_adjust=True, threads=True)["Close"]
    dates = [d.strftime("%Y-%m-%d") for d in df.index]
    series = {}
    for t in since:
        col = df.get(yahoo(t))
        if col is None or col.notna().sum() == 0:
            continue
        series[t] = [None if v != v else round(float(v), 4) for v in col]
    spy = [None if v != v else round(float(v), 4) for v in df["SPY"]]
    return dict(dates=dates, spy=spy, series=series)


def main():
    set_identity(os.environ["EDGAR_IDENTITY"])
    db = tracker.open_db()
    start = dt.date.today() - dt.timedelta(days=WINDOW_DAYS)
    OUT.mkdir(parents=True, exist_ok=True)
    _, _, house = tracker.scan_house(db, start, report_all=True)
    clusters, cluster_buys = cluster_rows(db, start)
    files = {
        "form4": form4_rows(db, start),
        "clusters": clusters,
        "cluster_buys": cluster_buys,
        "house": [r for r in house if r["kind"] == "trade" and r["value_low"] >= tracker.MIN_USD],
        "house_paper": [r for r in house if r["kind"] == "paper"],
        "f13": f13_rows(),
    }
    files["watch"] = watch_rows(db, start, files["f13"])
    files["prices"] = prices(files)
    files["meta"] = dict(updated=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), since=str(start))
    for name, rows in files.items():
        (OUT / f"{name}.json").write_text(json.dumps(rows))
        print(f"{name}: {len(rows) if isinstance(rows, list) else 1} rows")
    prune_house_pdfs(db, start)


def prune_house_pdfs(db, start):
    # PDFs filed before the window are never read again.
    old = {d for d, f in db.execute("SELECT doc_id, filing_date FROM house_seen") if f < str(start)}
    for path in tracker.HOUSE_PDFS.glob("*.pdf"):
        if path.stem in old:
            path.unlink()


if __name__ == "__main__":
    main()
