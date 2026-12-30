"""tally/health.py - Records whether each refresh worked. A stopped or stuck refresh is restarted, then reported."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from . import service
from .store import OUT

# The watcher runs two loops. Each reports for itself, so one that stops cannot hide behind the other.
# GitHub's limit renews every hour, so the latest runs are never more than about that far behind.
STALE_AFTER = {"quick": 900, "slow": 2700, "recent": 5400}
NAMES = {"quick": "session logs and queued rows", "slow": "GitHub and job outcomes", "recent": "the latest GitHub runs"}
LONGEST_PASS = 4 * 3600  # a pass that is still getting on is left alone up to here
FAILING_AFTER = 900  # a short network loss clears by itself; say so only when it lasts
# Repeat an unchanged problem at most this often, so a stuck log does not notify all day.
RENOTIFY_AFTER = 6 * 3600


def advance(folder=None) -> None:
    """The slow pass calls this as it gets on, so a long one is not taken for a stuck one."""
    path_of(folder).with_name("slow.alive").touch()


def quiet(folder=None, now=None) -> float:
    """Seconds since the slow pass last got on."""
    try:
        return (time.time() if now is None else now) - path_of(folder).with_name("slow.alive").stat().st_mtime
    except OSError:
        return float("inf")


def path_of(folder=None) -> Path:
    return Path(folder or OUT) / "health.json"


def read(folder=None) -> dict | None:
    """The last saved record, or None when there is none or it cannot be read."""
    try:
        record = json.loads(path_of(folder).read_text())
        return record if isinstance(record, dict) else None
    except (OSError, ValueError):
        return None


def update(change, folder=None) -> None:
    """Read, change and save the file under a lock: the two loops write it at the same time."""
    target = path_of(folder)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target.with_name("health.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = read(folder) or {}
        change(record)
        temp = target.with_name(f"health.json.{os.getpid()}.tmp")
        temp.write_text(json.dumps(record))
        temp.replace(target)


def write(ok, problems, summary, folder=None, now=None, part="quick") -> None:
    """Save the outcome of one refresh of one part."""
    now = time.time() if now is None else now

    def change(record):
        parts = record.setdefault("parts", {})
        before = parts.get(part, {})
        parts[part] = {
            "at": now, "ok": ok, "summary": summary,
            "problems": [" ".join(str(p).split())[:300] for p in problems[:10]],
            "good_at": now if ok else before.get("good_at"),
            "failing_since": None if ok else before.get("failing_since") or now,
        }

    update(change, folder)


def status(folder=None, now=None) -> tuple:
    """Return (healthy, one line for a person to read, whether a restart could help)."""
    now = time.time() if now is None else now
    parts = (read(folder) or {}).get("parts") or {}
    if "quick" not in parts:
        return False, "Tally has no saved refresh yet, or its health file cannot be read. Run `tally` once.", True
    for part, limit in STALE_AFTER.items():
        at = parts.get(part, {}).get("at")
        if part != "quick" and at is None:  # not run yet, or GitHub is not set up
            continue
        if part == "slow" and now - at < LONGEST_PASS and quiet(folder, now) < limit:
            continue
        if now - at > limit:
            return False, f"Tally has not read {NAMES[part]} for {int((now - at) // 60)} minutes.", part != "recent"
    for part, state in parts.items():
        if not state["ok"] and now - state["failing_since"] >= FAILING_AFTER:
            first = state["problems"][0] if state["problems"] else state["summary"]
            return False, f"Tally has failed to read {NAMES.get(part, part)} for {int((now - state['failing_since']) // 60)} minutes: {first}", False
    waiting = [NAMES.get(p, p) for p, s in parts.items() if not s["ok"]]
    return True, f"Tally refreshed OK: {parts['quick']['summary']}" + (f" ({waiting[0]} failed just now; trying again)" if waiting else ""), False


def notify(message) -> None:
    """Show a desktop notification in the logged-in session."""
    if sys.platform != "darwin":
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", "Tally", message], capture_output=True, timeout=30, check=False)
        return
    text = message.replace("\\", "\\\\").replace('"', '\\"')
    subprocess.run(["osascript", "-e", f'display notification "{text}" with title "Tally"'], capture_output=True, timeout=30, check=False)


def restart() -> None:
    """Stop the watcher, however it is stuck, and start it again."""
    service.restart()


def check(notify_on_problem=False, folder=None, now=None, repair=False, wait=time.sleep) -> int:
    """Print the status and return the exit code: 0 when healthy, 1 when not. With `repair`, a refresh that
    stopped is restarted first and reported only if that did not help. This also covers a computer that just woke."""
    fixed = now is not None
    now = now if fixed else time.time()
    healthy, message, restartable = status(folder, now)
    if repair and not healthy and restartable:
        print(f"{message} Restarting it.")
        restart()
        for _ in range(12):
            wait(10)
            healthy, message, restartable = status(folder, now if fixed else time.time())
            if healthy:
                break
    print(message)
    if healthy or not notify_on_problem:
        return 0 if healthy else 1
    record = read(folder) or {}
    # Compare without the minutes, which change on every look.
    kind = "".join(c for c in message if not c.isdigit())
    if record.get("notified") != kind or now - (record.get("notified_at") or 0) > RENOTIFY_AFTER:
        notify(message)
        update(lambda r: r.update(notified=kind, notified_at=now), folder)
    return 1
