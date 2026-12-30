# tally/cli.py - Command line: collect logs into the record, and dispatch run, report and health.
"""Command line: collect logs, or time a command."""
from datetime import datetime, timezone
import fcntl
import glob
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Optional

from . import api
from . import health, look, losses, service, usage
from .arguments import options, parser
from .claude import claude_file
from .codex import codex_file
from .github import github, github_recent, still_deploy, working
from .heartbeat import beat
from .names import name_of, named, session_names, short_repos
from .outcomes import FIELDS, annotate, joined, merged
from .push import push
from .report import report
from .rows import add, located, pull
from .run import wrap
from .sheets import build, cache_sessions
from .store import (
    BACKUP,
    CLAUDE_HOME,
    CODEX_HOME,
    CONFIG_ERROR,
    DEPLOY_JOBS,
    HOME,
    ORG_NAME,
    OUT,
    RECORDS,
    SCHEMA,
    UNKNOWN,
    ZONE,
    append_to,
    clean,
    forget_old_answers,
    latest_records,
    limit_used_up,
    read_records,
    restore_lost,
    store_records,
    write_json,
)
from .watch import watch

QUICK_ROWS = 200  # a larger copy to the web table is left to the slow process
QUICK_READ = 60  # seconds a quick refresh spends on logs. After an update every log is read again: the newest go
# first, and the rest follow over the next refreshes, so new rows keep coming.
SHEET_EVERY = 60  # seconds between spreadsheets while rows keep coming
ADDED_DAYS = 7  # how far back runs are read again when the settings name a new deploy job
OLD_DEPLOY = re.compile(r"^(deploy:.+:\d+:(?:dev|prod|unknown)):[^:#]+$")  # an id that still ends in the repository


def retired(records, got, floor) -> list:
    """Checklist rows an earlier version read from the same session that this read no longer gives, marked void."""
    new, sessions = {r["id"] for r in got}, {r["session"] for r in got if r["kind"] == "session turn"}
    return [dict(r, void=True) for r in records.values() if r["id"].startswith("step:list:") and r["id"] not in new
            and r.get("session") in sessions and r["start"] >= floor and not r.get("void")]


def misfiled(records) -> list:
    """GitHub deploy rows whose job the settings do not name as a deploy become void, and come back if they do."""
    changed = []
    for r in records.values():
        if DEPLOY_JOBS and r["id"].startswith("deploy:gh:") and bool(r.get("void")) == still_deploy(r):
            changed.append({**{k: v for k, v in r.items() if k != "void"}, **({} if r.get("void") else {"void": True})})
    return changed


def renamed(records) -> list:
    """Deploy rows under an older id, where a later read wrote the same deploy without the repository in its id."""
    out = []
    for rid, r in records.items():
        if r["kind"] == "deploy" and not r.get("void") and (m := OLD_DEPLOY.match(rid)) and not (now := records.get(m[1], {"void": True})).get("void"):
            out.append(dict(r, void=True))
            if now.get("repo") == UNKNOWN != r.get("repo"):  # its work folder is gone; the older row still knew it
                out.append(dict(now, repo=r["repo"]))
    return out


def record_failure(error, part) -> None:
    # A crash before the refresh finishes leaves a failed health record, so the watchdog can say so.
    try:
        health.write(False, [f"{type(error).__name__}: {error}"], "refresh stopped early", part=part)
    except OSError:
        pass


def log_sources(home=HOME) -> list:
    """Every Claude Code and Codex log on this machine. Codex moves finished sessions to archived_sessions."""
    claude, codex = (CLAUDE_HOME, CODEX_HOME) if home == HOME else (home / ".claude", home / ".codex")
    sources = [(claude_file, f) for f in glob.glob(str(claude / "projects/**/*.jsonl"), recursive=True) if "claude-mem-observer" not in f]
    for folder in ("sessions", "archived_sessions"):
        sources += [(codex_file, f) for f in glob.glob(str(codex / folder / "**/*.jsonl"), recursive=True)]
    if home == HOME and api.log_path() and os.path.exists(api.log_path()):
        sources.append((api.parse, api.log_path()))
    return sources


def start_slow(recent) -> subprocess.Popen:
    command = [sys.executable, "-m", "tally", "slow"] + (["--recent"] if recent else [])
    return subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1])


def main(argv=None) -> int:
    try:
        code = dispatch(argv)
        sys.stdout.flush()
        return code
    except BrokenPipeError:  # the reader has gone, as in `tally list | head -1`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


def dispatch(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    name, rest = (argv[0], argv[1:]) if argv and not argv[0].startswith("-") else ("", argv)
    if name == "run":
        return wrap(rest)
    if CONFIG_ERROR:
        print(f"tally: {clean(CONFIG_ERROR, 300)}", file=sys.stderr)
    if name == "help":
        parser().print_help()
        return 0
    if name == "report":
        return report(rest)
    if name == "credits":
        options("credits").parse_args(rest)
        return api.credits()
    if name == "losses":
        return losses.main(rest)
    if name == "usage":
        return usage.main(rest)
    if name == "list":
        p = options("list")
        p.add_argument("-n", type=int, default=20, metavar="ROWS", help="how many (default 20)")
        return look.newest(p.parse_args(rest).n)
    if name == "health":
        a = options("health", ("--notify", "show a desktop notification when something is wrong"),
                    ("--repair", "restart the background service first if it stopped")).parse_args(rest)
        return health.check(notify_on_problem=a.notify, repair=a.repair)
    if name == "service":
        p = options("service")
        p.add_argument("action", choices=("install", "uninstall", "status"))
        return {"install": service.install, "uninstall": service.uninstall, "status": service.show}[p.parse_args(rest).action]()
    if name == "slow":  # started by `tally watch`
        return slow(recent="--recent" in rest)
    if name in ("add", "watch", "doctor"):
        options(name).parse_args(rest)
        if name == "add":
            return add()
        if name == "doctor":
            return look.doctor(log_sources())
        return watch(lambda: refresh(quick=True), start_slow, quiet=health.quiet)
    if name:
        parser().error(f"no command {name!r}; `tally --help` lists them")
    a = parser().parse_args(argv)
    if a.since:
        try:
            datetime.strptime(a.since, "%Y-%m-%d")
        except ValueError:
            parser().error(f"--since takes a day like 2026-12-28, not {a.since!r}")
    code = refresh(github_too=not a.no_github, since=a.since)
    if not (OUT / RECORDS).exists():
        print("  No Claude Code or Codex sessions found yet. `tally run -- COMMAND` times any command, and `tally doctor` says where Tally looked.")
    else:
        print(f"  {OUT / 'Timing.xlsx'}")
    return code


def refresh(github_too=True, quick=False, since=None) -> int:
    try:
        return collect(github_too and not quick, quick, since)
    except Exception as error:
        record_failure(error, "quick")
        raise


def slow(recent=False) -> Optional[int]:
    """What takes too long for a quick refresh: GitHub runs, job outcomes and session costs. It runs beside
    the quick refreshes, so it keeps its own state file and only appends to the record. `recent` reads only the
    repositories that changed in the last hours, which takes few calls, so a finished run shows in about a minute."""
    OUT.mkdir(parents=True, exist_ok=True)
    lock = open(OUT / ("recent.lock" if recent else "slow.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0
    try:
        records, failed = read_records(OUT / RECORDS)[0], []

        def save(new):
            changed = []
            for r in new:
                if records.get(r["id"]) != r:
                    records[r["id"]] = r
                    changed.append(r)
            failed.extend(store_records(changed))

        if recent:
            failed += [p for p in [push()] if p]
            hot = json.loads((OUT / "hot.json").read_text()) if (OUT / "hot.json").exists() else []
            if ORG_NAME:
                going = github_recent(records, save, hot)
                if going is None and not failed:  # its time in the health record stays old, so a long wait shows
                    return 0
                if going is not None:
                    write_json(OUT / "hot.json", going)
            if failed:
                raise OSError(failed[0])
            health.write(True, [], "latest GitHub runs read", part="recent")
            return 0
        read = lambda name: json.loads((OUT / name).read_text()) if (OUT / name).exists() else {}
        state, mine, started = read("state.json"), read("github.json"), time.time()
        health.advance()
        working.append(health.advance)
        restore_lost(records)
        since = state.get("since", datetime.fromtimestamp(started - 3 * 86400, ZONE).date().isoformat())
        if ORG_NAME:
            try:
                last = mine.get("gh_at") or state.get("gh_at")
                # Re-read two days back so runs that finish late are still picked up.
                if github(datetime.fromtimestamp(last - 172800, timezone.utc).date().isoformat() if last else since, records, save):
                    mine["gh_at"] = started
                    write_json(OUT / "github.json", mine)
                    read_added(mine, records, save)
            except (subprocess.SubprocessError, OSError, ValueError) as e:
                failed.append(f"GitHub: {type(e).__name__}: {e}")
        try:
            changed = annotate(records)
            # A quick refresh may have written a newer copy by now: add only the new fields to the newest one.
            newest = read_records(OUT / RECORDS)[0]
            failed.extend(store_records([merged(newest[r["id"]], r) for r in changed]))
        except Exception as e:  # the added fields must not stop the record
            failed.append(f"job outcomes: {type(e).__name__}: {e}")
        cache_sessions(since, records)
        forget_old_answers()
        for problem in (push(), beat() if health.status()[0] else None):  # no sign of life while a loop is down
            if problem:
                failed.append(problem)
        summary = f"{datetime.now(ZONE):%m/%d/%Y %I:%M %p %Z}: GitHub and job outcomes, {len(failed)} problems"
        print("\n".join([summary, *("  " + clean(line, 300) for line in failed[:10])]), flush=True)
        health.write(not failed, [clean(line, 300) for line in failed], summary, part="slow")
        return 1 if failed else 0
    except Exception as error:
        record_failure(error, "recent" if recent else "slow")
        if recent and isinstance(error, (subprocess.SubprocessError, OSError, ValueError)):  # most often no network; the next one is a minute away
            print(f"latest GitHub runs not read: {type(error).__name__}: {clean(getattr(error, 'stderr', None) or error, 200)}", flush=True)
            return 1
        raise


def read_added(mine, records, save) -> None:
    """Read runs again for deploy jobs the settings named since the last pass, one repository at a time. Each is
    marked done as it ends, so a pass that is cut off does not start over."""
    known = set(mine.get("jobs", ()))
    since = datetime.fromtimestamp(time.time() - ADDED_DAYS * 86400, timezone.utc).date().isoformat()
    for repo in sorted({k.split("|")[0] for k in DEPLOY_JOBS if k not in known}):
        keys = {k for k in DEPLOY_JOBS if k.split("|")[0] == repo}
        if not github(since, records, save, {k.rsplit("|", 1)[0] for k in keys - known}, only=repo):
            return
        known |= keys
        mine["jobs"] = sorted(known & set(DEPLOY_JOBS))
        write_json(OUT / "github.json", mine)


def collect(github_too=True, quick=False, since=None) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    lock = open(OUT / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # Not a success: the health record stays as old as the last refresh that ran, so a stuck holder shows.
        print(f"{datetime.now(ZONE):%m/%d/%Y %I:%M %p %Z}: skipped, another refresh is running", flush=True)
        return 0
    try:
        return read_all(github_too, quick, since)
    finally:
        lock.close()


def read_all(github_too, quick, asked=None) -> int:
    store, state_path = OUT / RECORDS, OUT / "state.json"
    records, bad = (latest_records if quick else read_records)(store)
    failed, store_failed = [], []
    if bad:
        failed.append(f"{bad} line(s) in {RECORDS} do not parse and were skipped")
    restored = 0
    try:
        if not quick:  # the slow process does this for the watcher
            restored = restore_lost(records)
        if store.exists() and not (OUT / BACKUP).exists():  # first run with a backup: copy the record into it
            append_to(OUT / BACKUP, [], seed=store)
    except (OSError, TimeoutError) as e:
        store_failed.append(f"restore or backup of {RECORDS} failed: {e}")
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    three_days_ago = datetime.fromtimestamp(time.time() - 3 * 86400, ZONE).date().isoformat()
    since = asked or state.get("since", three_days_ago)
    floor = datetime.fromisoformat(since).replace(tzinfo=ZONE).timestamp()
    seen, started, found = state.get("files", {}) if state.get("v") == SCHEMA else {}, time.time(), []
    changed_logs = []
    for parse, f in log_sources():
        try:
            m = os.path.getmtime(f)
        except OSError:  # moved or removed since it was listed
            continue
        if m >= floor and seen.get(f) != m:
            changed_logs.append((m, f, parse))
    for m, f, parse in sorted(changed_logs, key=lambda c: c[:2], reverse=True):
        if quick and time.time() - started > QUICK_READ:
            break
        try:
            got = [r for r in json.loads(json.dumps(list(parse(f)))) if r["start"] >= floor]
            found += got + retired(records, got, floor)
            seen[f] = m
        except Exception as e:  # one odd log must not stop the record
            failed.append(f"{f}: {type(e).__name__}: {e}")

    wrote = []

    def save(new):
        changed = []
        for r in new:
            # A re-read log does not know what annotate added; keep it.
            old = records.get(r["id"], {})
            r.update({k: old[k] for k in (*FIELDS, "was") if k in old and k not in ("commits", "repo")})
            if old.get("commits"):
                r["commits"] = joined(r.get("commits"), old["commits"])
            if old and r.get("subjects") != old.get("subjects"):  # more to find: judge it again
                r.pop("rule", None)
            if r.get("repo") in (UNKNOWN, "") and old.get("repo"):  # a work folder that has since been removed
                r["repo"] = old["repo"]
            if old and old["start"] != r["start"]:
                r["was"] = old["start"]  # the web table sorts by start, so the copy under the old one must go
            if old != r:
                records[r["id"]] = r
                changed.append(r)
        wrote.extend(changed)
        problems = store_records(changed)
        store_failed.extend(problems)
        failed.extend(problems)

    names = session_names()
    save([dict(r, thread=name_of(r, names) or r["thread"]) for r in found])
    save(named(records.values(), names))
    save(misfiled(records))
    save(short_repos(records.values()))
    save(renamed(records))
    save(located(records.values()))
    if ORG_NAME and github_too:
        try:
            # Re-read two days back so runs that finish late are still picked up.
            gh_since = since if asked or "gh_at" not in state else datetime.fromtimestamp(state["gh_at"] - 172800, timezone.utc).date().isoformat()
            if github(gh_since, records, save):
                state["gh_at"] = started
        except (subprocess.SubprocessError, OSError, ValueError) as e:
            failed.append(f"GitHub: {type(e).__name__}: {e}")
    try:
        pull(records, save)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
        if not limit_used_up(e):
            failed.append(f"queue: {type(e).__name__}: {e}")
    if not quick:
        try:
            save(annotate(records))
        except Exception as e:  # the added fields must not stop the record
            failed.append(f"job outcomes: {type(e).__name__}: {e}")
    state.update(since=since, files=seen, v=SCHEMA)
    if store_failed:  # keep the old state, so the next run reads these sources again
        failed.append("state not saved; the next run reads the sources again")
    else:
        write_json(state_path, state)
    sheet = OUT / "Timing.xlsx"
    # Rows written by `tally add`, `tally run` or the slow refresh leave the record newer than the sheet.
    # The web copy goes first, and a quick refresh leaves the sheet for a minute: it takes the longest by far.
    if problem := push(most=QUICK_ROWS if quick else None):
        failed.append(problem)
    if quick and sheet.exists() and time.time() - sheet.stat().st_mtime < SHEET_EVERY:
        counts = f"{len(wrote)} new or changed rows"
    elif wrote or restored or not sheet.exists() or (store.exists() and store.stat().st_mtime > sheet.stat().st_mtime):
        if quick:
            records = latest_records(store)[0]
        d, w = build(records, since, cached=quick)
        counts = f"{d} deploys, {w} other rows"
    else:
        counts = "nothing new"
    summary = f"{datetime.now(ZONE):%m/%d/%Y %I:%M %p %Z}: {counts}, {len(failed)} problems"
    print(summary, flush=True)
    if restored:
        print(f"  {restored} record(s) put back into {RECORDS} from {BACKUP}")
    for line in failed[:10]:
        print("  " + clean(line, 300))
    health.write(not failed, [clean(line, 300) for line in failed], summary)
    # Exit non-zero on problems, so launchctl's last exit code shows them too.
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
