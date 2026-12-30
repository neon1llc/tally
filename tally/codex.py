"""tally/codex.py - Adapter: Codex session logs."""
from collections.abc import Iterator
import json
from pathlib import Path
import re

from .store import HOME, LOCATION, UNKNOWN, lines_of, repo_of, ts
from .turns import Turn, emit_turns


def codex_file(path) -> Iterator:
    turns, turn, meta, model, effort, cwd, counted = [], None, {}, "", "", "", None
    for line in lines_of(path):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        p, kind = d.get("payload") or {}, d.get("type")
        sub = p.get("type")
        if kind == "session_meta":
            meta, cwd = p, p.get("cwd") or cwd
        elif kind == "turn_context":
            model, effort, cwd = p.get("model") or model, p.get("effort") or effort, p.get("cwd") or cwd
        if not d.get("timestamp"):
            continue
        at = ts(d["timestamp"])
        if sub == "task_started":
            turn = Turn(at)
            turn.idle = at - turns[-1].end if turns else None
            turns.append(turn)
        if not turn:
            continue
        turn.end, turn.model, turn.effort = at, model, effort
        turn.compactions += kind == "compacted"
        turn.interrupted += sub == "turn_aborted"
        if sub == "token_count":
            primary = (p.get("rate_limits") or {}).get("primary") or {}
            turn.limit_used = primary.get("used_percent", turn.limit_used)
        if sub == "token_count" and p.get("info") and p["info"].get("total_token_usage", at) != counted:
            counted = p["info"].get("total_token_usage", at)  # the same totals are often written again
            u = p["info"].get("last_token_usage") or {}
            turn.calls[len(turn.calls)] = (u.get("input_tokens", 0), u.get("cached_input_tokens", 0), u.get("output_tokens", 0))
        elif sub in ("function_call", "custom_tool_call"):
            raw = p.get("arguments") or p.get("input") or ""
            try:
                args = json.loads(raw)
            except ValueError:
                m = re.search(r'cmd:\s*("(?:[^"\\]|\\.)*")', raw)
                try:
                    args = {"cmd": json.loads(m[1])} if m else {}
                except ValueError:
                    args = {}
            turn.tool_start(p.get("call_id"), p.get("name", "tool"), at, args if isinstance(args, dict) else {}, cwd)
        elif sub in ("function_call_output", "custom_tool_call_output"):
            out = json.dumps(p.get("output"))
            turn.tool_end(p.get("call_id"), at, "Script failed" in out, out.replace("\\n", "\n"))
    sid = meta.get("id") or Path(path).stem
    base = dict(kind="Codex turn", by="Codex", thread=f"Codex in {Path(cwd).name or UNKNOWN}", session=sid,
                repo=repo_of("", cwd), env="", location=LOCATION, folder=cwd.replace(str(HOME), "~"))
    yield from emit_turns(turns, base, sid)
