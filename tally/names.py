# tally/names.py - The thread or lane name of a session, from the places that hold it.
"""Session logs rarely hold a name. The Claude desktop app keeps one per session, Codex keeps an index, and a
queue branch can hold the project thread names, which this machine cannot ask for."""
from __future__ import annotations

import json

from .store import CODEX_HOME, HOME, OUT, clean

STORE = "Library/Application Support/Claude/claude-code-sessions"
GENERIC = ("local session (from a project)", "unknown")  # what the app writes when nobody named the session
KINDS = ("session turn", "subagent", "Codex turn", "deploy")
_read = {}  # path -> (change time, what it gave), so a refresh every few seconds opens only what changed


def real(title) -> str:
    title = clean(title or "", 100)
    return "" if title.lower() in GENERIC else title


def cached(path, parse) -> dict | tuple | None:
    try:
        changed = path.stat().st_mtime
        if _read.get(path, (None,))[0] != changed:
            _read[path] = changed, parse(path.read_text(errors="ignore"))
        return _read[path][1]
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def desktop(text) -> tuple | None:
    """One session of the app: its log's id, its title, and the ids a project knows it by."""
    d = json.loads(text)
    spawn = d.get("remoteControlSpawn") or {}
    ids = [*(d.get("bridgeSessionIds") or []), spawn.get("ccrSessionId")]
    return d.get("cliSessionId"), real(d.get("title")), [tail(i) for i in ids if i]


def tail(session) -> str:
    """The part of an id that stays the same between its "cse_" and "session_" forms."""
    return str(session).rsplit("_", 1)[-1]


def lanes(text) -> dict:
    rows = (json.loads(line) for line in text.splitlines() if line.strip())
    return {r["id"]: real(r.get("thread_name")) for r in rows if r.get("id")}


def session_names(home=HOME, out=OUT) -> dict:
    """Session id -> name, with the names of project threads under their own ids. A thread's name wins over what
    the app calls the session."""
    threads = {tail(k): real(v) for k, v in (cached(out / "names.json", json.loads) or {}).items()}
    names = dict(cached((CODEX_HOME if home == HOME else home / ".codex") / "session_index.jsonl", lanes) or {})
    for path in (home / STORE).glob("*/*/local_*.json"):
        sid, title, ids = cached(path, desktop) or (None, "", [])
        if sid:
            names[sid] = next((threads[i] for i in ids if threads.get(i)), "") or title
    return {sid: name for sid, name in {**names, **threads}.items() if name}


def name_of(r, names) -> str | None:
    """The name for a row's session: the thread that started it, else its own."""
    return names.get(r.get("cloud")) or names.get(r.get("session")) if r.get("kind") in KINDS else None


def short_repos(rows) -> list:
    """Rows that name a repository with its owner, under the plain name every other row uses, as new copies."""
    return [dict(r, repo=r["repo"].rsplit("/", 1)[-1]) for r in rows if "/" in (r.get("repo") or "")]


def named(rows, names) -> list:
    """The rows whose session has a name they do not carry yet, as new copies."""
    return [dict(r, thread=name) for r in rows if (name := name_of(r, names)) and name != r.get("thread")]
