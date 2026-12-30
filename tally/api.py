# tally/api.py - Claude API calls from a cost log your scripts write, and which credit grant paid for each.
"""Rows for Claude API calls, and `tally credits`.

The log named by `api_log` holds one JSON object per call: id, at, job, step, batch, model, tier, input,
cached, cache_write, cache_write_1h, output, price (dollars), result, session. It holds no prompts or keys.
The API does not report credit balances, so what is left of a grant is its entered amount less these prices."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import time

from .store import CONFIG, ZONE, clean, lines_of, ts

KIND = "API call"
TOKENS = ("input", "cached", "cache_write", "cache_write_1h", "output")
OTHER = "not a grant"  # purchased credit, or whatever pays once the grants are used up


def log_path() -> str:
    return os.path.expanduser(CONFIG.get("api_log") or "")


def calls(path) -> list:
    """The log's calls, oldest first. A call written twice counts once; an unusable line stops the read."""
    found = {}
    for number, line in enumerate(lines_of(path), 1):
        if not line.strip():
            continue
        try:
            c = json.loads(line)
            c = dict(c, when=ts(c["at"]), price=float(c["price"]), **{k: int(c.get(k) or 0) for k in TOKENS})
            found[c["id"]] = c
        except (ValueError, KeyError, TypeError) as e:
            raise ValueError(f"line {number} is not a call record ({type(e).__name__}: {e})") from None
    return sorted(found.values(), key=lambda c: (c["when"], str(c["id"])))


def day(text) -> float:
    at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return (at if at.tzinfo else at.replace(tzinfo=ZONE)).timestamp()


def spend(found, grants) -> list:
    """Charge each call to the live grant that expires first, noting the names on the call. Returns the grants
    with what is left of each. `used` is what the log never saw, such as spending before it began."""
    left = [dict(g, left=float(g["amount"]) - float(g.get("used") or 0), start=day(g["from"]) if g.get("from") else 0,
                 end=day(g["expires"])) for g in grants]
    left.sort(key=lambda g: g["end"])
    for c in found:
        due, paid = c["price"], []
        for g in left:
            if due > 0 and g["left"] > 0 and g["start"] <= c["when"] < g["end"]:
                take = min(due, g["left"])
                g["left"], due = g["left"] - take, due - take
                paid.append(g["name"])
        if due > 1e-9:
            paid.append(OTHER)
        c["grant"] = " + ".join(paid)
    return left


def parse(path):
    """One row for each job, step, model, and tier of a batch, or of a day for calls sent one at a time."""
    found = calls(path)
    grants = CONFIG.get("grants") or []
    spend(found, grants)
    groups = {}
    for c in found:
        sent = c.get("batch") or f"{datetime.fromtimestamp(c['when'], ZONE):%Y-%m-%d}"
        key = tuple(clean(v or "", 80) for v in (sent, c.get("job"), c.get("step"), c.get("model"), c.get("tier")))
        groups.setdefault(key, []).append(c)
    for (sent, job, step, model, tier), group in groups.items():
        bad = sum(c.get("result", "ok") != "ok" for c in group)
        paid = " + ".join(dict.fromkeys(n for c in group for n in c["grant"].split(" + ") if n)) if grants else ""
        yield {"id": ":".join(("api", sent, job, step, model, tier)), "kind": KIND, "by": "Claude API", "start": group[0]["when"],
               "end": group[-1]["when"], "job": job, "what": [step or job or "API call"], "breakdown": [], "thread": "", "repo": "", "env": "",
               "model": model, "tier": tier, "calls": len(group), "price": round(sum(c["price"] for c in group), 6),
               **{k: sum(c[k] for c in group) for k in TOKENS}, "grant": paid, "session": clean(group[0].get("session") or "", 80),
               "result": f"{bad} of {len(group)} not ok" if bad else "ok", "v": 1}


def credits() -> int:
    """`tally credits`: what is left of each entered grant, and what the logged calls cost."""
    path = log_path()
    if not path:
        print("No `api_log` in the settings, so no API cost is known. See docs/settings.md.")
        return 1
    try:
        found = calls(path) if Path(path).exists() else []
        left = spend(found, CONFIG.get("grants") or [])
    except (ValueError, KeyError, TypeError) as e:
        print(f"tally: {path}: {clean(e, 300)}")
        return 1
    now = time.time()
    month = datetime.now(ZONE).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    print(f"{len(found)} API calls logged: ${sum(c['price'] for c in found):.2f} in all, "
          f"${sum(c['price'] for c in found if c['when'] >= month):.2f} this month")
    if left:
        print(f"\n{'grant':<28}{'amount':>10}{'left':>10}  expires")
    for g in left:
        days = int((g["end"] - now) // 86400)
        print(f"{g['name'][:27]:<28}{'${:.2f}'.format(float(g['amount'])):>10}{'${:.2f}'.format(max(0, g['left'])):>10}  "
              f"{datetime.fromtimestamp(g['end'], ZONE):%m/%d/%Y} ({'expired' if now >= g['end'] else f'{days} days'})")
    other = sum(c["price"] for c in found if OTHER in c["grant"])
    if left and other:
        print(f"Calls costing ${other:.2f} went past the grants, at least in part.")
    print("\nAn estimate: entered amounts less the logged cost. The billing page of the Claude Console is the record.")
    return 0
