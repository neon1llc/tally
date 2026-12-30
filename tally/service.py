"""tally/service.py - Keeps `tally watch` running in the background: a launchd agent on macOS, a systemd user service on Linux."""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

from .store import CONFIG, CONFIG_PATH, HOME, OUT

LABEL = CONFIG.get("launchd_label") or "local.tally"  # the launchd job's name
UNIT = "tally.service"
MARK = "Written by `tally service install`"
CODE = Path(__file__).resolve().parents[1]  # where `python -m tally` finds this package, installed or in a clone
KEPT = ("TALLY_CONFIG", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "TZ")  # a background service does not see the shell's own


def mac() -> bool:
    return sys.platform == "darwin"


def place(home=HOME) -> Path:
    if mac():
        return home / "Library/LaunchAgents" / f"{LABEL}.plist"
    return Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "systemd/user" / UNIT


def variables() -> dict:
    """The shell's PATH, so the service finds `git` and `gh` where the shell does, and any variable that moves a folder."""
    return {"PATH": os.environ.get("PATH", os.defpath), **{k: os.environ[k] for k in KEPT if os.environ.get(k)}}


def quoted(value) -> str:
    """One word or assignment for a systemd unit file."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def text_of(python=sys.executable) -> bytes:
    if mac():
        return plistlib.dumps({
            "Label": LABEL, "ProgramArguments": [python, "-m", "tally", "watch"], "WorkingDirectory": str(CODE),
            "EnvironmentVariables": variables(), "RunAtLoad": True, "KeepAlive": True, "ProcessType": "Background",
            "StandardOutPath": str(OUT / "watch.log"), "StandardErrorPath": str(OUT / "watch.log"),
        })
    lines = [f"# {MARK}", "[Unit]", "Description=Tally: keeps the record of timed work current", "", "[Service]",
             f"ExecStart={quoted(python).replace('$', '$$')} -m tally watch", f"WorkingDirectory={str(CODE).replace('%', '%%')}",
             *(f"Environment={quoted(f'{k}={v}')}" for k, v in variables().items()),
             "Restart=always", "RestartSec=10", "", "[Install]", "WantedBy=default.target", ""]
    return "\n".join(lines).encode()


def call(*command) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)


def domain() -> str:
    return f"gui/{os.getuid()}"


def running() -> bool:
    if mac():
        return "state = running" in call("launchctl", "print", f"{domain()}/{LABEL}").stdout
    return bool(shutil.which("systemctl")) and call("systemctl", "--user", "is-active", UNIT).stdout.strip() == "active"


def restart() -> None:
    """Stop the watcher, however it is stuck, and start it again."""
    if mac():
        call("launchctl", "kickstart", "-k", f"{domain()}/{LABEL}")
    elif shutil.which("systemctl"):
        call("systemctl", "--user", "restart", UNIT)


def own(path) -> bool:
    """Whether the file there is one this module wrote, or a job set up by hand."""
    if not mac():
        return MARK in path.read_text(errors="ignore")
    try:
        return plistlib.loads(path.read_bytes()).get("ProgramArguments", [])[1:] == ["-m", "tally", "watch"]
    except (ValueError, plistlib.InvalidFileException):
        return False


def install() -> int:
    path = place()
    if not mac() and not shutil.which("systemctl"):
        print("tally: no systemd here. Keep `tally watch` running with the tool this system uses.", file=sys.stderr)
        return 1
    if path.exists() and not own(path):
        print(f"tally: {path} was not made by Tally, so it stays as it is. Remove it first to replace it.", file=sys.stderr)
        return 1
    OUT.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text_of())
    if mac():
        call("launchctl", "bootout", f"{domain()}/{LABEL}")  # an older copy, if one runs
        done = call("launchctl", "bootstrap", domain(), str(path))
    else:
        call("systemctl", "--user", "daemon-reload")
        done = call("systemctl", "--user", "enable", UNIT)
        if done.returncode == 0:
            done = call("systemctl", "--user", "restart", UNIT)
    if done.returncode:
        print(f"tally: {path} is written, but it did not start: {(done.stderr or done.stdout).strip()}", file=sys.stderr)
        return 1
    print(f"Tally now runs in the background, and starts when you sign in.\n  {path}\n`tally service uninstall` stops and removes it.")
    return 0


def uninstall() -> int:
    path = place()
    if not path.exists():
        print("No background service is installed.")
        return 0
    if not own(path):
        print(f"tally: {path} was not made by Tally, so it stays as it is.", file=sys.stderr)
        return 1
    if mac():
        call("launchctl", "bootout", f"{domain()}/{LABEL}")
    else:
        call("systemctl", "--user", "disable", "--now", UNIT)
    path.unlink()
    if not mac():
        call("systemctl", "--user", "daemon-reload")
    print(f"The background service is stopped and removed. Your record is still in {OUT}, and settings, if any, in {CONFIG_PATH}.")
    return 0


def show() -> int:
    if not place().exists():
        print("No background service is installed. `tally service install` adds one.")
        return 1
    up = running()
    print(f"The background service is {'running' if up else 'installed but not running'}.\n  {place()}")
    return 0 if up else 1
