"""tally/commits.py - Reads the clones on this machine: who holds a commit, which check first contained it, and what a fix repaired."""
from __future__ import annotations

from collections import Counter, defaultdict
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import subprocess
import time

from .store import CLONES, HOME, origin, sh

CARRY = 2 * 86400  # a check run answers for commits it is the first to contain, up to this much older
SHARED = re.compile(r"(^|/)(CHANGELOG|README)[^/]*$|(^|[/.-])lock(\.json|\.yaml)?$", re.I)  # many jobs touch these
UNTOLD = ()  # git cannot trace a fix that may be the one, so nobody can say that none followed
TRIVIAL = re.compile(r"^\s*(import\b|from\s+\S+\s+import\b|export\b.*\bfrom\b|[\W_]*$)|\brequire\(")  # lines every change passes through
COMMENT = re.compile(r"^\s*(//|#(\s|!|$)|/?\*|<!--|\{/\*|--\s)")  # outside Markdown, where these are headings and lists
BLAME_TIME = 300  # seconds a pass spends on finding what new fixes repaired


@lru_cache(maxsize=None)
def clones() -> dict:
    found = {}
    for pattern in ("*/.git", "*/*/.git", "*/*/*/.git"):
        for git in CLONES.glob(pattern):
            if git.is_dir() and (name := origin(str(git.parent))):
                found.setdefault(name, str(git.parent))
    return found


@lru_cache(maxsize=None)
def top(path) -> str:
    """The top folder of the clone that holds `path`: git names files from there."""
    try:
        return sh(["git", "-C", path, "rev-parse", "--show-toplevel"]).strip()
    except (subprocess.SubprocessError, OSError):
        return ""


def clone_of(repo, folder) -> str | None:
    path = folder.replace("~", str(HOME), 1)
    return Path(path).is_dir() and origin(path) == repo and top(path) or clones().get(repo)


@lru_cache(maxsize=None)
def graph(path) -> dict:
    """Each commit's time and parents, by the first 7 characters of its hash."""
    try:
        rows = (line.split() for line in sh(["git", "-C", path, "log", "--all", "--format=%H %ct %P"]).splitlines())
        return {h[:7]: (int(at), [p[:7] for p in parents]) for h, at, *parents in rows}
    except (subprocess.SubprocessError, OSError):
        return {}


@lru_cache(maxsize=None)
def holders() -> dict:
    """Short hash -> the repositories whose clone holds it."""
    found = defaultdict(set)
    for name, path in clones().items():
        for sha in graph(path):
            found[sha].add(name)
    return found


def carriers(commits, runs) -> dict:
    """Commit -> (the first checked commit that contains it, every commit that one was first to contain). Most
    commits are pushed or merged together and only the last is checked. `runs` is (start, hash), oldest first."""
    found = {}
    for start, tip in runs:
        reached, look = set(), [tip]
        while look:
            c = look.pop()
            if c in found or c in reached or c not in commits or commits[c][0] < start - CARRY:
                continue
            reached.add(c)
            look += commits[c][1]
        own = frozenset(c for c in reached if len(commits[c][1]) < 2)  # merges are nobody's work
        found.update((c, (tip, own)) for c in reached)
    return found


def history(repo, folder) -> list | None:
    """Every commit on every branch as (author time, short hash, subject, files), oldest first; None without a clone."""
    path = clone_of(repo, folder)
    return log_of(path) if path else None


@lru_cache(maxsize=None)
def log_of(path) -> list | None:
    """`history` of one clone, read once however many folders of it the jobs ran in."""
    try:
        out = sh(["git", "-C", path, "-c", "core.quotepath=off", "log", "--all", "--no-merges", "--name-only", "--format=%x01%at%x09%h%x09%s"])
    except (subprocess.SubprocessError, OSError):
        return None
    commits = []
    for block in out.split("\x01")[1:]:
        head, *files = block.strip("\n").split("\n")
        at, sha, subject = head.split("\t", 2)
        commits.append((int(at), sha, subject, frozenset(f for f in files if f and not SHARED.search(f))))
    return sorted(commits)


class Mended:
    """Which commits a fix repaired: the ones that wrote the lines it changed or removed, from `git blame` (the SZZ
    method). Two jobs in the same file are then told apart. A fix that only adds lines names nobody. The answer never
    changes, so it is kept; a pass works out new ones for `BLAME_TIME` and leaves the rest to the next."""

    def __init__(self, place=None, run=sh, clock=time.monotonic):
        self.place, self.run, self.clock, self.new, self.stop = place, run, clock, False, clock() + BLAME_TIME
        try:
            self.held = json.loads(place.read_text())
        except (OSError, ValueError, AttributeError):
            self.held = {}

    def by(self, path, sha) -> dict | tuple | None:
        """Short hash -> how many of the lines the fix `sha` changed or removed it wrote, UNTOLD, or None when that
        is not worked out yet."""
        if sha[:7] not in self.held:
            if self.clock() > self.stop:
                return None
            try:
                self.held[sha[:7]], self.new = self.blame(path, sha), True
            except (subprocess.CalledProcessError, ValueError):  # git cannot say, such as in a cut-off history
                self.held[sha[:7]] = None  # kept, so it is not asked again
            except (subprocess.SubprocessError, OSError):
                return None
        return UNTOLD if self.held[sha[:7]] is None else self.held[sha[:7]]

    def blame(self, path, sha) -> dict | None:
        lines, name = defaultdict(list), None
        for line in self.run(["git", "-C", path, "-c", "core.quotepath=off", "show", "--format=", "-U0", "-w", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", sha]).splitlines():
            if line.startswith("--- "):
                name = line[6:].rstrip("\t") if line.startswith("--- a/") else None
            elif name and not SHARED.search(name) and (m := re.match(r"@@ -(\d+)(?:,(\d+))? ", line)) and m[2] != "0":
                lines[name].append(f"-L{m[1]},+{m[2] or 1}")
        found = Counter()
        for name, ranges in list(lines.items())[:40]:
            out = self.run(["git", "-C", path, "blame", "-s", "-l", "-w", *ranges[:200], f"{sha}^", "--", name])
            for line in out.splitlines():
                writer, _, text = line.partition(")")
                if not TRIVIAL.search(text) and (name.endswith((".md", ".mdx")) or not COMMENT.match(text)):
                    found[writer.lstrip("^")[:7]] += 1
        return dict(found)

    def save(self) -> None:
        if self.new and self.place:
            tmp = self.place.with_name(f"{self.place.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(self.held))
            os.replace(tmp, self.place)
