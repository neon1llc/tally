# tally/outcomes.py - Adds to each job the kind of work it did and whether a fix followed, from records and git.
"""Kind of job, "fix followed" and outcome for Claude and Codex jobs. No model calls; what cannot be known stays blank."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterator
from functools import lru_cache
import json
import re
import time

from .commits import UNTOLD, Mended, carriers, clone_of, clones, graph, history, holders
from .store import CLAUDE_HOME, HOME, MODEL_ORDER, OUT, UNKNOWN, clean

WINDOW = 7 * 86400  # a fix counts if written within this long after the job ended
FIX = re.compile(r"^(fix|hotfix|revert)\b", re.I)
RULE = 9  # how outcomes are told; a job judged by an older rule is judged again
SHARE = 0.2  # of the lines a fix changed or removed, how many a job must have written for the fix to be its own
FIELDS = ("job", "fix_followed", "outcome", "rule", "commits", "repo", "repaired_by")
JOBS = ("session turn", "subagent", "Codex turn", "cloud thread")
TYPE = re.compile(r"^(feat|fix|hotfix|revert|docs|test|refactor|perf|style|ci|build|chore)\b[^:]*:", re.I)
TYPES = {"feat": "feature", "hotfix": "fix", "revert": "fix", "test": "tests", "perf": "performance", "build": "chore"}
OLD = "failed, not known to be new"
FIRST, FIXED, STRONGER = "passed first time", "needed a fix", "needed a stronger model"


def is_job(r) -> bool:
    return r.get("by") in ("Claude", "Codex") and r.get("kind") in JOBS


def fix_followed(r, commits, now, repaired) -> bool | str:
    """True or False once it can be told; "" while the window is open or when the job's work cannot be found in git."""
    fix = fixed_by(r, commits, now, repaired)
    return True if fix else "" if fix in (None, UNTOLD) else fix


def fixed_by(r, commits, now, repaired) -> bool | str | tuple | None:
    """The hash of the later fix, False when none came in time, "" or UNTOLD when it cannot be told, None when not yet.
    `repaired` gives the commits whose lines a fix changed, with how many."""
    found = later_fixes(r, commits, now)
    if found is None:
        return ""
    copies, fixes = found
    waiting = untold = False
    for _, sha, _ in fixes:
        verdict = own_fix(repaired(sha), copies)
        if verdict is True:
            return sha
        waiting, untold = waiting or verdict is None, untold or verdict == UNTOLD
    return None if waiting else UNTOLD if untold else False if now > r["end"] + WINDOW else ""


def own_fix(theirs, copies) -> bool | tuple | None:
    """Whether a fix that changed the lines `theirs` is one for the job: True, False, UNTOLD, or None when not yet."""
    if theirs is None or theirs == UNTOLD:
        return theirs
    mine = sum(theirs.get(c, 0) for c in copies)
    return mine > 0 and mine >= SHARE * sum(theirs.values())


def repairs(r, commits, now, repaired) -> list | None:
    """Every later fix that is one for the job, oldest first, each as the hashes of its copies (a rebase keeps the
    time and subject); None while one of them is not worked out yet."""
    found, fixes = later_fixes(r, commits, now), defaultdict(list)
    for at, sha, subject in found[1] if found else ():
        verdict = own_fix(repaired(sha), found[0])
        if verdict is None:
            return None
        if verdict is True:
            fixes[at, subject].append(sha[:7])
    return list(fixes.values())


def later_fixes(r, commits, now) -> tuple | None:
    """The job's commits by short hash and the later fixes to their files as (time, hash, subject); None when the
    job's work cannot be found in git."""
    if commits is None:
        return None
    start, end = r["start"], r["end"]
    hashes = [c.split()[0] for c in r.get("commits") or []]
    own, touched = set(), set()  # the job's commits as (author time, subject), which a rebase keeps; their files
    for at, sha, subject, files in commits:
        if any(h.startswith(sha) or sha.startswith(h) for h in hashes):
            own.add((at, subject))
            touched |= files
    for edited in r.get("files_edited") or []:
        for at, _, subject, files in commits:
            hit = [f for f in files if edited == f or edited.endswith("/" + f)] if start <= at <= end + WINDOW else []
            if hit:
                own.add((at, subject))
                touched.update(hit)
                break
    if not touched:
        return None
    copies = {sha[:7] for at, sha, subject, _ in commits if (at, subject) in own}
    first, subjects = min(at for at, _ in own), {subject for _, subject in own}
    return copies, [(at, sha, subject) for at, sha, subject, files in commits
                    if FIX.match(subject) and subject not in subjects and first < at <= end + WINDOW and files & touched]


def agent_types(home=HOME) -> dict:
    """Subagent id -> the agent type it was started as, where Claude Code wrote it down."""
    found = {}
    for meta in ((CLAUDE_HOME if home == HOME else home / ".claude") / "projects").glob("**/subagents/**/*.meta.json"):
        try:
            found[meta.name.removesuffix(".meta.json")] = json.loads(meta.read_text()).get("agentType") or ""
        except (OSError, ValueError, AttributeError):
            continue
    return found


def job_of(r, deploys, agents) -> str:
    """What the job is seen to have done, else the specific agent type it ran as, else blank."""
    if any(r["start"] <= t <= r["end"] for t in deploys.get(r.get("session"), ())):
        return "deploy"
    if r.get("files_edited") or r.get("commits"):
        types = Counter(TYPES.get(t, t) for c in r.get("commits") or [] if (m := TYPE.match(c.split(" ", 1)[-1])) and (t := m[1].lower()))
        return types.most_common(1)[0][0] if types else "change"
    if isinstance(r.get("tests"), int) and r["tests"]:
        return "verify"
    agent = agents.get(r["id"].split(":")[0], "")
    if agent and agent not in ("general-purpose", "fork", "workflow-subagent", "claude"):
        return agent
    if r["kind"] == "cloud thread":  # its tools are not visible from here
        return ""
    used = {name.split("__")[-1] for name in r.get("tools") or {}}
    if used & {"WebSearch", "WebFetch", "web_search_exa", "web_fetch_exa"} or r.get("files_read"):
        return "research"
    return "commands" if used else "reply"


def joined(*lists) -> list:
    """The commits of all the lists, each once. Every place that writes them uses this, so none cuts what another held."""
    return list(dict.fromkeys(c for held in lists for c in held or ()))[:50]


def subject_index() -> dict:
    """Subject as a job names it -> (author time, short hash, repository) of each commit in any clone."""
    found = defaultdict(list)
    for repo, path in clones().items():
        for at, sha, subject, _ in history(repo, path) or ():
            found[clean(subject, 90)].append((at, sha, repo))
    return found


def with_commits(r, commits, index=None) -> list:
    """The job's commits with their hashes: most commands hide git's output, so the subject and time find them.
    A subject that `commits`, the history of the job's own repository, does not hold in the job's time is looked
    for in the other clones (`index` gives `subject_index`), and taken only when one repository alone has it, or all that do hold the very same commit."""
    held, subjects = list(r.get("commits") or []), list(dict.fromkeys(r.get("subjects") or ()))
    if subjects:
        during = lambda at: r["start"] - 5 <= at <= r["end"] + 5
        names = {c.split(" ", 1)[-1] for c in held}
        own = [f"{sha} {name}" for at, sha, subject, _ in commits or ()
               if during(at) and (name := clean(subject, 90)) in subjects and name not in names]
        held += own
        names.update(c.split(" ", 1)[-1] for c in own)
        for name in [n for n in subjects if n not in names] if index else ():
            there = [(sha, repo) for at, sha, repo in index().get(name, ()) if during(at) and repo != r.get("repo")]
            copies = defaultdict(set)
            for sha, where in there:
                copies[where].add(sha)
            if copies:  # one repository, or only the commits that all clones with this subject hold
                held += [f"{sha} {name}" for sha, _ in there if all(sha in shas for shas in copies.values())]
    return joined(held)


def home_of(commits) -> str:
    """The one repository whose clone holds these commits, or blank."""
    homes = {name for c in commits or () for name in holders().get(c.split()[0][:7], ())}
    return homes.pop() if len(homes) == 1 else ""


def places(r, repo, past) -> list:
    """Where a job's work lies, as (repository, clone, its history, the job as seen there): its own repository, then
    each other clone that alone holds some of its commits. Nothing when the own clone is gone."""
    if repo != UNKNOWN and past is None:
        return []
    found = [(repo, clone_of(repo, r.get("folder") or ""), past, r)] if repo != UNKNOWN else []
    others = defaultdict(list)
    for c in r.get("commits") or []:
        homes = holders().get(c.split()[0][:7], ())
        if repo not in homes and len(homes) == 1:
            others[next(iter(homes))].append(c)
    for name, commits in sorted(others.items()):
        path = clones()[name]
        if (there := history(name, path)) is not None:  # only its commits say what it did there, not its edited files
            found.append((name, path, there, dict(r, commits=commits, files_edited=[])))
    return found


def judged(work, now, mended) -> tuple:
    """`fixed_by` and `repairs` over every clone of `places`: the earliest fix of any, and all of them in order."""
    results, fixes, whole, when = [], [], True, {}
    for _, path, past, seen in work:
        repaired = lambda sha, path=path: mended.by(path, sha)
        results.append(fixed_by(seen, past, now, repaired))
        found = repairs(seen, past, now, repaired)
        whole = whole and found is not None
        fixes += found or []
        when.update((sha[:7], at) for at, sha, _, _ in past)
    order = lambda sha: when.get(sha[:7], 0)
    true = [x for x in results if x and x != UNTOLD]
    fix = (min(true, key=order) if true else None if None in results else UNTOLD if UNTOLD in results
           else False if any(x is False for x in results) else "")
    return fix, sorted(fixes, key=lambda copies: order(copies[0])) if whole else None


def stronger(a, b) -> bool:
    """Whether model b ranks above model a in the settings. Models of different makers are not compared."""
    for order in MODEL_ORDER:
        ranks = [next((i for i, name in enumerate(order) if name in (m or "")), None) for m in (a, b)]
        if None not in ranks:
            return ranks[1] > ranks[0]
    return False


def outcome(r, fix, checks, makers, carried=None) -> str:
    """How the job's work held up: from the last check run on each of its commits, and from a later fix. A commit
    checked only as part of a push or merge takes that result when it passed, or when nothing else was in it. A
    failed check is the job's own only when a later commit of its own turned that check green: it may have failed for
    another job's work, or by chance, and is then not told."""
    hashes = [c.split()[0][:7] for c in r.get("commits") or []]
    if fix is None:
        return ""
    if fix:
        return STRONGER if stronger(r.get("model"), makers.get(fix[:7])) else FIXED
    results, failed, passed = [], {}, {}  # a workflow -> the first own commit it newly failed on, the last it passed on
    order = {sha: n for n, sha in enumerate(checks)}  # they were put in as they ran
    for h in hashes:
        tip, others = (h, ()) if h in checks else (carried or {}).get(h, (h, ()))
        got = list(checks.get(tip, {}).items())
        own = set(others) <= set(hashes)
        if own or not {"failure", OLD} & {result for _, result in got}:
            results += [result for _, result in got]
        for name, result in got if own else ():
            if result == "failure":
                failed[name] = min(failed.get(name, order[tip]), order[tip])
            elif result == "success":
                passed[name] = max(passed.get(name, -1), order[tip])
    if any(passed.get(name, -1) > at for name, at in failed.items()):
        return FIXED
    return FIRST if ("success" in results or fix is False) and fix != UNTOLD and not {"failure", OLD} & set(results) else ""


def told(records) -> Iterator:
    """Each finished check run in time order as (row, result). A failure counts only when a job failed that did not
    fail the time before, on that branch or, for a branch's first run, anywhere: else the fault was there already.
    Where the rows do not hold what failed, it is not told."""
    failed = defaultdict(set)  # run and attempt -> the jobs that failed in it
    for r in records:
        if r["id"].startswith("step:gh:"):
            failed[str(r.get("session")), r.get("attempt", 1)].add(r.get("component"))
    before = {}
    for r in sorted((r for r in records if r.get("kind") == "CI run" and r.get("sha") and not r.get("void")), key=lambda r: r["start"]):
        line, result = (r.get("repo"), r.get("workflow")), r["result"]
        if result in ("success", "failure"):
            jobs = failed[str(r.get("session")), r.get("attempt", 1)] if result == "failure" else set()
            if result == "failure":
                last = before.get((*line, r.get("branch")), before.get(line))
                if not (r.get("workflow") and r.get("branch") and jobs and last is not None and jobs - last):
                    result = OLD
            before[(*line, r.get("branch"))] = before[line] = jobs
        yield r, result


def annotate(records, now=None, agents=None, mended=None) -> list:
    """The jobs whose job or fix_followed changed, as new copies to append."""
    now, mended = now or time.time(), mended or Mended(OUT / "repaired-code.json")
    agents = agent_types() if agents is None else agents
    deploys = defaultdict(list)
    for r in records.values():
        if r.get("kind") == "deploy":
            deploys[r.get("session")].append(r["start"])
    # commit -> last result of each workflow; commit -> model that made it; repository -> its finished check runs
    checks, makers, runs = defaultdict(dict), {}, defaultdict(list)
    for r, result in told(records.values()):
        checks[r["sha"][:7]][r.get("workflow") or r.get("thread")] = result
        if r["result"] in ("success", "failure"):
            runs[r.get("repo")].append((r["start"], r["sha"][:7]))
    theirs = defaultdict(lambda: (Counter(), []))  # cloud session -> the repositories and commits its step rows name
    for r in records.values():
        if r.get("kind") == "step" and r.get("commits") and r.get("cloud"):
            repos, made = theirs[r["cloud"]]
            repos[r.get("repo")] += len(r["commits"])
            made += r["commits"]
    carried = {}  # clone -> its carriers

    def carried_in(repo, path):
        if path and path not in carried:
            carried[path] = carriers(graph(path), runs[repo])
        return carried.get(path) or {}

    index = lru_cache(maxsize=None)(subject_index)  # read only when a job's own repository lacks a subject
    found = {}  # job id -> (its row, the row with every commit it made, repository, that history, whether judged for good)
    for r in records.values():
        if not is_job(r) or r.get("void"):
            continue
        source = r
        if r["kind"] == "cloud thread" and r.get("session") in theirs:
            repos, made = theirs[r["session"]]
            r = dict(r, repo=repos.most_common(1)[0][0], commits=joined(made))
        if r.get("repo") in (None, "", UNKNOWN) and (home := home_of(r.get("commits"))):  # it ran in a folder above the clones
            r = dict(r, repo=home)
        repo = r.get("repo") or UNKNOWN
        # Past the window nothing can change, so a job already judged is left alone.
        settled = r.get("rule") == RULE and now > r["end"] + WINDOW + 86400
        able = not settled and bool(r.get("commits") or r.get("subjects") or r.get("files_edited"))
        past = history(repo, r.get("folder") or "") if able and repo != UNKNOWN else None
        if able and repo != UNKNOWN and past is None and r.get("outcome"):  # the clone it was told from is gone, so the verdict stays, also under a new rule
            settled, able = True, False
        new = dict(r, commits=with_commits(r, past, index if able else None))
        if able and repo == UNKNOWN and (home := home_of(new["commits"])):  # told now, so the next pass changes nothing
            repo, past = home, history(home, r.get("folder") or "")
            new = dict(new, repo=home, commits=with_commits(dict(new, repo=home), past, index))
        found[source["id"]] = source, new, repo, past, settled, able
    for r in sorted(records.values(), key=lambda r: r["start"]):
        if is_job(r):
            for c in (found[r["id"]][1] if r["id"] in found else r).get("commits") or []:
                makers.setdefault(c.split()[0][:7], r.get("model"))

    changed = []
    for source, new, repo, past, settled, able in found.values():
        new["job"] = (source.get("job") if new["kind"] == "cloud thread" else "") or job_of(new, deploys, agents) or source.get("job", "")
        if not settled:
            work = places(new, repo, past) if able else []
            fix, fixes = judged(work, now, mended) if work else ("", [])
            if fixes:  # one hash for each fix: the copy that a recorded job made, if any
                new["repaired_by"] = [next((s for s in copies if s in makers), copies[0]) for copies in fixes]
            elif fixes == []:
                new.pop("repaired_by", None)
            new["fix_followed"] = True if fix else "" if fix in (None, UNTOLD) else fix
            if fixes is None:  # the list is not whole yet, so the job is judged again
                new["rule"] = 0
            elif fix is not None:
                new["rule"] = RULE
            carry = {}
            for name, path, _, _ in work:
                carry.update(carried_in(name, path))
            new["outcome"] = outcome(new, fix, checks, makers, carry)
        if new != source:
            changed.append(new)
    mended.save()
    return changed


def merged(newest, r) -> dict:
    """`newest` with what `annotate` told in `r`; a list of fixes that no longer holds goes."""
    out = dict({k: v for k, v in newest.items() if k != "repaired_by"}, **{k: r[k] for k in FIELDS if k in r})
    if newest.get("subjects") != r.get("subjects"):  # read again meanwhile, with other subjects: judge it again
        out["rule"] = 0
    return out
