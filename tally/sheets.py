"""tally/sheets.py - Writes Timing.xlsx from the records."""
from collections import defaultdict
from datetime import datetime
import json
import os
import re
import subprocess
from xml.sax.saxutils import escape
import zipfile

from .store import OUT, UNKNOWN, ZONE, ZONE_NAME, count_once, dur, sh, ts

COMMON = [("Date", 11), ("Start", 11), ("End", 11), ("Total", 9), ("Breakdown", 38)]
DETAIL = [("Result", 12), ("Commits", 34), ("Ran by", 10), ("Location", 13), ("Resources touched", 45), ("Thread or run", 30), ("Session or run id", 14), ("Model", 18), ("Effort", 8),
          ("Context at start", 10), ("Context peak", 10), ("New input tokens", 10), ("Cached tokens", 11), ("Output tokens", 10),
          ("Model calls", 7), ("Tool errors", 7), ("Subagents", 9),
          ("Files read", 7), ("Files edited", 7), ("Test and build runs", 9), ("Blocked commands", 9), ("Interrupted", 9),
          ("Compactions", 9), ("Codex limit used %", 9),
          ("What failed", 45), ("Idle before", 9), ("Cache writes", 10), ("Branch", 16), ("Actions minutes", 8), ("Link", 30)]
STEPS = COMMON[:4] + [("Job", 32), ("Step", 34), ("Outcome", 18), ("Component", 24), ("Reason", 55), ("What was done", 45),
                      ("Checked on", 12), ("Where", 34), ("Repo", 16), ("Commit", 10), ("Attempt", 7), ("Ran by", 14), ("Location", 13), ("Resources touched", 45), ("Model", 18),
                      ("Context", 10), ("Thread", 34)]


def bullets(items) -> str:
    return "\n".join(i if i.startswith("  ") else f"• {i}" for i in items)


def cells(r, lead) -> list:
    a, b = (datetime.fromtimestamp(r[k], ZONE) for k in ("start", "end"))
    end = f"{b:%I:%M:%S %p}" + (f" (+{(b.date() - a.date()).days}d)" if b.date() != a.date() else "")
    total = dur(r["end"] - r["start"])
    if r.get("end_note"):
        end, total = UNKNOWN, UNKNOWN
    ai = r["by"] in ("Claude", "Codex")
    tail = [r.get("result") or UNKNOWN, bullets(r.get("commits") or []), r["by"], r.get("location", ""), bullets(r.get("resources") or []), r.get("thread"), r.get("session")]
    tail += [r.get(k, UNKNOWN if ai else "n/a") for k in ("model", "effort", "ctx_start", "ctx_peak", "input", "cached", "output", "calls", "errors", "subagents")]
    counted = [len(r[k]) if isinstance(r.get(k), list) else r.get(k) for k in ("files_read", "files_edited", "tests", "blocked", "interrupted", "compactions", "limit_used")]
    tail += [(UNKNOWN if ai else "n/a") if v is None else v for v in counted]
    tail += [bullets(r.get("failures") or []), r.get("idle_before", ""), r.get("cache_write", ""), r.get("branch", ""), r.get("minutes", ""), r.get("url", "")]
    return [f"{a:%m/%d/%Y}", f"{a:%I:%M:%S %p}", end, total, bullets(r.get("breakdown") or []), *lead, *tail]


def line_of(r) -> tuple:
    return r["repo"], r.get("workflow"), r.get("branch")


def green(rows) -> dict:
    """The runs that passed, by repository, workflow and branch."""
    out = defaultdict(list)
    for r in rows:
        if r["kind"] == "CI run" and r["result"] == "success":
            out[line_of(r)].append(r)
    return out


def followed(row, passed) -> str:
    """For a failed CI job with no stated fix: the next green run of the same workflow and branch."""
    later = [r for r in passed.get(line_of(row), ()) if r["start"] > row["start"]]
    if not later:
        return "no green run yet"
    best = min(later, key=lambda r: r["start"])
    if best.get("sha", "")[:8] == row.get("sha"):
        return "flaky: the same commit passed later"
    return f"next green run {best.get('sha', '')[:8]}: {'; '.join(best.get('what') or [])}"


def step_cells(r, passed) -> list:
    a, b = (datetime.fromtimestamp(r[k], ZONE) for k in ("start", "end"))
    action = r.get("action") or (followed(r, passed) if r.get("workflow") else "")
    return [f"{a:%m/%d/%Y}", f"{a:%I:%M:%S %p}", f"{b:%I:%M:%S %p}", dur(r["end"] - r["start"]) + (f" (with {r['together'] - 1} more)" if r.get("together") else ""), r.get("thread", ""),
            bullets(r.get("what") or []), r.get("result", ""), r.get("component", ""), r.get("reason", ""), action,
            r.get("checked", ""), r.get("where", ""), r.get("repo", ""), r.get("sha", ""), r.get("attempt", ""), r.get("by", ""), r.get("location", ""), bullets(r.get("resources") or []),
            r.get("model", ""), r.get("context", ""), r.get("link", "")]


def sheet_xml(header, rows) -> str:
    def col(i):
        return (chr(64 + i // 26) if i >= 26 else "") + chr(65 + i % 26)
    out = []
    for n, row in enumerate([[h for h, _ in header], *rows], 1):
        lines = max((sum(1 + len(l) // max(1, int(w)) for l in str(v).split("\n")) for v, (_, w) in zip(row, header)), default=1)
        cs = []
        for i, v in enumerate(row):
            ref, style = f"{col(i)}{n}", 1 if n == 1 else 2 if isinstance(v, int) else 0
            if isinstance(v, int):
                cs.append(f'<c r="{ref}" s="{style}"><v>{v}</v></c>')
            else:
                v = re.sub(r"[\x00-\x08\x0b-\x1f]", "", str(v or ""))[:32000]
                cs.append(f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{escape(v)}</t></is></c>')
        out.append(f'<row r="{n}" ht="{min(409, 15 * lines)}" customHeight="1">{"".join(cs)}</row>')
    cols = "".join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i, (_, w) in enumerate(header, 1))
    return ('<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
            f'<cols>{cols}</cols><sheetData>{"".join(out)}</sheetData><autoFilter ref="A1:{col(len(header) - 1)}{len(rows) + 1}"/></worksheet>')


def xlsx(path, sheets) -> None:
    ns = "http://schemas.openxmlformats.org"
    ct = "application/vnd.openxmlformats-officedocument.spreadsheetml"
    rel = f"{ns}/officeDocument/2006/relationships"
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.tmp")  # `tally add` may write at the same time
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        ids = range(1, len(sheets) + 1)
        z.writestr("[Content_Types].xml", f'<Types xmlns="{ns}/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="{ct}.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="{ct}.styles+xml"/>' + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="{ct}.worksheet+xml"/>' for i in ids) + "</Types>")
        z.writestr("_rels/.rels", f'<Relationships xmlns="{ns}/package/2006/relationships"><Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{ns}/package/2006/relationships">' + "".join(f'<Relationship Id="rId{i}" Type="{rel}/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in ids) + f'<Relationship Id="rIdS" Type="{rel}/styles" Target="styles.xml"/></Relationships>')
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{ns}/spreadsheetml/2006/main" xmlns:r="{rel}"><sheets>' + "".join(f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"/>' for i, (n, _, _) in enumerate(sheets, 1)) + "</sheets></workbook>")
        z.writestr("xl/styles.xml", f'<styleSheet xmlns="{ns}/spreadsheetml/2006/main"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="3"><xf xfId="0" applyAlignment="1"><alignment wrapText="1" vertical="top"/></xf><xf xfId="0" fontId="1" applyFont="1" applyAlignment="1"><alignment wrapText="1" vertical="top"/></xf><xf xfId="0" numFmtId="3" applyNumberFormat="1" applyAlignment="1"><alignment vertical="top"/></xf></cellXfs></styleSheet>')
        for i, (_, header, rows) in enumerate(sheets, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", sheet_xml(header, rows))
    tmp.replace(path)


NOTES = [
    f"Times are {ZONE_NAME}. Rebuilt from records.jsonl on each run.",
    "Covered: Claude Code and Codex sessions on this machine, and every finished GitHub Actions run of the account in the settings.",
    "Cloud threads come from the queue branch: one row per thread and model, open from Start to End, most of it waiting. Other machines are not covered.",
    "Deploys: GitHub deploy jobs, plus deploy, upload and Terraform apply commands run from this machine (success means the command returned no error).",
    "A deploy's Start is when its run or command began. A turn is one request until the last reply to it, so waiting for a reply is not counted.",
    "Unknown means the logs do not say. Nothing is estimated. Commands run in the background have an unknown end.",
    "Sessions sheet: tokens and cost come from ccusage, for the whole session. Cost is the public list price, not what a subscription charges.",
    "Corrections of an answer are not counted: the logs cannot tell a correction from a new request.",
    "Token counts and context sizes are the providers' own numbers. New input excludes cached tokens.",
]


def session_costs(since, records) -> list:
    """Per-session tokens and list-price cost, as ccusage reports them."""
    try:
        got = json.loads(sh(["ccusage", "session", "--json", "--since", since.replace("-", "")]))["session"]
    except (subprocess.SubprocessError, OSError, ValueError, KeyError):
        return []
    names = {r.get("session"): r.get("thread") for r in records.values()}
    rows = []
    for r in got:
        sid = r["period"].rsplit("/", 1)[-1]
        sid = sid[-36:] if r["agent"] == "codex" else sid
        last = (r.get("metadata") or {}).get("lastActivity")
        when = f"{datetime.fromtimestamp(ts(last), ZONE):%m/%d/%Y %I:%M %p}" if last else UNKNOWN
        rows.append([when, r["agent"], names.get(sid, UNKNOWN), sid, ", ".join(r.get("modelsUsed") or []), r["inputTokens"],
                     r["cacheCreationTokens"], r["cacheReadTokens"], r["outputTokens"], f"${r['totalCost']:.2f}" if r["totalCost"] else UNKNOWN, last or ""])
    return [r[:-1] for r in sorted(rows, key=lambda r: r[-1], reverse=True)]


def cache_sessions(since, records) -> list:
    """Ask ccusage now and keep the answer, so a quick refresh need not."""
    rows = session_costs(since, records)
    if rows:
        tmp = OUT / f"sessions.json.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(rows))
        tmp.replace(OUT / "sessions.json")
    return rows


def sessions(since, records, cached) -> list:
    if cached:
        try:
            return json.loads((OUT / "sessions.json").read_text())
        except (OSError, ValueError):
            return []
    return cache_sessions(since, records)


def build(records, since, cached=False) -> tuple:
    rows = sorted(count_once(records.values()), key=lambda r: r["start"], reverse=True)
    deploys = [cells(r, [r["env"], r["repo"], r.get("version", UNKNOWN), bullets(r.get("what") or [])]) for r in rows if r["kind"] == "deploy"]
    work = [cells(r, [r["kind"], r.get("job", ""), r.get("outcome", ""), r["repo"], bullets(r.get("what") or [])]) for r in rows if r["kind"] not in ("deploy", "step", "API call")]
    api = [[f"{datetime.fromtimestamp(r['start'], ZONE):%m/%d/%Y}", r.get("job", ""), bullets(r.get("what") or []), r.get("model", ""), r.get("tier", ""), r.get("calls", ""),
            r.get("input", ""), r.get("cached", ""), r.get("cache_write", ""), r.get("output", ""), f"${r['price']:.4f}", r.get("grant", ""), r.get("result", "")]
           for r in rows if r["kind"] == "API call"]
    passed = green(rows)
    steps = [step_cells(r, passed) for r in rows if r["kind"] == "step"]
    xlsx(OUT / "Timing.xlsx", [
        ("Steps", STEPS, steps),
        ("Deploys", COMMON + [("Environment", 10), ("Repo", 16), ("Version", 10), ("What shipped", 55)] + DETAIL, deploys),
        ("Timed work", COMMON + [("Type", 14), ("Kind of job", 12), ("How it held up", 18), ("Repo", 16), ("What was done", 55)] + DETAIL, work),
        ("API", [("Date", 11), ("Kind of job", 16), ("Step", 44), ("Model", 20), ("Tier", 9), ("Calls", 7), ("New input tokens", 11), ("Cached tokens", 11),
                 ("Cache writes", 11), ("Output tokens", 11), ("Cost", 10), ("Paid by", 24), ("Result", 14)], api),
        ("Sessions", [("Last activity", 20), ("Tool", 8), ("Thread", 34), ("Session id", 38), ("Models", 24), ("Input tokens", 11),
                      ("Cache writes", 11), ("Cache reads", 13), ("Output tokens", 11), ("Cost at list price", 11)], sessions(since, records, cached)),
        ("Notes", [("Notes", 100)], [[n] for n in NOTES])])
    return len(deploys), len(work) + len(steps) + len(api)
