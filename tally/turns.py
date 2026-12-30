"""tally/turns.py - One event shape for every adapter: a timed stretch of work with its tool calls."""
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
import re

from .resources import summed, touched
from .store import (
    BLOCKED,
    DEPLOY_COMMAND,
    HEREDOC,
    HOME,
    SCHEMA,
    TESTS,
    UNKNOWN,
    clean,
    dur,
    env_of,
    origin,
    repo_of,
    span,
)

COMMIT = re.compile(r"\bgit\b[^\n;|&]*?\bcommit\b[^\n]*?\s-[a-z]*m\s*(?:\"\$\(cat <<-?\s*['\"]?\w+['\"]?\n(?P<h>[^\n]+)|(?P<q>[\"'])(?P<s>.+?)(?:(?P=q)|\n|$))")
# A shell function defined in the command itself, and the commit in its body that takes the call's first word as message
FUNCTION = re.compile(r"(?<![\w$-])(?:function\s+)?(?P<name>[A-Za-z_][\w-]*)\s*\(\)\s*\{\s(?P<body>.*?)(?:;|\n)\s*\}", re.S)
COMMITS_WORD = re.compile(r"\bgit\b[^\n;|&]*?\bcommit\b[^\n;|&]*?\s-[a-z]*m\s*\"\$\{?(\w+)\}?\"")
FIRST_WORD = re.compile(r"(?<![\w$])(\w+)=\"?\$\{?1\}?\"?(?=[\s;&]|$)")  # a variable the body sets from it


def subject_of(command) -> list:
    """The subjects of the commits a command makes, from the command: most hide git's own output."""
    calls, plain = [], HEREDOC.sub("", command)
    names = [m["name"] for m in FUNCTION.finditer(plain) if {*COMMITS_WORD.findall(m["body"])} & {"1", *FIRST_WORD.findall(m["body"])}]
    if names:
        call = r"(?:^|[\n;&|{(]|\bthen\b|\bdo\b)\s*(?:%s)[ \t]+(?P<q>[\"'])(?P<s>.+?)(?:(?P=q)|\n|$)" % "|".join(map(re.escape, names))
        calls = [m["s"] for m in re.finditer(call, FUNCTION.sub("", plain)) if not (m["q"] == '"' and m["s"].startswith("$"))]
    found = [*(m["h"] or m["s"] for m in COMMIT.finditer(command)), *calls]
    return [clean(s, 90) for s in found if not re.fullmatch(r"\$\{?\w+\}?", s)]  # a variable is not a subject


def deploy_label(step, command, env, repo) -> str:
    """What a deploy did when nobody described it, such as "Deploy acme-admin to dev (deploy-dev.sh)"."""
    script = re.search(r"([\w-]*deploy[\w-]*\.(?:sh|mjs|py))\b", command)
    target = "" if repo == UNKNOWN else f" {repo}"
    place = "" if env == UNKNOWN else f" to {env}"
    if step == "Terraform apply":
        stack = re.search(r"-chdir=[\"']?([^\s\"';&|]+)", command)
        return f"Terraform apply{' for' + target if target else ''}{place}" + (f" ({'/'.join(Path(stack[1]).parts[-2:])})" if stack else "")
    if step == "Deploy script":
        return f"Deploy{target}{place}" + (f" ({script[1]})" if script else "")
    return f"Upload or update{target}{place} on AWS"


class Turn:
    def __init__(self, start):
        self.start = self.end = start
        self.tools, self.calls, self.what, self.commits, self.deploys = [], {}, [], [], []
        self.open, self.errors, self.subagents, self.model, self.effort = {}, 0, 0, "", ""
        self.read, self.edited = set(), set()
        self.failures, self.labels, self.idle, self.branch = [], {}, None, ""
        self.repos, self.subjects = Counter(), []
        self.touched = []
        self.tests, self.blocked, self.interrupted, self.compactions, self.limit_used = 0, 0, 0, 0, None

    def tool_start(self, cid, name, at, args, cwd) -> None:
        cmd = HEREDOC.sub("", args.get("command") or args.get("cmd") or "")
        label = clean(args.get("description") or "")
        if label and name in ("Bash", "shell", "Agent", "Task"):
            self.what.append(label)
        if name in ("Agent", "Task", "spawn_agent"):
            self.subagents += 1
        target = str(args.get("file_path") or args.get("notebook_path") or "")
        if target:
            (self.read if name == "Read" else self.edited if name in ("Edit", "Write", "NotebookEdit") else set()).add(target.replace(str(HOME), "~"))
        self.edited.update(re.findall(r"\*\*\* (?:Add|Update|Delete) File: (.+?)(?:\\n|$)", str(args.get("patch") or ""), re.M))
        self.tests += bool(TESTS.search(cmd))
        self.subjects += subject_of(args.get("command") or args.get("cmd") or "")
        # Which repository the work was in: a session often starts in a folder above them all.
        folder = Path(target).parent if target.startswith("/") else None
        repo = origin(str(folder)) if folder and folder.is_dir() else repo_of(cmd, cwd) if cmd else ""
        if repo and repo != UNKNOWN:
            self.repos[repo] += 3 if name in ("Edit", "Write", "NotebookEdit") else 1
        kinds = [m for seg in re.split(r"\n|;|&&|\|\|", cmd) if (m := DEPLOY_COMMAND.match(seg.strip()))]
        deploy = None
        if kinds:
            step = "Terraform apply" if any(m["t"] for m in kinds) else "Deploy script" if any(m["s"] or m["m"] for m in kinds) else "AWS upload or update"
            env, repo = env_of(cmd, label), repo_of(cmd, cwd)
            deploy = dict(step=step, label=label or deploy_label(step, cmd, env, repo), env=env, repo=repo,
                          background=bool(args.get("run_in_background")), start=at, end=at, failed=False)
        self.open[cid] = (name, at, deploy, cmd)
        self.labels[cid] = label or clean(cmd, 80) or clean(target, 80)

    def tool_end(self, cid, at, failed, output) -> None:
        if cid not in self.open:
            return
        name, start, deploy, cmd = self.open.pop(cid)
        self.tools.append((name, start, at))
        self.errors += bool(failed)
        if failed:
            first = next((l.strip() for l in output.splitlines() if l.strip() and not l.startswith("Exit code")), "")
            self.failures.append(f"{name.split('__')[-1]} ({self.labels.get(cid, '')}): {clean(first, 160)}")
        self.blocked += bool(failed and BLOCKED.search(output[:600]))
        self.commits += [f"{h[:8]} {clean(s, 90)}" for h, s in re.findall(r"^\[[^\]\n]*? ([0-9a-f]{7,40})\] (.+)$", output, re.M)]
        changed = touched(cmd, output, bool(failed)) if cmd else []
        self.touched += changed
        if deploy:
            deploy.update(end=at, failed=bool(failed), touched=changed)
            self.deploys.append(deploy)

    def breakdown(self) -> list:
        by = defaultdict(list)
        for name, a, b in self.tools:
            by[name.split("__")[-1]].append((a, b))
        used = span([(a, b) for _, a, b in self.tools])
        rows = [("Model thinking and writing", self.end - self.start - used)] + sorted(((k, span(v)) for k, v in by.items()), key=lambda r: -r[1])
        return [f"{k}: {dur(v)}" for k, v in rows[:7] if v >= 1]

    def fallback(self) -> list:
        """What a turn did when no command had a description."""
        if self.subjects or self.commits:
            return [s for s in self.subjects or [c.split(" ", 1)[-1] for c in self.commits]][:6]
        if self.edited:
            names = sorted({Path(f).name for f in self.edited})
            return ["Edited " + ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")]
        if self.read:
            names = sorted({Path(f).name for f in self.read})
            return ["Read " + ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")]
        if self.tools or self.open:
            used = list(dict.fromkeys(n.split("__")[-1] for n, _, _ in self.tools))
            return ["Used " + ", ".join(used[:4])] if used else []
        return ["Replied without running anything"]

    def record(self, rid, base) -> dict:
        calls = list(self.calls.values())
        r = dict(base, id=rid, start=self.start, end=self.end, breakdown=self.breakdown(),
                 what=list(dict.fromkeys(self.what))[:6], model=self.model or UNKNOWN, effort=self.effort or UNKNOWN,
                 calls=len(calls) or UNKNOWN, errors=self.errors, subagents=self.subagents,
                 commits=list(dict.fromkeys(self.commits))[:50], result="", v=SCHEMA,
                 tools={n: [sum(1 for t in self.tools if t[0] == n), round(span([(a, b) for m, a, b in self.tools if m == n]), 1)]
                        for n in {t[0] for t in self.tools}},
                 files_read=sorted(self.read)[:50], files_edited=sorted(self.edited)[:50], tests=self.tests, blocked=self.blocked,
                 failures=list(dict.fromkeys(self.failures))[:8], branch=self.branch,
                 interrupted=self.interrupted, compactions=self.compactions,
                 limit_used=UNKNOWN if self.limit_used is None else round(self.limit_used))
        if self.touched:
            r["resources"] = summed(self.touched)
        if self.repos:
            r["repo"] = self.repos.most_common(1)[0][0]
        if self.subjects:
            r["subjects"] = list(dict.fromkeys(self.subjects))[:50]
        if not r["what"]:
            r["what"] = self.fallback()
        if self.idle is not None:
            r["idle_before"] = dur(self.idle)
        if calls:
            r.update(ctx_start=calls[0][0], ctx_peak=max(c[0] for c in calls), input=sum(c[0] - c[1] for c in calls),
                     cached=sum(c[1] for c in calls), output=sum(c[2] for c in calls),
                     cache_write=sum(c[3] for c in calls if len(c) > 3))
            if all(len(c) > 4 and c[4] is not None for c in calls):
                r["cache_write_1h"] = sum(c[4] for c in calls)  # the part of cache_write kept an hour, at its own price
        return r


def emit_turns(turns, base, key) -> Iterator:
    for t in turns:
        if t.end - t.start < 1:
            continue
        rec = t.record(f"{key}:{int(t.start)}", base)
        yield rec
        # Commands of one turn against one env and repo form one deploy.
        groups = defaultdict(list)
        for d in t.deploys:
            groups[(d["env"], d["repo"])].append(d)
        used = set()
        for (env, repo), ds in groups.items():
            start, end = min(d["start"] for d in ds), max(d["end"] for d in ds)
            # The id leaves out the repo: it is worked out from folders that may appear later, so a later
            # read must update this deploy, not add a second copy of it.
            rid, n = f"deploy:{key}:{int(start)}:{env}", 1
            while rid in used:
                n += 1
                rid = f"deploy:{key}:{int(start)}:{env}#{n}"
            used.add(rid)
            yield dict(rec, resources=summed(p for d in ds for p in d.get("touched", [])), id=rid, kind="deploy", start=start, end=end, env=env, repo=repo,
                       version=UNKNOWN, what=list(dict.fromkeys(d["label"] for d in ds)),
                       breakdown=[f"{d['step']}: {dur(d['end'] - d['start'])}" for d in ds],
                       end_note="end unknown (ran in background)" if any(d["background"] for d in ds) else "",
                       result="failed" if any(d["failed"] for d in ds) else "succeeded")
