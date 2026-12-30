#!/usr/bin/env python3
"""scripts/verify_records.py - Check tally's records for one day against the raw sources.

A day is midnight to midnight in the time zone of the settings.

Usage: python3 scripts/verify_records.py [--day YYYY-MM-DD] [--no-github] [--records PATH]

It reads the raw Claude Code logs (main sessions and subagents), the Codex logs (sessions and
archived_sessions) and, unless --no-github, the GitHub Actions runs of the configured organization
(every attempt of a re-run). It rebuilds the expected entries from those and compares them with
records.jsonl (newest line per id wins), and prints each missing, extra, duplicated or wrong entry.

Entries that tally has not read yet are reported as "pending", not as problems: a log that changed
after tally's last run, or a GitHub run that finished after that run's GitHub pass. The script exits 1
when there is any problem. Cloud threads are not in the raw sources and are not checked.
"""
import argparse
from collections import Counter, defaultdict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally import github, store  # noqa: E402  (same settings and deploy rules as tally)

TOLERANCE = 2  # seconds allowed between a raw time and a recorded one
SHOWN = 30  # problems printed per category


def parse_ts(s) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def lines(path) -> Iterator:
    with open(path, errors="ignore") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def blocks_of(message) -> list:
    content = (message or {}).get("content")
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


def is_prompt(d) -> bool:
    """A user message that starts a turn: not a tool result, meta, compaction summary, or interruption."""
    if d.get("isMeta") or d.get("isCompactSummary"):
        return False
    content = (d.get("message") or {}).get("content")
    text = content if isinstance(content, str) else " ".join(c.get("text", "") for c in blocks_of(d.get("message")))
    return not text.startswith("[Request interrupted by user")


def is_deploy(command) -> bool:
    """True when the command runs a deploy, Terraform apply, or AWS upload, using tally's rule."""
    cmd = store.HEREDOC.sub("", command or "")
    return any(store.DEPLOY_COMMAND.match(seg.strip()) for seg in re.split(r"\n|;|&&|\|\|", cmd))


def claude_raw(path) -> tuple:
    """Turns, and deploy commands that have a result, from one Claude log."""
    side = "/subagents/" in path
    stem = Path(path).stem
    session = path.split("/subagents/")[0].rsplit("/", 1)[-1] if side else stem
    turns, cur, calls, results = [], None, {}, {}
    for d in lines(path):
        kind, stamp = d.get("type"), d.get("timestamp")
        if kind not in ("user", "assistant") or not stamp:
            continue
        at = parse_ts(stamp)
        blocks = blocks_of(d.get("message"))
        for b in blocks:
            if b.get("type") == "tool_result":
                results[b.get("tool_use_id")] = at
        if kind == "user" and not any(b.get("type") == "tool_result" for b in blocks):
            if is_prompt(d):
                cur = {"start": at, "end": at}
                turns.append(cur)
            continue
        if cur is None:
            continue
        cur["end"] = max(cur["end"], at)
        if kind == "assistant":
            for b in blocks:
                if b.get("type") == "tool_use":
                    inp = b.get("input") or {}
                    command = inp.get("command") or inp.get("cmd") or ""
                    if is_deploy(command):
                        calls[b.get("id")] = (at, command)
    deploys = [dict(session=session, at=at, command=cmd, by="Claude", source=path) for cid, (at, cmd) in calls.items() if cid in results]
    kind_name = "subagent" if side else "session turn"
    for t in turns:
        t.update(id=f"{stem}:{int(t['start'])}", session=session, kind=kind_name, source=path, by="Claude")
    return turns, deploys


def codex_raw(path) -> tuple:
    """Turns, and deploy commands that have a result, from one Codex log."""
    stem = Path(path).stem
    sid, turns, cur, calls, results = stem, [], None, {}, {}
    for d in lines(path):
        p = d.get("payload") or {}
        if d.get("type") == "session_meta":
            sid = p.get("id") or sid
        stamp = d.get("timestamp")
        if not stamp:
            continue
        at = parse_ts(stamp)
        if p.get("type") == "task_started":
            cur = {"start": at, "end": at}
            turns.append(cur)
        if cur is None:
            continue
        cur["end"] = max(cur["end"], at)
        if p.get("type") in ("function_call", "custom_tool_call"):
            raw = p.get("arguments") or p.get("input") or ""
            try:
                args = json.loads(raw)
                command = args.get("cmd", "") if isinstance(args, dict) else ""
            except ValueError:
                m = re.search(r'cmd:\s*("(?:[^"\\]|\\.)*")', raw)
                try:
                    command = json.loads(m[1]) if m else ""
                except ValueError:
                    command = ""
            if is_deploy(command):
                calls[p.get("call_id")] = (at, command)
        elif p.get("type") in ("function_call_output", "custom_tool_call_output"):
            results[p.get("call_id")] = at
    deploys = [dict(session=sid, at=at, command=cmd, by="Codex", source=path) for cid, (at, cmd) in calls.items() if cid in results]
    for t in turns:
        t.update(id=f"{sid}:{int(t['start'])}", session=sid, kind="Codex turn", source=path, by="Codex")
    return turns, deploys


def jsonl_files(root) -> list:
    return list(Path(root).glob("**/*.jsonl"))


def load_records(path) -> dict:
    records = {}
    if path.exists():
        for line in path.open():
            r = json.loads(line)
            records[r["id"]] = r
    return records


gh = store.unchanged_or_new  # a second check of the same day costs next to nothing


def github_raw(day_start, day_end) -> dict:
    """Every attempt of each completed run that started on the day, with the jobs tally would count."""
    org = store.ORG_NAME
    repos, page = [], 1
    while got := gh(f"orgs/{org}/repos?per_page=100&page={page}"):
        repos += [r["name"] for r in got]
        page += 1
    first = datetime.fromtimestamp(day_start, timezone.utc).date() - timedelta(days=1)
    last = datetime.fromtimestamp(day_end, timezone.utc).date() + timedelta(days=1)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    listing = {}
    for repo in repos:
        for day in days:
            page = 1
            while True:
                got = gh(f"repos/{org}/{repo}/actions/runs?status=completed&created={day}&per_page=100&page={page}")["workflow_runs"]
                for r in got:
                    # The listing shows only the latest attempt of a re-run; each earlier one counts on its own day.
                    tries = [(r, "")] + [(gh(f"repos/{org}/{repo}/actions/runs/{r['id']}/attempts/{n}"), f"attempts/{n}/") for n in range(1, r["run_attempt"])]
                    for run, prefix in tries:
                        if day_start <= parse_ts(run["run_started_at"]) < day_end and run["conclusion"] != "skipped":
                            listing[(repo, run["id"], run["run_attempt"])] = (repo, run, prefix)
                if len(got) < 100:
                    break
                page += 1
    pool = ThreadPoolExecutor(8)
    entries = list(listing.values())
    jobs = list(pool.map(lambda e: gh(f"repos/{org}/{e[0]}/actions/runs/{e[1]['id']}/{e[2]}jobs?per_page=100")["jobs"], entries))
    out = []
    for (repo, run, _), got in zip(entries, jobs):
        began = parse_ts(run["run_started_at"]) - 60
        qualifying = [j for j in got if j["conclusion"] != "skipped" and j["started_at"] and j["completed_at"] and parse_ts(j["started_at"]) >= began]
        if qualifying:
            out.append((repo, run, qualifying))
    return out


def tally_running() -> bool:
    """True while a tally run holds its lock; the records then lag behind the logs."""
    path = store.OUT / ".lock"
    if not path.exists():
        return False
    with open(path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(lock, fcntl.LOCK_UN)
    return False


def tally_state() -> tuple:
    """Tally's last GitHub pass time and the log file times it read."""
    path = store.OUT / "state.json"
    state = json.loads(path.read_text()) if path.exists() else {}
    slow = store.OUT / "github.json"  # the slow process keeps its own time
    own = json.loads(slow.read_text()) if slow.exists() else {}
    return state.get("files", {}), max(state.get("gh_at", 0), own.get("gh_at", 0))


def check(args) -> int:
    day_start = datetime.fromisoformat(args.day).replace(tzinfo=store.ZONE).timestamp()
    day_end = (datetime.fromisoformat(args.day) + timedelta(days=1)).replace(tzinfo=store.ZONE).timestamp()
    seen, gh_at = tally_state()
    problems, pending = defaultdict(list), Counter()
    records = load_records(Path(args.records))
    day_records = {i: r for i, r in records.items() if day_start <= r["start"] < day_end}
    stats = Counter()

    def unread(source):
        """True when the log changed after tally last read it, so its entries are not due yet."""
        return os.path.getmtime(source) > seen.get(source, 0) + 0.001

    expected_turns, expected_deploys = {}, []
    for f in jsonl_files(store.CLAUDE_HOME / "projects"):
        if "claude-mem-observer" in str(f) or os.path.getmtime(f) < day_start:
            continue
        turns, deploys = claude_raw(str(f))
        expected_deploys += deploys
        expected_turns.update({t["id"]: t for t in turns if day_start <= t["start"] < day_end})
    for root in (store.CODEX_HOME / "sessions", store.CODEX_HOME / "archived_sessions"):
        for f in jsonl_files(root):
            if os.path.getmtime(f) < day_start:
                continue
            turns, deploys = codex_raw(str(f))
            expected_deploys += deploys
            expected_turns.update({t["id"]: t for t in turns if day_start <= t["start"] < day_end})

    for tid, t in expected_turns.items():
        if t["end"] - t["start"] < 1:
            stats["turns too short, not recorded by design"] += 1
            continue
        stats["raw turns"] += 1
        rec = records.get(tid)
        if rec is None:
            if unread(t["source"]):
                pending["turns read after the last tally run"] += 1
            else:
                problems["missing turn"].append(f"{t['kind']} {tid} from {t['source']}")
        elif abs(rec["end"] - t["end"]) > TOLERANCE:
            if unread(t["source"]):
                pending["turns that grew after the last tally run"] += 1
            else:
                kind = "stale turn (raw ends later)" if t["end"] > rec["end"] else "wrong turn end"
                problems[kind].append(f"{tid}: record ends {rec['end']:.0f}, raw ends {t['end']:.0f}")
    for rid, r in day_records.items():
        if r["kind"] in ("session turn", "subagent", "Codex turn") and rid not in expected_turns:
            problems["extra turn (no raw turn)"].append(f"{rid} {r.get('thread', '')}")
        if r.get("end", 0) < r.get("start", 0):
            problems["wrong: end before start"].append(rid)

    for d in expected_deploys:
        if day_start <= d["at"] < day_end:
            stats["raw deploy commands"] += 1
            covered = any(r["kind"] == "deploy" and r.get("session") == d["session"] and r["start"] - TOLERANCE <= d["at"] <= r["end"] + TOLERANCE
                          for r in records.values() if r.get("start", 0) >= day_start - 86400)
            if not covered:
                if unread(d["source"]):
                    pending["deploy commands read after the last tally run"] += 1
                else:
                    problems["missing deploy command"].append(f"{d['by']} {d['session'][:8]} {d['command'][:110]!r}")

    if not args.no_github and github.low():
        print("GitHub's hourly limit is half used, so its runs are not checked now. Try again after it renews.")
        args.no_github = True
        problems["not checked"].append("GitHub runs")
    if not args.no_github:
        gh_expected = set()
        for repo, run, got in github_raw(day_start, day_end):
            ci_id = f"gh:{run['id']}:{run['run_attempt']}"
            gh_expected.add(ci_id)
            stats["raw CI runs"] += 1
            finished_after_pass = parse_ts(run["updated_at"]) > gh_at
            if ci_id not in records:
                if finished_after_pass:
                    pending["GitHub runs finished after the last GitHub pass"] += 1
                else:
                    problems["missing CI run"].append(f"{repo} {run['name']} {run['head_branch']} {run['html_url']}")
            for job in got:
                env = github.deploy_env(repo, run["path"], job["name"])
                if not env:
                    continue
                stats["raw deploy jobs"] += 1
                did = f"deploy:{ci_id}:{job['name']}"
                rec = records.get(did)
                if rec is None or rec.get("void"):
                    if finished_after_pass:
                        pending["GitHub runs finished after the last GitHub pass"] += 1
                    else:
                        problems["missing deploy job"].append(f"{repo} {job['name']} run {run['id']}")
                    continue
                ok = job["conclusion"] == "success"
                want = {"succeeded", "succeeded (same commit again)"} if ok else {job["conclusion"]}
                if rec["result"] not in want:
                    problems["wrong deploy result"].append(f"{did}: record '{rec['result']}', raw '{job['conclusion']}'")
        for rid, r in day_records.items():
            if r["by"] == "GitHub Actions" and r["kind"] == "CI run" and not r.get("void") and rid not in gh_expected:
                problems["extra CI run (no raw run)"].append(rid)

    # The same deploy recorded under two ids (the id changed when a repo was named later, or a re-read).
    groups = defaultdict(list)
    for rid, r in day_records.items():
        if r["kind"] == "deploy" and not r.get("void"):
            groups[(r.get("session"), int(r["start"]), r.get("env"), json.dumps(r.get("what")))].append(rid)
    for ids in groups.values():
        if len(ids) > 1:
            problems["duplicate deploy"].append(" + ".join(ids))

    print(f"Day {args.day} ({store.ZONE_NAME}). Records: {len(records)} unique ids, {len(day_records)} starting that day.")
    if tally_running():
        print("  Warning: a tally run is in progress, so records may still be behind. Run this again after it ends.")
    for k, v in sorted(stats.items()):
        print(f"  {k}: {v}")
    for k, v in sorted(pending.items()):
        print(f"  pending, not yet read by tally: {k}: {v}")
    print("  Not checked: cloud threads, and any session that never reached this machine.")
    total = 0
    for name in sorted(problems):
        items = problems[name]
        total += len(items)
        print(f"\n{name}: {len(items)}")
        for item in items[:SHOWN]:
            print(f"  - {item}")
        if len(items) > SHOWN:
            print(f"  ... {len(items) - SHOWN} more")
    print(f"\nResult: {'no problems' if total == 0 else f'{total} problems'}")
    return 1 if total else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--day", default=datetime.now(store.ZONE).date().isoformat())
    p.add_argument("--no-github", action="store_true")
    p.add_argument("--records", default=str(store.OUT / store.RECORDS))
    return check(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
