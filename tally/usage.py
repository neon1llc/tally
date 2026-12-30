# tally/usage.py - `tally usage`: tokens by thread and model since a moment, with model changes inside a thread.
"""A thread can change model partway, and its helpers can run on another. Rows read from session logs are one
per turn, so they are simply added up. A cloud thread's row is a running total for each model, written again as
the thread goes on: what it used since a moment is its newest total less the last total written before then."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import json

from .costs import price_of
from .store import OUT, RECORDS, UNKNOWN, ZONE, count_once, dur, moment

COUNTS = ("input", "cached", "cache_write", "output")
TURNS = ("session turn", "subagent", "Codex turn", "API call")


def versions(path) -> dict:
    """Every stored copy of each cloud thread row, oldest first, beside the newest copy of every row."""
    newest, copies = {}, defaultdict(list)
    if path.exists():
        with path.open("rb") as f:
            for raw in f:
                try:
                    r = json.loads(raw)
                    newest[r["id"]] = r
                except (ValueError, KeyError, TypeError):
                    continue
                if r.get("kind") == "cloud thread":
                    copies[r["id"]].append(r)
    return newest, copies


def fresh(r) -> dict:
    """A row's counts with input as new tokens only: a turn's input includes what it wrote to the cache."""
    got = {k: r[k] for k in COUNTS if isinstance(r.get(k), (int, float))}
    if r.get("kind") != "cloud thread" and "input" in got:
        got["input"] -= got.get("cache_write", 0)
    return got


def cloud_since(copies, since, others=None) -> tuple:
    """What a cloud thread's model used after `since`: (counts, price, the total it is measured from, a note).
    The base is the last copy whose thread had not worked past `since`. `others` is when the thread's totals for
    its other models were last written before `since`: a model with no total then had used nothing by then."""
    last = copies[-1]
    base = next((c for c in reversed(copies) if c["end"] <= since), None)
    if base is None and last["start"] >= since:
        return fresh(last), last.get("price"), None, ""
    if base is None and others:
        return fresh(last), last.get("price"), others, f"since its total of {datetime.fromtimestamp(others, ZONE):%m/%d %I:%M %p}"
    if base is None:
        return fresh(last), last.get("price"), None, "no total from before; includes earlier work"
    now, then = fresh(last), fresh(base)
    used = {k: now[k] - then.get(k, 0) for k in now}
    price = last["price"] - base["price"] if all(isinstance(c.get("price"), (int, float)) for c in (last, base)) else None
    return used, price, base["end"], f"since its total of {datetime.fromtimestamp(base['end'], ZONE):%m/%d %I:%M %p}"


def usage(newest, copies, since) -> list:
    """One line per thread, model, effort and kind of worker, biggest output first."""
    groups = defaultdict(lambda: dict(rows=0, time=0.0, price=0.0, priced=True, note="", first=None, last=None))
    told = defaultdict(float)  # cloud session -> when any of its models' totals was last written before `since`
    for held in copies.values():
        for c in held:
            if c["end"] <= since and c.get("session"):
                told[c.get("session")] = max(told[c.get("session")], c["end"])
    for r in count_once(list(newest.values())):
        kind = r.get("kind")
        if kind == "cloud thread":
            if r["end"] <= since or r["id"] not in copies:
                continue
            used, price, _, note = cloud_since(copies[r["id"]], since, told.get(r.get("session")))
            if not any(used.get(k) for k in COUNTS):
                continue
            spent, begun = None, max(r["start"], since)
        elif kind in TURNS and r["start"] >= since:
            used, price, note, spent, begun = fresh(r), price_of(r), "", r["end"] - r["start"], r["start"]
        else:
            continue
        who = "helper" if kind == "subagent" else "API" if kind == "API call" else r.get("location") or ""
        g = groups[(r.get("thread") or r.get("job") or UNKNOWN, r.get("model") or UNKNOWN, r.get("effort") or "", who)]
        g["rows"] += 1
        g["time"] += spent or 0
        g["note"] = note or g["note"]
        g["first"], g["last"] = min(g["first"] or begun, begun), max(g["last"] or r["end"], r["end"])
        for k in COUNTS:
            g[k] = g.get(k, 0) + used.get(k, 0)
        g["price"], g["priced"] = g["price"] + (price or 0), g["priced"] and price is not None
    return sorted(([*key, g] for key, g in groups.items()), key=lambda x: -x[-1].get("output", 0))


def show(lines, since) -> str:
    clock = lambda at: f"{datetime.fromtimestamp(at, ZONE):%I:%M %p}"
    out = [f"Tokens by thread and model since {datetime.fromtimestamp(since, ZONE):%m/%d/%Y %I:%M %p}",
           f"{'thread':<42}{'model':<20}{'effort':<8}{'where':<8}{'rows':>5}{'first':>10}{'last':>10}{'time':>9}{'input':>10}{'cached':>12}{'written':>10}{'output':>9}{'price':>9}"]
    totals = defaultdict(lambda: defaultdict(float))
    for thread, model, effort, who, g in lines:
        out.append(f"{thread[:41]:<42}{model.replace('claude-', '')[:19]:<20}{effort[:7]:<8}{who[:7]:<8}{g['rows']:>5}{clock(g['first']):>10}{clock(g['last']):>10}"
                   f"{dur(g['time']) if g['time'] else '':>9}{g.get('input', 0):>10,}{g.get('cached', 0):>12,}{g.get('cache_write', 0):>10,}{g.get('output', 0):>9,}"
                   f"{'$%.2f' % g['price'] if g['priced'] else '':>9}" + (f"  {g['note']}" if g["note"] else ""))
        for k in (*COUNTS, "price"):
            totals[model][k] += g.get(k, 0)
    out.append("\nBy model")
    for model, t in sorted(totals.items(), key=lambda x: -x[1]["output"]):
        out.append(f"{model.replace('claude-', ''):<42}{'':<51}{'':>19}{t['input']:>10,.0f}{t['cached']:>12,.0f}{t['cache_write']:>10,.0f}{t['output']:>9,.0f}{'$%.2f' % t['price']:>9}")
    out.append("price: the tokens at list price; a comparison, not a bill. A cloud thread has no time: it is open far longer than it works.")
    return "\n".join(out)


def main(argv) -> int:
    p = argparse.ArgumentParser(prog="tally usage", description="Tokens by thread and model since a moment, so a thread that changed model, and its helpers, each show on their own line.")
    p.add_argument("--since", type=moment, required=True, metavar="'YYYY-MM-DD HH:MM'")
    p.add_argument("--json", action="store_true", help="the same lines as JSON")
    a = p.parse_args(argv)
    lines = usage(*versions(OUT / RECORDS), a.since)
    if a.json:
        print(json.dumps([dict(thread=t, model=m, effort=e, where=w, **{k: v for k, v in g.items() if k != "priced"}) for t, m, e, w, g in lines]))
    else:
        print(show(lines, a.since) if lines else "Nothing recorded since then.")
    return 0
