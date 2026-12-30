"""tally/look.py - `tally list` and `tally doctor`: the newest rows, and what Tally found on this machine."""
from datetime import datetime
import shutil
import subprocess

from . import __version__, service
from .store import (
    CLAUDE_HOME,
    CODEX_HOME,
    CONFIG,
    CONFIG_ERROR,
    CONFIG_PATH,
    ORG_NAME,
    OUT,
    RECORDS,
    ZONE,
    ZONE_NAME,
    count_once,
    dur,
    read_records,
)

KNOWN = {"clones_dir", "command_wrappers", "data_dir", "deploy_jobs", "env_vars", "github_org", "github_owner", "github_token_file", "heartbeat",
         "launchd_label", "location", "model_order", "prices", "api_log", "grants", "push", "queue", "session_url", "timezone"}


def newest(most=20) -> int:
    rows = sorted(count_once(read_records(OUT / RECORDS)[0].values()), key=lambda r: r["end"])[-most:] if most > 0 else []
    if not rows:
        print("Nothing recorded yet. Run `tally` to read your session logs, or `tally run -- COMMAND` to time a command.")
        return 0
    print(f"{'Start':<20}{'Total':>8}  {'Kind':<14}{'Repository':<18}{'Result':<16}What")
    for r in rows:
        total = "" if r.get("end_note") else dur(r["end"] - r["start"])
        what = "; ".join(r.get("what") or []) or r.get("thread") or ""
        print(f"{datetime.fromtimestamp(r['start'], ZONE):%m/%d/%Y %I:%M %p} {total:>8}  {r['kind'][:13]:<14}{(r.get('repo') or '')[:17]:<18}"
              f"{str(r.get('result') or '')[:15]:<16}{what[:70]}")
    return 0


def github_state() -> tuple:
    if not ORG_NAME:
        return True, "not read; name an account under `github_owner` in settings to add its Actions runs"
    if not shutil.which("gh"):
        return False, f"{ORG_NAME}, but `gh` is not installed: https://cli.github.com"
    try:
        ok = subprocess.run(["gh", "api", "user"], capture_output=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    return ok, f"{ORG_NAME}" if ok else f"{ORG_NAME}, but `gh` is not signed in: run `gh auth login`"


def doctor(sources) -> int:
    """Print what Tally found and what is missing. Exit 1 when something set up does not work."""
    claude = sum(str(CLAUDE_HOME) in str(f) for _, f in sources)
    unknown = sorted(set(CONFIG) - KNOWN)
    records = len(read_records(OUT / RECORDS)[0])
    up = service.place().exists()
    rows = [
        (True, "Version", __version__),
        (not CONFIG_ERROR and not unknown, "Settings", CONFIG_ERROR or (f"{CONFIG_PATH} has names Tally does not know: {', '.join(unknown)}" if unknown
                                                                       else str(CONFIG_PATH) if CONFIG_PATH.exists() else f"defaults; {CONFIG_PATH} is optional")),
        (True, "Record", f"{records} rows in {OUT / RECORDS}"),
        (True, "Time zone", ZONE_NAME),
        (True, "Claude Code", f"{claude} session logs in {CLAUDE_HOME}" if claude else f"no session logs in {CLAUDE_HOME}"),
        (True, "Codex", f"{len(sources) - claude} session logs in {CODEX_HOME}" if len(sources) > claude else f"no session logs in {CODEX_HOME}"),
        (bool(shutil.which("git")), "git", "found" if shutil.which("git") else "not installed; needed to name repositories and follow fixes"),
        (github_state()[0], "GitHub", github_state()[1]),
        (True, "Session costs", "from ccusage" if shutil.which("ccusage") else "left out; they need ccusage: https://github.com/ryoppippi/ccusage"),
        (not up or service.running(), "Background", "not installed; `tally service install` adds it" if not up else "running" if service.running() else "installed but not running"),
    ]
    for ok, name, text in rows:
        print(f"{'ok ' if ok else 'FIX'}  {name:<14}{text}")
    return 0 if all(ok for ok, _, _ in rows) else 1
