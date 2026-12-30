# tally/store.py - Settings, the record store (locked appends and backup), and helpers every adapter uses.
"""Settings, the pattern that tells a deploy command, and small helpers every adapter uses."""
from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone, tzinfo
import fcntl
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import threading
import time
from zoneinfo import ZoneInfo

HOME = Path.home()
UNKNOWN = "unknown"
SCHEMA = 12
# Settings are optional and live outside the repo; docs/settings.md lists the keys.
CONFIG_PATH = Path(os.environ.get("TALLY_CONFIG", HOME / ".config/tally/config.json"))
# A bad settings file must not stop `tally run` from running the command: fall back to defaults and say so.
CONFIG_ERROR = ""
try:
    CONFIG = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
    if not isinstance(CONFIG, dict):
        raise ValueError("the settings file must hold one JSON object")
except (OSError, ValueError) as e:
    CONFIG, CONFIG_ERROR = {}, f"settings not read from {CONFIG_PATH}: {e}"
OUT = Path(str(CONFIG.get("data_dir", "~/.local/share/tally"))).expanduser()
# The organization or personal account whose Actions runs are read. `github_org` is the older name of the setting.
ORG_NAME = CONFIG.get("github_owner") or CONFIG.get("github_org", "")
CLONES = Path(str(CONFIG.get("clones_dir", "~/code"))).expanduser()


def local_zone() -> tuple[tzinfo, str]:
    """This machine's time zone and its name, for when the settings name none."""
    name = os.environ.get("TZ", "").lstrip(":") or os.path.realpath("/etc/localtime").partition("zoneinfo/")[2]
    try:
        return ZoneInfo(name), name
    except (KeyError, ValueError, OSError):
        return timezone.utc, "UTC"


ZONE, ZONE_NAME = local_zone()
if named_zone := CONFIG.get("timezone"):
    try:
        ZONE, ZONE_NAME = ZoneInfo(str(named_zone)), str(named_zone)
    except (KeyError, ValueError, OSError) as e:
        CONFIG_ERROR = CONFIG_ERROR or f"timezone not used ({e}); using {ZONE_NAME}"
# Where Claude Code and Codex keep their files. Both tools let these variables move them.
CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude").expanduser()
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or HOME / ".codex").expanduser()
# A token limited to the organization, in an owner-only file, so its reads work with the keychain locked
TOKEN_FILE = str(CONFIG.get("github_token_file", ""))
# "repo|workflow file|job name": environment
DEPLOY_JOBS = CONFIG.get("deploy_jobs", {})
# The address a cloud session opens at, up to its id. Queued rows carry only the id.
SESSION_URL = CONFIG.get("session_url", "")
# Model names from weaker to stronger, one list per maker, to tell when a job was handed to a stronger model
MODEL_ORDER = CONFIG.get("model_order") or [["haiku", "sonnet", "opus", "fable"]]
# Where this machine's own work runs, for the Location column
LOCATION = CONFIG.get("location") or ("Mac" if sys.platform == "darwin" else platform.system())
# Rows written on machines that cannot reach this record: {"repo": "owner/name", "branch": "tally-queue"}
QUEUE = CONFIG.get("queue") or {}
TESTS = re.compile(r"\b(npm (run )?(test|check|build)|make [\w-]*(check|test|behavior|budget|content|build)|pytest|vitest|playwright test|node --test|tsc\b|terraform (validate|plan)|unittest)")
BLOCKED = re.compile(r"permission[^.]{0,40}denied|was blocked|blocked by|doesn't want to proceed|denied by|refused by (a |the )?hook", re.I)


def _deploy_command(wrappers):
    return re.compile(
        r"^(?:[A-Z_][A-Z0-9_]*=\S+\s+)*(?:(?:bash|sh|node|python3|time|nohup|caffeinate(?: -\w+)*|timeout \S+" + "".join("|" + w for w in wrappers) + r")\s+)*"
        r"(?:(?P<a>aws\b(?!.*--dryrun).*\b(?:s3 sync(?!\s+(?:--\S+\s+)*[\"']?s3://)|cloudfront create-invalidation|lambda update-function-code|amplify start-job)\b)"
        r"|(?P<t>terraform\b(?:\s+-chdir=\S+)?\s+apply\b)|(?P<s>\S*deploy[\w-]*\.(?:sh|mjs|py)\b)|(?P<m>(?:make|npm run)\s+[\w:-]*deploy))")


try:
    DEPLOY_COMMAND = _deploy_command([str(w) for w in CONFIG.get("command_wrappers", [])])
except re.error as e:  # a bad wrapper pattern in settings is reported, not fatal
    CONFIG_ERROR = CONFIG_ERROR or f"command_wrappers not used ({e})"
    DEPLOY_COMMAND = _deploy_command([])
SECRET = re.compile(r"(AKIA|ASIA)[A-Z0-9]{12,}|\b(sk|rk|pk|whsec|ghp|gho|github_pat)_\w{8,}|[\w.+-]+@[\w-]+\.[\w.]+|\b(?=[A-Za-z_+=-]*\d)(?![0-9a-f]{40}\b)[A-Za-z0-9_+=-]{40,}")
RECORDS, BACKUP = "records.jsonl", "records.backup.jsonl"
RECHECK = 2  # seconds for another writer to finish its second file
LOCK_WAIT = 10  # seconds to wait for another writer before reporting the record as not saved


def clean(s, n=220) -> str:
    return SECRET.sub("[removed]", " ".join(str(s).split()))[:n]


def moment(text) -> float:
    """A date or time a person typed, such as "2026-12-28" or "2026-12-28 13:00", in the time zone of the settings."""
    try:
        return datetime.fromisoformat(text).replace(tzinfo=ZONE).timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a time like 2026-12-28 or '2026-12-28 13:00'") from None


def ts(s) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def write_json(path, value) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value))
    os.replace(tmp, path)


def lines_of(path) -> Iterator:
    """A log's lines, one at a time: some logs are hundreds of megabytes."""
    with open(path, errors="ignore") as log:
        yield from log


def span(intervals) -> float:
    total, last = 0, 0
    for a, b in sorted(intervals):
        total += max(0, b - max(a, last))
        last = max(last, b)
    return total


def dur(sec) -> str:
    sec = int(round(sec))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}h {m:02}m" if h else f"{m}m {s:02}s" if m else f"{s}s"


HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1.*?^\s*\2\s*$", re.S | re.M)


def token_env(args) -> dict | None:
    """The environment for a `gh api` call about the organization's repositories, or None for gh's own sign-in.
    The token can't read anything else, so other calls keep the sign-in."""
    if not (TOKEN_FILE and ORG_NAME and args[:2] == ["gh", "api"] and any(a.startswith(f"repos/{ORG_NAME}/") for a in args)):
        return None
    try:
        token = Path(TOKEN_FILE).expanduser().read_text().strip()
    except OSError:
        return None
    return {**os.environ, "GH_TOKEN": token} if token else None


def sh(args, cwd=None) -> str | None:
    return subprocess.run(args, cwd=cwd, env=token_env(args), capture_output=True, text=True, timeout=120, check=True).stdout


limit = {}  # GitHub's hourly limit and what is left of it, from the headers of its last answer


def note_limit(head) -> None:
    limit.update({k.lower(): int(v) for k, v in re.findall(r"^x-ratelimit-(remaining|limit): *(\d+)", head, re.I | re.M)})


def unchanged_or_new(path, run=sh) -> dict | None:
    """A GitHub answer that is asked for again and again. GitHub does not count a question whose answer has not
    changed, so the last answer is kept with its tag."""
    folder = OUT / "gh-cache"
    place = folder / f"{hashlib.sha1(path.encode()).hexdigest()}.json"
    try:
        held = json.loads(place.read_text())
    except (OSError, ValueError):
        held = {}
    ask = ["gh", "api", "-i", path] + (["-H", f"If-None-Match: {held['tag']}"] if held.get("tag") else [])
    try:
        answer = run(ask)
    except subprocess.CalledProcessError as e:  # gh ends with an error on "304 Not Modified"
        if held and " 304" in (e.stdout or "").split("\n", 1)[0]:
            note_limit(e.stdout)
            os.utime(place)
            return held["body"]
        note_limit(e.stdout or "")
        raise
    head, _, body = answer.replace("\r\n", "\n").partition("\n\n")
    note_limit(head)
    body, tag = json.loads(body), re.search(r"^etag: *(.+)$", head, re.I | re.M)
    if tag:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = place.with_name(f"{place.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"tag": tag[1].strip(), "body": body}))
        os.replace(tmp, place)
    return body


def limit_used_up(error) -> bool:
    """Whether GitHub refused because nothing is left of the hourly limit: a wait, not a failure."""
    refused = re.match(r"\S+ (403|429)\b", getattr(error, "stdout", None) or "")
    return bool(refused) and limit.get("remaining") == 0


def forget_old_answers() -> None:
    for old in (OUT / "gh-cache").glob("*"):
        try:
            if time.time() - old.stat().st_mtime > 3 * 86400:
                old.unlink()
        except OSError:  # another process removed it first
            pass


@lru_cache(maxsize=None)
def origin(folder) -> str:
    try:
        return sh(["git", "-C", folder, "config", "--get", "remote.origin.url"]).strip().rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]
    except (subprocess.SubprocessError, OSError):
        return ""


def repo_of(command, cwd) -> str:
    """The git remote of the folder the command ran in; unknown once a folder is gone."""
    for path in reversed([cwd or "", *re.findall(r"(?:cd\s+|-chdir=)[\"']?([^\s\"';&|)]+)", command)]):
        full = Path(cwd or HOME) / os.path.expanduser(path)
        if path and full.is_dir() and (name := origin(str(full))):
            return name
    return UNKNOWN


ENVIRONMENTS = "dev|staging|prod"


def env_of(command, label) -> str:
    """The target named in the command wins over words in its description."""
    for text, pattern in ((command, rf"(?:envs/|deploy[-_:]|[-_])({ENVIRONMENTS})\b"), (label.lower(), rf"\b({ENVIRONMENTS})(?:elopment|uction)?\b")):
        found = set(re.findall(pattern, text))
        if len(found) == 1:
            return found.pop()
    return UNKNOWN


# The record is append-only. Every writer (`tally run`, the collector) appends whole lines under one lock,
# and each line goes to a backup copy in the same folder. Nothing in tally deletes or truncates either file.

@contextmanager
def _writer_lock(folder):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(folder / "records.lock", "a") as lock:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"another tally process still held the lock after {LOCK_WAIT}s") from None
                time.sleep(0.05)
        yield


def append_to(path, records, seed=None) -> None:
    """Append records as whole lines in one write, fsynced. A line torn by a crash is closed off first.
    If the file is new and `seed` exists, its lines are copied in first (used to start the backup)."""
    data = b"".join((json.dumps(r) + "\n").encode() for r in records)
    with _writer_lock(path.parent):
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)  # read too, to check the last byte
        try:
            size = os.fstat(fd).st_size
            if size == 0 and seed is not None and seed.exists():
                data = seed.read_bytes() + data
            elif size and os.pread(fd, 1, size - 1) != b"\n":
                data = b"\n" + data
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)


def store_records(records) -> list:
    """Write records to the record and its backup. Returns problems; an empty list means both have them.
    The backup is written first, seeded from the record, so the record never holds a line the backup lacks."""
    problems = []
    if not records:
        return problems
    main, backup = OUT / RECORDS, OUT / BACKUP
    for path, seed in ((backup, main), (main, None)):
        try:
            append_to(path, records, seed)
        except (OSError, TimeoutError) as e:
            problems.append(f"{path.name} not written: {e}")
    return problems


def count_once(records) -> list:
    """The records to report. A deploy stored both with a repo and as unknown (two ids, one session and env,
    one inside the other in time and labels, sharing an exact start or end) is left in the record and counted
    once: the one that covers the other stays, and of two equal ones, the one that names the repo."""
    def stem(r):  # older deploy ids ended in ":<repo>"; a re-read now writes the same deploy without it
        return r["id"].removesuffix(f":{r.get('repo')}") if r.get("kind") == "deploy" else r["id"]

    records = [r for r in records if not r.get("void")]  # a row a later version found to be wrong
    records = list({(stem(r), r.get("repo")): r for r in records}.values())  # the newest copy stays
    groups, drop = defaultdict(list), set()
    for r in records:
        if r.get("kind") == "deploy" and r.get("session"):
            groups[(r["session"], r.get("env"))].append(r)

    def covers(a, b):
        # A shared timestamp marks the same command; overlap alone can be two commands run side by side.
        return (a["start"] <= b["start"] and b["end"] <= a["end"] and (a["start"] == b["start"] or a["end"] == b["end"])
                and set(b.get("what") or []) <= set(a.get("what") or []))

    for group in groups.values():
        unnamed = [r for r in group if r.get("repo") == UNKNOWN]
        named = [r for r in group if r.get("repo") != UNKNOWN]
        drop.update(u["id"] for u in unnamed if any(covers(n, u) for n in named))
        drop.update(n["id"] for n in named if any(u["id"] not in drop and covers(u, n) for u in unnamed))
    return [r for r in records if r["id"] not in drop]


def restore_lost(records) -> int:
    """Put back rows that reached the backup but not the record, such as when a write failed between the two.
    The backup is written first, so a row another process is writing now can be in it alone: look again before
    calling it lost. Returns how many were put back."""
    held = read_records(OUT / BACKUP)[0]
    if not held.keys() - records.keys():
        return 0
    time.sleep(RECHECK)
    now = read_records(OUT / RECORDS)[0]
    lost = [r for k, r in held.items() if k not in now]
    records.update((k, now.get(k, r)) for k, r in held.items() if k not in records)
    if lost:
        append_to(OUT / RECORDS, lost)
    return len(lost)


_held = {}  # path -> (file, how far it was read, rows, lines that do not parse), for a process that asks again and again


def latest_records(path) -> tuple:
    """`read_records` for the watcher: after the first time it reads only the lines added since. The record is
    append-only, so what was read before stays true. Another or a shorter file is read from the start."""
    try:
        now = path.stat()
    except OSError:
        return {}, 0
    file, offset, records, bad = _held.get(path, (None, 0, {}, 0))
    if file != now.st_ino or now.st_size < offset:
        offset, records, bad = 0, {}, 0
    with path.open("rb") as f:
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):  # still being written
                break
            offset += len(raw)
            try:
                record = json.loads(raw)
                records[record["id"]] = record
            except (ValueError, KeyError, TypeError):
                bad += 1
    _held[path] = now.st_ino, offset, records, bad
    return dict(records), bad


def read_records(path) -> tuple:
    """Newest line per id wins. Lines that do not parse are skipped and counted, never fatal."""
    records, bad = {}, 0
    if path.exists():
        with path.open("rb") as f:
            for raw in f:
                try:
                    record = json.loads(raw)
                    records[record["id"]] = record
                except (ValueError, KeyError, TypeError):
                    bad += 1
    return records, bad
