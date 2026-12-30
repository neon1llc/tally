# tally/rows.py - Rows handed to tally: `tally add` on this machine, and a queue branch that other machines write to.
"""Rows written by scripts: add them at once, or pick them up from a queue branch on GitHub."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta
import json
import os
import re
import sys

from .sheets import build
from .store import (
    LOCATION,
    OUT,
    QUEUE,
    RECORDS,
    SCHEMA,
    SESSION_URL,
    ZONE,
    clean,
    read_records,
    sh,
    store_records,
    unchanged_or_new,
)

NUMBERS = ("start", "end", "attempt", "minutes", "calls", "input", "cached", "cache_write", "cache_write_1h", "output", "model_time", "price")


def tidy(row) -> dict | None:
    """A row with the fields the sheets rely on, long or secret-looking text cleaned. None if unusable."""
    if not isinstance(row, dict) or not all(row.get(k) for k in ("id", "start", "end")):
        return None
    out = {}
    for key, value in row.items():
        if key == "v":  # the schema is set below
            continue
        if key in NUMBERS:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            out[key] = value
        elif isinstance(value, list):
            out[key] = [clean(v, 300) for v in value]
        elif key in ("where", "link", "url"):  # links keep their long ids
            out[key] = str(value)[:300]
        elif key == "id":
            out[key] = str(value)[:120]
        else:
            out[key] = clean(value, 600)
    if out.get("repo"):
        out["repo"] = out["repo"].rsplit("/", 1)[-1]
    if SESSION_URL and out.get("cloud") and not out.get("link"):
        out["link"] = SESSION_URL + out["cloud"]
    return dict({"kind": "step", "by": "Command", "repo": "", "env": "", "result": "", "what": [], "breakdown": []}, **out, v=SCHEMA)


def add(stream=None) -> int:
    """`tally add`: one JSON row per line on stdin, stored and written to the spreadsheet now."""
    rows, bad = [], 0
    for line in stream or sys.stdin:
        if not line.strip():
            continue
        try:
            row = tidy(json.loads(line))
        except ValueError:
            row = None
        rows, bad = (rows + [row], bad) if row else (rows, bad + 1)
    problems = store_records(rows)
    if bad:
        problems.append(f"{bad} line(s) not added: each needs id, start and end")
    if rows and not problems:
        build(read_records(OUT / RECORDS)[0], (datetime.now(ZONE) - timedelta(days=30)).date().isoformat())
    for problem in problems:
        print(f"tally: {problem}", file=sys.stderr)
    print(f"{len(rows)} row(s) added")
    return 1 if problems else 0


LOCAL = ("session turn", "subagent", "Codex turn", "command")


def located(records) -> list:
    """Older rows that prove where they ran: a cloud thread's, and those read from this machine's own logs.
    The rest stay blank."""
    out = []
    for r in records:
        if r.get("location"):
            continue
        cloud = r.get("kind") == "cloud thread" or r.get("by") == "Cloud session"
        here = (r.get("kind") in LOCAL or r["id"].startswith("step:list:")
                or r.get("kind") == "deploy" and r.get("by") in ("Claude", "Codex"))
        if cloud or here:
            out.append(dict(r, location="Cloud" if cloud else LOCATION))
    return out


def file_name(row_id) -> str:
    return re.sub(r"[^\w.-]", "-", row_id) + ".json"


def pull(records, save) -> None:
    """Add queued rows that are new or were written again, such as a cloud thread's row as the thread goes on.
    The queue is one JSON file per row under rows/; nothing is deleted. queue.json holds the versions read."""
    if not QUEUE:
        return
    base = f"repos/{QUEUE['repo']}"
    place = OUT / "queue.json"
    try:
        seen = json.loads(place.read_text())
    except (OSError, ValueError):
        seen = {}
    tree = unchanged_or_new(f"{base}/git/trees/{QUEUE.get('branch', 'tally-queue')}?recursive=1")["tree"]
    new, again = [], False
    for item in tree:
        if item["path"] == "names.json" and seen.get("names.json") != item["sha"]:  # session id -> thread name
            blob = json.loads(sh(["gh", "api", f"{base}/git/blobs/{item['sha']}"]))
            tmp = OUT / f"names.json.{os.getpid()}.tmp"
            tmp.write_bytes(base64.b64decode(blob["content"]))
            os.replace(tmp, OUT / "names.json")
            seen["names.json"], again = item["sha"], True
        name = item["path"].rsplit("/", 1)[-1]
        if item["type"] != "blob" or not item["path"].startswith("rows/") or seen.get(name) == item["sha"]:
            continue
        blob = json.loads(sh(["gh", "api", f"{base}/git/blobs/{item['sha']}"]))
        row = tidy(json.loads(base64.b64decode(blob["content"])))
        if row:
            new.append(row)
        seen[name] = item["sha"]
    if not new and not again:
        return
    save(new)
    tmp = place.with_name(f"queue.json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(seen))
    os.replace(tmp, place)
