"""tally/github.py - Adapter: GitHub Actions runs and their deploy jobs."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import re
import subprocess
import sys

from .commits import clones
from .store import DEPLOY_JOBS, ORG_NAME, UNKNOWN, clean, dur, limit, limit_used_up, sh, ts, unchanged_or_new

working = []  # called with no arguments as a full pass gets on, so it is not taken for a stuck one


KEEP_FREE = 0.5  # share of GitHub's hourly limit left for everything else that uses the same account


def low() -> bool:
    """Whether Tally has to wait for the limit to renew. Read from the headers of a small answer: GitHub's own
    `rate_limit` page has been seen to give other numbers than the ones it enforces."""
    try:
        unchanged_or_new("user")
    except subprocess.CalledProcessError as e:
        if not limit_used_up(e):
            raise
    if limit.get("remaining", 0) >= KEEP_FREE * limit.get("limit", 0):
        return False
    print(f"GitHub limit: {limit['remaining']} of {limit['limit']} calls left, kept for other work; the rest is read next time", file=sys.stderr)
    return True


def gh(path, again=False) -> dict | list | None:
    """`again` marks a listing that is asked for on every pass: free while its answer stays the same."""
    for tell in working:
        tell()
    if again:
        return unchanged_or_new(path)
    return json.loads(sh(["gh", "api", path]))


def job_names(job) -> set:
    """The names a job can have in the settings: its own, and without a matrix suffix. A job of a called workflow
    reads "caller / job", and only that whole name counts: its first word is the caller, which also runs tests."""
    plain = re.sub(r" \([^)]*\)$", "", job)
    return {job, plain} | ({plain.split(" ")[0]} if " / " not in job else set())


def deploy_env(repo, path, job) -> str | None:
    return next((env for name in sorted(job_names(job)) if (env := DEPLOY_JOBS.get(f"{repo}|{path.rsplit('/', 1)[-1]}|{name}"))), None)


def still_deploy(record) -> bool:
    """Whether the settings name this recorded GitHub job as a deploy. Older rows do not hold the workflow file."""
    job = record["id"].split(":", 4)[4]
    keys = [k.split("|", 2) for k in DEPLOY_JOBS]
    return any(repo == record["repo"] and name in job_names(job) for repo, _, name in keys)


def what_shipped(repo, sha, prev, fallback, fetched) -> tuple:
    path = clones().get(repo)
    if not path:
        return [fallback], UNKNOWN, []
    try:
        if repo not in fetched:
            fetched.add(repo)
            sh(["git", "fetch", "-q", "--tags", "origin"], path)
        tags = sh(["git", "tag", "--points-at", sha], path).split()
        rng = [f"{prev}..{sha}"] if prev and prev != sha else ["-1", sha]
        show = ["git", "log", "--no-merges", "--format=%h\t%s"]
        try:
            out = sh(show + rng, path)
        except subprocess.CalledProcessError:  # the earlier deploy's commit is not in this clone
            out = sh(show + ["-1", sha], path)
        log = [l.split("\t", 1) for l in out.splitlines()]
    except (subprocess.SubprocessError, OSError):
        return [fallback], UNKNOWN, []
    what = [clean(s, 140) for _, s in log[:8]] or [fallback]
    if len(log) > 8:
        what.append(f"and {len(log) - 8} more commits")
    version = ", ".join(tags)
    if not version:
        try:
            version = "none (after " + sh(["git", "describe", "--tags", "--abbrev=0", sha], path).strip() + ")"
        except subprocess.SubprocessError:
            version = "none"
    return what, version, [h for h, _ in log[:10]]


# Lines of a job log that say why it failed, most specific first
REASON = re.compile(r"^FAIL |##\[error\](?!Process completed)|\| \w+:[\d.]+ FAIL|differs from|is not in the|Not authorized|GH013|^[\w./-]+:\d+: |^\s+\S.*: the .*(jumped|shift|moved|blink)|^[\w-]+: \d+ (of \d+|icon)")


def reason_of(log) -> str:
    """Why a job failed, from its log: matching lines, else the last lines before the first error."""
    lines = [re.sub(r"^\S+Z |\x1b\[[0-9;]*m", "", l).rstrip() for l in log.splitlines()]
    hits = [l.replace("##[error]", "").strip() for l in lines if REASON.search(l) and "Retry " not in l]
    if not hits:
        end = next((i for i, l in enumerate(lines) if l.startswith("##[error]") or "make: ***" in l), len(lines))
        hits = [l.strip() for l in lines[:end] if l.strip() and not l.startswith(("##[", "make"))][-3:]
    return " | ".join(clean(h, 200) for h in list(dict.fromkeys(hits))[:4]) or UNKNOWN


def step_name(name, job) -> str:
    """A readable name for a step nobody named: GitHub then shows "Run " and its first line."""
    if m := re.match(r"Run ([\w.-]+/[\w./-]+)@", name):
        return m[1]
    if re.match(r"Run \w+=|Run (set|if|for|cd)\b", name):
        return f"unnamed step of {job}"
    return name


def location_of(jobs) -> str:
    """Whose machines ran these jobs, from their runner labels."""
    found = {"Mac runner" if "mac" in labels.lower() else "Own runner" if "self-hosted" in labels else "GitHub runner"
             for j in jobs if (labels := " ".join(j.get("labels") or []))}
    return ", ".join(sorted(found))


def failure_row(repo, run, job) -> dict:
    try:
        reason = reason_of(sh(["gh", "api", f"repos/{ORG_NAME}/{repo}/actions/jobs/{job['id']}/logs"]))
    except (subprocess.SubprocessError, OSError, UnicodeError):
        reason = UNKNOWN
    steps = [step_name(s["name"], job["name"]) for s in job["steps"] if s.get("conclusion") == "failure"]
    return dict(id=f"step:gh:{job['id']}", kind="step", by="GitHub Actions", repo=repo, env="",
                start=ts(job["started_at"]), end=ts(job["completed_at"]), thread=f"{run['name']} on {run['head_branch']}",
                what=["; ".join(steps) or job["name"]], component=f"{repo} / {job['name']}", where=job.get("html_url", ""),
                reason=reason, result="failed", sha=run["head_sha"][:8], workflow=run["name"], branch=run["head_branch"],
                attempt=run["run_attempt"], session=str(run["id"]), breakdown=[], location=location_of([job]))


def earlier_attempts(repo, run, records, fetch) -> list:
    """Attempts before the latest one that the records do not hold yet, as (repo, run, jobs path prefix)."""
    out = []
    for attempt in range(1, run["run_attempt"]):
        if f"gh:{run['id']}:{attempt}" not in records:
            old = fetch(f"repos/{ORG_NAME}/{repo}/actions/runs/{run['id']}/attempts/{attempt}")
            if old["conclusion"] != "skipped":
                out.append((repo, old, f"attempts/{attempt}/"))
    return out


def repositories(sort="", most=1000, ask=None) -> list:
    """The repositories of the account in the settings: an organization, or a person."""
    ask = ask or (lambda path: gh(path, again=True))
    size = min(100, most)

    def pages(path):
        out = []
        for page in range(1, most // size + 1):
            got = ask(f"{path}per_page={size}{sort and f'&sort={sort}'}" + (f"&page={page}" if page > 1 else ""))
            out += got
            if len(got) < size:
                break
        return out

    try:
        return pages(f"orgs/{ORG_NAME}/repos?")
    except subprocess.CalledProcessError as e:
        if not re.match(r"\S+ 404\b", e.stdout or ""):
            raise
    if ask("user")["login"].lower() == ORG_NAME.lower():  # the signed-in person: private repositories too
        return pages("user/repos?affiliation=owner&")
    return pages(f"users/{ORG_NAME}/repos?")


def github(since, records, save, added=(), only=None) -> bool:
    """Completed GitHub runs not yet recorded, over every repository or the one in `only`. False when the rate limit cut it short.
    Runs of the workflows in `added` ("repo|file") are read again if they hold no deploy: the settings name one now."""
    repos = [only] if only else [r["name"] for r in repositories()]
    if low():
        return False
    first, today = datetime.fromisoformat(since).date().toordinal(), datetime.now(timezone.utc).date().toordinal()

    def listed(query):
        repo, when = query
        out = []
        for page in range(1, 11):
            got = gh(f"repos/{ORG_NAME}/{repo}/actions/runs?status=completed&created={when}&per_page=100&page={page}", again=True)["workflow_runs"]
            out += got
            if len(got) < 100:
                break
        return repo, out

    # The usual two days fit one query. A longer time goes day by day, to stay under GitHub's 1000 results a query.
    times = [f"%3E%3D{since}"] if today - first < 4 else [datetime.fromordinal(day).date() for day in range(first, today + 1)]
    runs, reruns = [], []
    with ThreadPoolExecutor(8) as pool:
        for repo, got in pool.map(listed, [(repo, when) for repo in repos for when in times]):
            pick(repo, got, records, runs, reruns, added)
    return record_runs(runs, reruns, records, save)


HOT = 3 * 3600  # a repository pushed to within this long is looked at on every recent pass


def github_recent(records, save, watched=()) -> bool | None:
    """The same for the repositories pushed to lately, or with a run still going (`watched`). Returns the ones to
    watch next time, or None when it has to wait for GitHub's limit. The full pass finds anything this one does not look at."""
    if low():
        return None
    now = datetime.now(timezone.utc).timestamp()
    pushed = {r["name"] for r in repositories("pushed", 30) if now - ts(r["pushed_at"]) < HOT}
    runs, reruns, going = [], [], []
    for repo in sorted(pushed | set(watched)):
        got = gh(f"repos/{ORG_NAME}/{repo}/actions/runs?per_page=50", again=True)["workflow_runs"]
        if any(x["status"] != "completed" for x in got):
            going.append(repo)
        pick(repo, [x for x in got if x["status"] == "completed"], records, runs, reruns)
    record_runs(runs, reruns, records, save)
    return going


def workflow_of(repo, run) -> str:
    return f"{repo}|{run['path'].split('@')[0].rsplit('/', 1)[-1]}"


def pick(repo, got, records, runs, reruns, added=()) -> None:
    deploys = {k.split(":", 1)[1].rsplit(":", 1)[0] for k in records if k.startswith("deploy:gh:")} if added else ()
    for x in got:
        rid = f"gh:{x['id']}:{x['run_attempt']}"
        if x["conclusion"] != "skipped" and (rid not in records or workflow_of(repo, x) in added and rid not in deploys):
            runs.append((repo, x, ""))
    reruns += [(repo, x) for x in got if x["run_attempt"] > 1 and x["conclusion"] != "skipped"]


def record_runs(runs, reruns, records, save) -> bool:
    """Read the jobs of each run and save its rows, oldest first so each deploy knows the one before."""
    fetched, new, last = set(), [], defaultdict(list)
    for r in sorted(records.values(), key=lambda r: r["start"]):
        if r.get("sha") and r["kind"] == "deploy" and r["result"] == "succeeded" and not r.get("void"):
            last[(r["repo"], r["env"])].append((r["start"], r["sha"]))
    # The listing shows only the latest attempt of a re-run. Earlier attempts that were never read are added too.
    for repo, run in reruns:
        runs += earlier_attempts(repo, run, records, gh)
    runs.sort(key=lambda r: r[1]["run_started_at"])
    with ThreadPoolExecutor(8) as pool:
        for n in range(0, len(runs), 100):
            if n and low():
                return False
            batch = runs[n:n + 100]
            listed = pool.map(lambda r: gh(f"repos/{ORG_NAME}/{r[0]}/actions/runs/{r[1]['id']}/{r[2]}jobs?per_page=100")["jobs"], batch)
            for (repo, run, _), got in zip(batch, listed):
                add_run(repo, run, got, new, last, fetched)
            save(new)  # a stopped backfill keeps what it has read
            new = []
    return True


def add_run(repo, run, got, new, last, fetched) -> None:
        began = ts(run["run_started_at"]) - 60  # a re-run lists jobs it did not run again
        jobs = [j for j in got if j["conclusion"] != "skipped" and j["started_at"] and j["completed_at"] and ts(j["started_at"]) >= began]
        start = ts(run["run_started_at"])
        if not jobs:  # cancelled before anything ran: kept as void, so it is not asked for again
            new.append(dict(id=f"gh:{run['id']}:{run['run_attempt']}", kind="CI run", by="GitHub Actions", repo=repo, env="", start=start, end=start,
                            thread=f"{run['name']} on {run['head_branch']}", what=["No job ran"], result=run["conclusion"], breakdown=[], void=True))
            return
        end = max(ts(j["completed_at"]) for j in jobs)
        length = lambda x: ts(x["completed_at"]) - ts(x["started_at"])
        base = dict(by="GitHub Actions", repo=repo, sha=run["head_sha"], session=str(run["id"]),
                    thread=f"{run['name']} on {run['head_branch']}", url=run["html_url"])
        parts = [f"{j['name']}: {dur(length(j))}" for j in sorted(jobs, key=length, reverse=True)]
        rec = dict(base, id=f"gh:{run['id']}:{run['run_attempt']}", kind="CI run", env="", start=start, end=end,
                   breakdown=parts[:8] + ([f"{len(parts) - 8} shorter jobs"] if len(parts) > 8 else []),
                   what=[clean(run["display_title"])], result=run["conclusion"], commits=[run["head_sha"][:8]])
        rec.update(workflow=run["name"], branch=run["head_branch"], attempt=run["run_attempt"],
                   minutes=sum(math.ceil(length(j) / 60) for j in jobs), location=location_of(jobs))
        new.append(rec)
        new.extend(failure_row(repo, run, j) for j in jobs if j["conclusion"] == "failure")
        for job in jobs:
            env = deploy_env(repo, run["path"], job["name"])
            if not env:
                continue
            ok = job["conclusion"] == "success"
            prev = max((d for d in last[(repo, env)] if d[0] < start), default=(0, None))[1]  # a late read is not always the newest
            what, version, commits = what_shipped(repo, run["head_sha"], prev, clean(run["display_title"]), fetched)
            steps = [f"  {s['name'][:60]}: {dur(length(s))}" for s in job["steps"]
                     if s.get("started_at") and s.get("completed_at") and length(s) >= 3]
            waited = ts(job["started_at"]) - start
            new.append(dict(base, id=f"deploy:{rec['id']}:{job['name']}", kind="deploy", env=env, start=start,
                            end=ts(job["completed_at"]), version=version, location=location_of([job]), what=what, commits=commits,
                            breakdown=[f"Before the deploy job (checks, queue): {dur(waited)}", f"Deploy job: {dur(length(job))}", *steps],
                            result="succeeded" if ok else job["conclusion"]))
            if ok:
                if prev == run["head_sha"]:
                    new[-1]["result"] = "succeeded (same commit again)"
                last[(repo, env)].append((start, run["head_sha"]))
