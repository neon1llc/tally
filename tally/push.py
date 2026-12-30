# tally/push.py - Copy new record lines to a DynamoDB table, so a web page can show them.
"""Optional. With `"push": {"table": "...", "profile": "...", "region": "..."}` in settings, each refresh sends
the lines added since the last one, through the AWS CLI. The record is append-only, so a byte offset marks the place."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
import subprocess
import time
from typing import Optional

from .store import CONFIG, OUT, RECORDS, sh

# Only what the page shows leaves this machine: no file lists, session ids, or command output.
FIELDS = ("id", "kind", "by", "thread", "what", "result", "start", "end", "repo", "env", "model",
          "component", "where", "reason", "action", "checked", "link", "location", "resources")
BACKFILL_DAYS = 30
BATCH = 25  # the most batch-write-item takes
CHUNK = 2_000_000  # bytes of the record sent before the place is saved, so a copy that is cut off goes on from there
LONGEST = 600  # seconds one call may take; the rest goes next time


def attribute(value) -> dict:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {"N": str(value)}
    if isinstance(value, list):
        return {"L": [{"S": str(v)[:300]} for v in value[:10]]}
    return {"S": str(value)[:600]}


def key(record, start) -> dict:
    """Rows sort by start time under one partition."""
    return {"pk": {"S": "TALLY"}, "sk": {"S": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start)) + f"#{record['id']}"}}


def requests(record) -> list:
    """The writes one record needs: its row, and the removal of a copy that is void or sits under an older start."""
    out = []
    if isinstance(record.get("was"), (int, float)) and key(record, record["was"]) != key(record, record["start"]):
        out.append({"DeleteRequest": {"Key": key(record, record["was"])}})
    if record.get("void"):
        return out + [{"DeleteRequest": {"Key": key(record, record["start"])}}]
    row = {k: attribute(record[k]) for k in FIELDS if record.get(k) not in (None, "", [])}
    return out + [{"PutRequest": {"Item": dict(row, **key(record, record["start"]))}}]


def place(request) -> str:
    """The key a write touches."""
    item = request["DeleteRequest"]["Key"] if "DeleteRequest" in request else request["PutRequest"]["Item"]
    return item["sk"]["S"]


def new_lines(path, offset) -> tuple:
    """Newest record per id among the next `CHUNK` bytes of whole lines after `offset`, and the offset they end at."""
    records, stop = {}, offset + CHUNK
    with path.open("rb") as f:
        f.seek(offset)
        for line in f:
            if not line.endswith(b"\n") or offset >= stop:
                break
            offset += len(line)
            try:
                record = json.loads(line)
                records[record["id"]] = record
            except (ValueError, KeyError, TypeError):
                continue
    return list(records.values()), offset


def write(items, target, run=sh, sleep=time.sleep) -> None:
    command = ["aws", "dynamodb", "batch-write-item", "--output", "json"]
    for option in ("profile", "region"):
        if target.get(option):
            command += [f"--{option}", target[option]]

    def send(at):
        pending = {target["table"]: items[at:at + BATCH]}
        for attempt in range(5):
            answer = run([*command, "--request-items", json.dumps(pending)])
            pending = json.loads(answer or "{}").get("UnprocessedItems") or {}
            if not pending:
                break
            sleep(2 ** attempt)
        if pending:
            raise OSError("the table did not take every row; they go again next time")

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(send, range(0, len(items), BATCH)))


def push(target=None, folder=OUT, run=sh, now=time.time, most=None) -> Optional[str]:
    """Send what is new. Returns a problem to report, or None. The place moves only after the rows before it are in.
    More than `most` rows are left for a call without that limit."""
    target = CONFIG.get("push") if target is None else target
    record, mark = folder / RECORDS, folder / "push.json"
    if not target or not record.exists():
        return None
    lock = open(folder / "push.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:  # the other loop is sending; what it does not reach goes next time
        lock.close()
        return None
    try:
        state = json.loads(mark.read_text()) if mark.exists() else {"offset": 0, "floor": now() - BACKFILL_DAYS * 86400}
        began, floor = now(), state.get("floor", 0)
        while now() - began < LONGEST:
            records, end = new_lines(record, state["offset"])
            if end == state["offset"]:
                return None
            # One write per key, the last one: the table refuses a batch that names a key twice.
            items = {place(q): q for r in records if isinstance(r.get("start"), (int, float)) and r["start"] >= floor for q in requests(r)}
            if most and len(items) > most:
                return None
            write(list(items.values()), target, run)
            state["offset"] = end
            tmp = mark.with_name(f"push.json.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(state))
            os.replace(tmp, mark)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
        # An AWS error's command line holds the rows themselves; report its message, not the command.
        detail = getattr(e, "stderr", None) or ("timed out" if isinstance(e, subprocess.TimeoutExpired) else e)
        return f"push: {str(detail).strip()[-200:]}"
    finally:
        lock.close()
    return None
