# tally/report.py - `tally report`: totals by kind, repository and deploy, from the record.
"""`tally report`: totals from the record, without reading any logs."""
import argparse
from collections import defaultdict
from datetime import datetime
from statistics import median
import time

from .costs import full_costs, output_of, time_of
from .outcomes import FIRST, FIXED, STRONGER, is_job
from .store import (
    OUT,
    RECORDS,
    UNKNOWN,
    ZONE,
    count_once,
    dur,
    moment,
    read_records,
    span,
)

ENOUGH = 10  # known outcomes before a row of full cost is shown


def load() -> list:
    return list(read_records(OUT / RECORDS)[0].values())


def table(title, records, key) -> str:
    """Clock time counts overlapping work once. Summed time adds every item."""
    groups = defaultdict(list)
    for r in records:
        if not r.get("end_note") and r["kind"] != "cloud thread":  # an unknown end, or a span that is mostly waiting
            groups[key(r)].append((r["start"], r["end"]))
    if not groups:
        return ""
    rows = [(name, len(v), span(v), sum(b - a for a, b in v)) for name, v in groups.items()]
    out = [f"\n{title:<34}{'items':>7}{'clock':>10}{'summed':>10}"]
    out += [f"{name[:33]:<34}{n:>7}{dur(clock):>10}{dur(total):>10}" for name, n, clock, total in sorted(rows, key=lambda x: -x[2])]
    return "\n".join(out)


def model_of(r) -> list:
    return ["" if r.get(k) in (None, UNKNOWN) else r[k] for k in ("model", "effort")]


def models(records) -> str:
    """Jobs by kind and model, to set beside benchmark figures. A blank or "unknown" value stays out of the rate."""
    groups = defaultdict(list)
    for r in records:
        if is_job(r):
            groups[r.get("job") or "", " ".join(model_of(r)).strip()].append(r)
    out = [f"\n{'job':<14}{'Model and effort':<28}{'jobs':>6}{'time':>10}{'median':>9}{'output':>9}{'known':>7}{'first':>7}{'fix':>5}{'stronger':>9}{'rework':>8}"]
    for (job, model), rows in sorted(groups.items()):
        times = [t for r in rows if (t := time_of(r)) is not None]
        tokens = [t for r in rows if (t := output_of(r)) is not None]
        first, fixed, more = (sum(r.get("outcome") == o for r in rows) for o in (FIRST, FIXED, STRONGER))
        known = first + fixed + more
        out.append(f"{job[:13]:<14}{model[:27]:<28}{len(rows):>6}{dur(sum(times)) if times else '':>10}{dur(median(times)) if times else '':>9}"
                   f"{f'{sum(tokens) / 1000:.0f}k' if tokens else '':>9}{known:>7}{first:>7}{fixed:>5}{more:>9}"
                   f"{f'{100 * (fixed + more) / known:.0f}%' if known else '':>8}")
    return "\n".join(out)


def full_cost(records, costs) -> str:
    """What a finished job took with its redos, by kind, model and effort. Both medians of a pair are over the same
    jobs: those whose full figure is known."""
    groups = defaultdict(list)
    for r in records:
        if r["id"] in costs:
            groups[(r.get("job") or "", *model_of(r))].append(r)
    out = ["\nFull cost of a finished job, redos included",
           f"{'kind':<14}{'model':<22}{'effort':<8}{'jobs':>6}{'first':>7}{'time':>9}{'redos':>9}{'output':>9}{'redos':>9}{'price':>9}{'redos':>9}{'unknown':>9}"]
    few = []
    for (job, model, effort), rows in sorted(groups.items()):
        if len(rows) < ENOUGH:
            few.append(f"{' '.join(filter(None, (job, model, effort)))} ({len(rows)})")
            continue
        times, tokens, prices = zip(*(costs[r["id"]] for r in rows))
        cells = []
        for pairs, show in ((times, dur), (tokens, lambda n: f"{n / 1000:.1f}k"), (prices, lambda n: f"${n:.2f}")):
            known = [p for p in pairs if p[1] is not None]
            cells += [show(median(side)) for side in zip(*known)] if known else ["", ""]
        first = sum(r["outcome"] == FIRST for r in rows)
        out.append(f"{job[:13]:<14}{model[:21]:<22}{effort[:7]:<8}{len(rows):>6}{f'{100 * first / len(rows):.0f}%':>7}"
                   + "".join(f"{c:>9}" for c in cells) + f"{sum(None in (t[1], p[1]) for t, p in zip(tokens, prices)):>9}")
    if len(out) == 2:  # no kind of job has enough yet
        return f"\nFull cost of a finished job, redos included, shows once a kind of job has {ENOUGH} with a known outcome."
    if few:
        out.append(f"Left out, under {ENOUGH} finished jobs: {', '.join(few)}")
    out.append('price: the tokens at list price; a comparison, not a bill. unknown: tokens or price not known for the job or a redo.')
    out.append("The labels are worked out from git and checks, and some are wrong: a difference under about 20 points is not evidence.")
    return "\n".join(out)


def report(argv) -> int:
    p = argparse.ArgumentParser(prog="tally report", description="Totals from the record, by kind of work, repository, deploy, and model.")
    p.add_argument("--since", type=moment, metavar="YYYY-MM-DD", help="default: the last 7 days, and 30 for jobs by model")
    since = p.parse_args(argv).since
    floor = since if since is not None else time.time() - 7 * 86400
    every = count_once(load())
    records = [r for r in every if r["start"] >= floor]
    month = floor if since is not None else time.time() - 30 * 86400
    work = [r for r in records if r["kind"] != "deploy"]
    if not every:
        print("Nothing recorded yet. Run `tally` to read your session logs, or `tally run -- COMMAND` to time a command.")
        return 0
    print(f"{len(records)} records since {datetime.fromtimestamp(floor, ZONE):%m/%d/%Y}")
    for title, rows, key in (("Work by kind", work, lambda r: r["kind"]),
                             ("Work by repository", work, lambda r: r.get("repo") or "unknown"),
                             ("Deploys", [r for r in records if r["kind"] == "deploy"], lambda r: f"{r.get('env')} {r.get('repo')}")):
        if text := table(title, rows, key):
            print(text)
    if not any(is_job(r) and r["start"] >= month for r in every):  # only commands and GitHub runs so far
        return 0
    print(f"\nJobs by kind and model since {datetime.fromtimestamp(month, ZONE):%m/%d/%Y}")
    recent = [r for r in every if r["start"] >= month]
    print(models(recent))
    print(full_cost(recent, full_costs(every)))  # chains are followed through the whole record
    print("\nknown: the outcome could be told, from GitHub checks on the job's commits or a fix commit that changed the job's own lines within 7 days"
          "\nrework: share of known jobs that needed a fix or a stronger model. A blank means not known.")
    return 0
