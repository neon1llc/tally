# tally/losses.py - `tally losses`: the time that went to failed and redone work, and the quiet gaps in each thread.
"""`tally losses`: how much of a stretch of work failed, was redone, or stood still, from the record alone."""
import argparse
from collections import defaultdict
from datetime import datetime
import re

from .outcomes import FIX, JOBS
from .store import OUT, RECORDS, UNKNOWN, ZONE, clean, count_once, dur, moment, read_records, span

GAP = 15 * 60  # a thread with nothing recorded for this long counts as quiet
FAILED = re.compile(r"^(fail|error|block|timed out|cancel|not )", re.I)
WORK = {"session turn", "subagent", "Codex turn", "step", "command", "deploy"}


def clip(start, end, since, until) -> tuple:
    return max(start, since), min(end, until)


def overlap(intervals, others) -> int:
    """Seconds of `intervals` that also lie in `others`."""
    return span(intervals) + span(others) - span([*intervals, *others])


def thread_of(r) -> str:
    """The thread's name. Sessions without one stay apart, by their id."""
    name = r.get("thread") or UNKNOWN
    return name if name != UNKNOWN else f"unnamed {str(r.get('session') or r['id'])[:8]}"


def named(records) -> list:
    """The rows with one name for each thread: the name it had last. Its rows keep older names after a new title."""
    last = {}
    for r in sorted(records, key=lambda r: r["end"]):
        if (key := r.get("cloud") or r.get("session")) and r.get("thread") not in (None, "", UNKNOWN) and r.get("kind") in WORK | {"cloud thread"}:
            last[key] = r["thread"]
    return [dict(r, thread=last.get(r.get("cloud") or r.get("session"), r.get("thread"))) for r in records]


def redone(r) -> str:
    """"all" when every commit of the job repairs something, "part" when some do. A step is at most "part": a fix that
    a planned step found and made is that step's work."""
    subjects = [c.split(" ", 1)[-1] for c in r.get("commits") or []] or r.get("subjects") or []
    fixes = sum(bool(FIX.match(s)) for s in subjects)
    return "all" if fixes and fixes == len(subjects) and r["kind"] != "step" else "part" if fixes else ""


def losses(records, since, until, holds=()) -> dict:
    """Everything the table prints. Time is counted once within a thread and added up across threads."""
    rows = [r for r in named(count_once(records)) if r["start"] < until and r["end"] > since and r["end"] > r["start"]]
    work, failed, fixed, partly, items = (defaultdict(list) for _ in range(5))
    for r in rows:
        if r["kind"] not in WORK or r.get("by") == "GitHub Actions" or r.get("end_note"):
            continue
        at, name = clip(r["start"], r["end"], since, until), thread_of(r)
        work[name].append(at)
        kind = redone(r) if r["kind"] in (*JOBS, "step") else ""
        if FAILED.match(str(r.get("result") or "")):
            failed[name].append(at)
            items["failed"].append((at, r))
        elif kind:
            (fixed if kind == "all" else partly)[name].append(at)
            items["redone" if kind == "all" else "partly redone"].append((at, r))
    gaps = []
    for name, times in work.items():
        end = None
        for a, b in sorted(times):
            if end is not None and a - end >= GAP:
                held = overlap([(end, a)], holds) if holds else 0
                gaps.append((a - end - held, held, end, a, name))
            end = max(end or b, b)
    checks = [(clip(r["start"], r["end"], since, until), r) for r in rows if r["kind"] == "CI run" and r["result"] == "failure"]
    return dict(work=work, failed=failed, fixed=fixed, partly=partly, items=items, gaps=sorted(gaps, key=lambda g: -g[0]), checks=checks,
                cloud=[r for r in rows if r["kind"] == "cloud thread"])


def summed(*groups) -> int:
    return sum(span([i for g in groups for i in g.get(name, ())]) for name in {n for g in groups for n in g})


def show(got, since, until, most=12) -> str:
    clock = lambda t: f"{datetime.fromtimestamp(t, ZONE):%I:%M %p}".lstrip("0")
    total = summed(got["work"]) or 1
    low, high = summed(got["failed"], got["fixed"]), summed(got["failed"], got["fixed"], got["partly"])
    out = [f"{datetime.fromtimestamp(since, ZONE):%m/%d/%Y %I:%M %p} to {clock(until)}",
           f"Work recorded: {dur(summed(got['work']))} in {len(got['work'])} thread(s), on {dur(span([i for v in got['work'].values() for i in v]))} of {dur(until - since)} on the clock",
           f"Failed or redone: {dur(low)} to {dur(high)}, {100 * low / total:.0f}% to {100 * high / total:.0f}% of that work",
           f"  failed steps and deploys: {dur(summed(got['failed']))} in {len(got['items']['failed'])}",
           f"  jobs that only repaired:  {dur(summed(got['fixed']))} in {len(got['items']['redone'])}",
           f"  jobs that partly did:     {dur(summed(got['partly']))} in {len(got['items']['partly redone'])} (counted only in the higher figure)",
           f"GitHub runs that failed: {len(got['checks'])}, {dur(sum(b - a for (a, b), _ in got['checks']))} of run time (not in the share)",
           f"Quiet gaps of 15 minutes or more inside a thread: {dur(sum(g[0] for g in got['gaps']))} in {len(got['gaps'])}, besides {dur(sum(g[1] for g in got['gaps']))} on hold",
           "A repair is a job whose commits start with fix, hotfix, or revert: some mend old faults, not work of this stretch."]
    ranked = sorted(((b - a, kind, a, r) for kind, found in got["items"].items() for (a, b), r in found), key=lambda x: -x[0])
    out += ["", "Longest failed or redone:"] if ranked else []
    out += [f"  {dur(t):>8}  {clock(a)}  {kind}  {thread_of(r)}: {clean('; '.join(r.get('what') or []), 110)}" + (f" | {clean(r['reason'], 160)}" if r.get("reason") else "") for t, kind, a, r in ranked[:most]]
    out += ["", "Longest quiet gaps:"] if got["gaps"] else []
    out += [f"  {dur(t):>8}  {clock(a)} to {clock(b)}  {name}" for t, _, a, b, name in got["gaps"][:most]]
    model = defaultdict(float)
    for r in got["cloud"]:
        model[thread_of(r)] += r.get("model_time") or 0
    if model:
        out += ["", "Cloud threads: time the model worked in the whole thread, beside what its rows cover here:"]
        out += [f"  {dur(t):>8}  {dur(span(got['work'].get(name, []))):>8}  {name}" for name, t in sorted(model.items(), key=lambda x: -x[1])]
    out += ["", "A gap may be a wait for an answer, for a check, or for nothing: the record does not say which. Work without a row is not in here."]
    return "\n".join(out)


def main(argv) -> int:
    p = argparse.ArgumentParser(prog="tally losses", description=__doc__)
    p.add_argument("--since", type=moment, metavar="WHEN", help='"YYYY-MM-DD HH:MM"; default 24 hours ago')
    p.add_argument("--until", type=moment, metavar="WHEN", help="the same; default now")
    p.add_argument("--hold", action="append", default=[], metavar="FROM/TO", help="a deliberate pause, counted apart")
    a = p.parse_args(argv)
    until = a.until if a.until is not None else datetime.now().timestamp()
    since = a.since if a.since is not None else until - 86400
    try:
        holds = [(moment(start), moment(end)) for start, end in (h.split("/") for h in a.hold)]
    except (ValueError, argparse.ArgumentTypeError):
        p.error('--hold takes two times, as "YYYY-MM-DD HH:MM/YYYY-MM-DD HH:MM"')
    print(show(losses(read_records(OUT / RECORDS)[0].values(), since, until, holds), since, until))
    return 0
