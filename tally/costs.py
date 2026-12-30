"""tally/costs.py - What a finished job cost in time, output tokens, and list price, alone and with its redos."""
from __future__ import annotations

from collections import Counter

from .outcomes import FIRST, FIXED, STRONGER, is_job
from .store import CONFIG


def time_of(r) -> int:
    """A cloud thread is open far longer than it works; only its model time is known."""
    return r.get("model_time") or None if r["kind"] == "cloud thread" else r["end"] - r["start"]


def output_of(r) -> int | None:
    return r["output"] if isinstance(r.get("output"), (int, float)) else None


def price_of(r, prices=CONFIG.get("prices") or {}) -> float | None:
    """The job's tokens at the list prices in the settings: dollars for a million tokens of input, five-minute
    and one-hour cache writes, cache reads, and output. None without a price or a count, or when a longer prompt has its own price ("name over 100000")
    and the job had prompts on both sides."""
    if r.get("kind") in ("cloud thread", "API call") and isinstance(r.get("price"), (int, float)):
        return r["price"]  # what the thread itself gives, each request at its own rate
    name, use = r.get("model") or "", [r.get(k) for k in ("input", "cache_write", "cache_write_1h", "cached", "output")]
    if not all(isinstance(n, (int, float)) for n in use):
        return None
    rate = next((k for k in prices if " over " not in k and k in name), None)
    for limit in (int(k.rsplit(" ", 1)[1]) for k in prices if rate and k.startswith(f"{rate} over ")):
        if r.get("ctx_peak") is None or r["ctx_peak"] > limit >= r["ctx_start"]:
            return None
        rate = f"{rate} over {limit}" if r["ctx_start"] > limit else rate
    if not rate:
        return None
    fresh, write, hour, *rest = use
    if r.get("kind") != "cloud thread":  # a turn's input holds what it wrote to the cache; a thread's total does not
        fresh -= write
    return sum(n * p for n, p in zip((fresh, write - hour, hour, *rest), prices[rate])) / 1e6


def full_costs(records) -> dict:
    """Job id -> ((time alone, with redos), the same for output tokens, and for price) for each job with a known outcome. The
    redos are the jobs that made the fixes in `repaired_by`, and theirs in turn. A job that directly repaired several
    is split evenly between them. A value is None when it cannot be known."""
    jobs = {r["id"]: r for r in records if is_job(r) and not r.get("void")}
    makers = {}
    for r in sorted(jobs.values(), key=lambda r: r["start"]):
        for c in r.get("commits") or []:
            makers.setdefault(c.split()[0][:7], r["id"])
    fixers = {}  # job -> the jobs that directly repaired it; None stands for a fix that no recorded job made
    for i, r in jobs.items():
        own = {c.split()[0][:7] for c in r.get("commits") or []}
        fixers[i] = list(dict.fromkeys(m for sha in r.get("repaired_by") or [] if sha not in own and (m := makers.get(sha)) != i))
    split = Counter(m for found in fixers.values() for m in found)

    def visit(i, seen, after):
        seen.add(i)
        for m in fixers[i]:
            if m and m not in seen:
                visit(m, seen, after)
        after.append(i)

    found = {}
    for i, r in jobs.items():
        if r.get("outcome") not in (FIRST, FIXED, STRONGER):
            continue
        after = []
        visit(i, set(), after)
        place = {x: n for n, x in enumerate(reversed(after))}  # each job before its fixes, but for a cycle
        share = Counter({i: 1})
        for x in place:
            for m in fixers[x]:
                if m and place[m] > place[x]:
                    share[m] += share[x] / split[m]
        lost = any(None in fixers[x] for x in place)
        costs = []
        for measure in (time_of, output_of, price_of):
            values = {x: measure(jobs[x]) for x in place}
            full = None if lost or None in values.values() else sum(min(1, share[x]) * v for x, v in values.items())
            costs.append((values[i], full))
        found[i] = tuple(costs)
    return found
