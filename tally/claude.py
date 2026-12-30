"""tally/claude.py - Adapter: Claude Code session logs."""
from collections.abc import Iterator
import json
from pathlib import Path
import re

from .checklist import Checklist, name_of
from .names import real
from .store import HOME, LOCATION, UNKNOWN, clean, lines_of, repo_of, ts
from .turns import Turn, emit_turns

# A project thread that starts a session on this machine writes its own session id into the first message.
PARENT = re.compile(r'<relay from="coordinator" session="\w+_(\w+)"')


MARKS = {"completed": "✓", "in_progress": "✱"}


def todo_lines(todos) -> str:
    """Claude Code's own to-do list, written the way `Checklist` reads one."""
    items = [t for t in todos or [] if isinstance(t, dict) and t.get("content")] if isinstance(todos, list) else []
    return "\n".join(f"{MARKS.get(t.get('status'), '○')} {' '.join(str(t['content']).split())}" for t in items)


def claude_file(path) -> Iterator:
    turns, turn, title, effort, cwd, side = [], None, "", "", "", "/subagents/" in path
    checklist, steps, cloud = Checklist(), [], ""
    for line in lines_of(path):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        kind = d.get("type")
        if kind in ("ai-title", "custom-title"):
            title = real(d.get("customTitle") or d.get("aiTitle")) or title
        elif kind == "api-request":
            p = d.get("params") or {}
            effort = (p.get("output_config") or {}).get("effort") or p.get("effort") or effort
        if turn and d.get("subtype") == "compact_boundary":
            turn.compactions += 1
        if kind not in ("user", "assistant") or not d.get("timestamp"):
            continue
        at, msg, cwd = ts(d["timestamp"]), d.get("message") or {}, d.get("cwd") or cwd
        content = msg.get("content")
        blocks = [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []
        results = [c for c in blocks if c.get("type") == "tool_result"]
        if kind == "user" and not results:
            if d.get("isMeta") or d.get("isCompactSummary"):
                continue
            text = content if isinstance(content, str) else " ".join(c.get("text", "") for c in blocks)
            if not cloud and (m := PARENT.search(text)):
                cloud = m[1]
            if text.startswith("[Request interrupted by user"):
                if turn:
                    turn.interrupted += 1
                continue
            turn = Turn(at)
            turn.idle = at - turns[-1].end if turns else None
            turn.branch = d.get("gitBranch") or ""
            turns.append(turn)
            continue
        if not turn:
            continue
        turn.end = max(turn.end, at)
        turn.effort = effort or str(d.get("effort") or "")
        if d.get("isApiErrorMessage"):
            turn.failures.append("API: " + clean(" ".join(c.get("text", "") for c in blocks), 160))
        for c in results:
            out = c.get("content")
            out = out if isinstance(out, str) else "\n".join(x.get("text", "") for x in out or [] if isinstance(x, dict))
            turn.tool_end(c.get("tool_use_id"), at, c.get("is_error"), out)
        if kind == "assistant":
            u = msg.get("usage") or {}
            if msg.get("model", "").startswith("claude"):
                turn.model = msg["model"]
                cached = u.get("cache_read_input_tokens", 0)
                total = u.get("input_tokens", 0) + cached + u.get("cache_creation_input_tokens", 0)
                turn.calls[msg.get("id")] = (total, cached, u.get("output_tokens", 0), u.get("cache_creation_input_tokens", 0),
                                              (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens"))
            for c in blocks:
                if c.get("type") == "tool_use":
                    turn.tool_start(c["id"], c.get("name", "tool"), at, c.get("input") or {}, cwd)
                    # Local threads have a checklist tool; Remote Control threads send it as a message.
                    name, args = c.get("name", ""), c.get("input") or {}
                    text = args.get("text") if name.endswith("update_progress_checklist") else None
                    if name.endswith("send_message") and args.get("live_status") == "update":
                        text = args.get("message")
                    if name == "TodoWrite":
                        text = todo_lines(args.get("todos"))
                    if text:
                        size = turn.calls.get(msg.get("id"), (None,))[0]
                        for row in checklist.update(text, at, turn.start):
                            steps.append(dict(row, model=turn.model, context=size, thread=checklist.title))
    sid = Path(path).stem
    parent = path.split("/subagents/")[0].rsplit("/", 1)[-1] if side else sid
    base = dict(kind="subagent" if side else "session turn", by="Claude", thread=clean(title or name_of(checklist.title) or ("subagent of " + parent[:8] if side else UNKNOWN), 100),
                session=parent, repo=repo_of("", cwd), env="", location=LOCATION, folder=cwd.replace(str(HOME), "~"), **({"cloud": cloud} if cloud else {}))
    yield from emit_turns(turns, base, sid)
    for row in steps:
        yield dict(row, by="Claude", thread=row["thread"] or base["thread"], session=parent, repo=base["repo"], env="", location=LOCATION)
