# tally/checklist.py - A Step row each time a line of a session's progress checklist is ticked.
"""Step rows from checklist updates in a session log: the log already holds them, so no one has to ask."""
from collections.abc import Iterator
import hashlib
import re

from .store import SCHEMA, clean

LINE = re.compile(r"^\s*(✓|✱|○)\s*(.+?)\s*$")
SMALL = {"a", "an", "and", "as", "at", "for", "from", "in", "is", "it", "its", "of", "on", "or", "the", "then", "to", "with"}
SAME = 0.6  # share of the shorter line's words that two wordings of one step have in common


def alike(a, b) -> float:
    a, b = ({w for w in re.findall(r"\w+", line.lower()) if w not in SMALL} for line in (a, b))
    return len(a & b) / min(len(a), len(b)) if a and b else 0


class Checklist:
    def __init__(self):
        self.title, self.open, self.done, self.last, self.lines = "", {}, set(), None, []

    def carry(self, lines) -> None:
        """A line that was reworded is the same step: move what is known about it to its new words. A line that says
        something else is a new step, also when it takes the place of one that went."""
        old, new = {k for _, k in self.lines}, {k for _, k in lines}
        gone = [k for _, k in self.lines if k not in new]
        for mark, key in lines:
            before = max(gone, key=lambda k: alike(k, key), default=None) if key not in old else None
            if before is None or alike(before, key) < SAME:
                continue
            gone.remove(before)
            if before in self.open:
                self.open.setdefault(key, self.open[before])
            if before in self.done and mark == "✓":
                self.done.add(key)

    def update(self, text, at, started) -> Iterator:
        """Rows for the lines newly ticked by this update. A step began when it was marked running, else when the
        update before it ticked something, else when the turn began. Lines ticked in one update that were never
        marked running share that whole time, and say so: the log does not hold how it was divided."""
        rows = [l.replace("**", "") for l in str(text).splitlines() if l.strip()]  # the newest tick is bold
        title = rows[0].strip() if rows and not LINE.match(rows[0]) else ""
        # A time added when ticked is the same step.
        lines = [(m[1], m[2], re.sub(r"\s*\([^)]*\)$", "", m[2])) for m in map(LINE.match, rows) if m]
        keyed = [(mark, key) for mark, _, key in lines]
        if title != self.title:
            if not {k for _, k in keyed} & {k for _, k in self.lines}:  # else the same list under a new title
                self.__init__()
            self.title = title
        self.carry(keyed)
        self.lines = keyed
        ticked = [(step, key) for mark, step, key in lines if mark == "✓" and key not in self.done]
        shared = [key for _, key in ticked if key not in self.open]
        since = self.last or started
        for mark, key in keyed:
            if mark == "✱":
                self.open.setdefault(key, at)
        for step, key in ticked:
            if key in self.done:
                continue
            self.done.add(key)
            row = dict(id="step:list:" + hashlib.sha1(f"{self.title}|{key}|{int(at)}".encode()).hexdigest()[:20], kind="step",
                       start=self.open.get(key) or since, end=at, what=[clean(step, 200)], result="done", breakdown=[], v=SCHEMA)
            if key in shared and len(shared) > 1:
                row.update(together=len(shared), breakdown=[f"Ticked with {len(shared) - 1} more; this time covers all of them"])
            yield row
        if ticked:
            self.last = at


def name_of(title) -> str:
    """The checklist's title without a generic lead-in, for the job column."""
    return re.sub(r"^status checklist\s*[.:,-]*\s*", "", title, flags=re.I) or title
