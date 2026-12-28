"""Send a phone alert (ntfy) for what is new since the previous dashboard export.

Usage: python notify.py PREV_DIR NEW_DIR
Needs NTFY_TOPIC; APP_URL is opened when the alert is tapped.
"""
import json
import os
import sys
from pathlib import Path

import requests


def load(d, name):
    p = Path(d) / f"{name}.json"
    return json.loads(p.read_text()) if p.exists() else []


def usd(v):
    return f"${v / 1e6:.1f}M" if v >= 1e6 else f"${v / 1e3:.0f}k"


def main(prev, new):
    old_f4 = {r["accession"] for r in load(prev, "form4")}
    old_cl = {r["ticker"] for r in load(prev, "clusters")}
    old_house = {(r["link"], r["ticker"], r["traded"]) for r in load(prev, "house")}
    old_f13 = {r["link"] for r in load(prev, "f13")}
    old_watch = {b["link"] for w in load(prev, "watch") for b in w["buys"]}

    f4 = [r for r in load(new, "form4") if r["accession"] not in old_f4]
    cl = [r for r in load(new, "clusters") if r["ticker"] not in old_cl]
    house = [r for r in load(new, "house") if (r["link"], r["ticker"], r["traded"]) not in old_house]
    f13 = [r for r in load(new, "f13") if r["link"] not in old_f13]
    watch = [(w["name"], b) for w in load(new, "watch") for b in w["buys"] if b["link"] not in old_watch]

    lines = [f"WATCHLIST {name} | {b['ticker']} | {usd(b['value'])} | ${b['price']:,.2f}" for name, b in watch]
    for c in cl[:5]:
        lines.append(f"CLUSTER {c['ticker']}: {c['insiders']} insiders, {usd(c['total'])}")
    for r in sorted(f4, key=lambda r: -r["value"])[:5]:
        lines.append(f"{r['insider']} | {r['ticker']} | {usd(r['value'])} | ${r['price']:,.2f}")
    for r in house[:3]:
        lines.append(f"Rep. {r['member']} | {r['ticker']} | {usd(r['value_low'])}+")
    if f13:
        funds = sorted({r["fund"] for r in f13})
        lines.append(f"New 13F: {', '.join(funds)} ({len(f13)} buys)")
    counts = (f"{len(watch)} watchlist, " if watch else "") + f"{len(cl)} new clusters, {len(f4)} Form 4 buys, {len(house)} House, {len(f13)} 13F"
    title = f"Insider tracker: {counts}"
    body = "\n".join(lines) or "Nothing new since the last run."
    print(title, body, sep="\n")

    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        print("NTFY_TOPIC not set, no alert sent")
        return
    headers = {"Title": title, "Tags": "chart_with_upwards_trend"}
    if os.environ.get("APP_URL"):
        headers["Click"] = os.environ["APP_URL"]
    if watch:
        headers["Priority"] = "high"
    elif not (cl or f4 or house or f13):
        headers["Priority"] = "low"
    requests.post(f"https://ntfy.sh/{topic}", data=body.encode(), headers=headers, timeout=30).raise_for_status()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
