# tally/run.py - `tally run`: time a command and record it, without changing what the command does.
"""`tally run`: time a command as `time` does, and record it. Recording never changes the command's result."""
from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

from .resources import summed, touched
from .store import CONFIG, CONFIG_ERROR, HOME, LOCATION, OUT, SCHEMA, SECRET, clean, repo_of, store_records

USAGE = """usage: tally run [options] [--] command [args]

Records start, end, total, the command, its exit code, and the repository.

  --env           also record selected environment variables, redacted
  --env=A,B       the same, plus the variables named
  --capture       also save input and output to a private file, redacted
  --full          --env and --capture
  --note TEXT     add a description"""

SECRET_NAME = re.compile(r"token|secret|password|passwd|key|credential|auth|cookie", re.I)
FLAG_SECRET = re.compile(r"^(--?[\w-]*(?:token|secret|password|passwd|key)[\w-]*|-p)$", re.I)
ASSIGNED = re.compile(r"""((?:password|passwd|secret|token|api[_-]?key|authorization|cookie)[\w-]*["']?[ \t]*[:=][ \t]*["']?(?:(?:bearer|basic)[ \t]+)?)[^\s"',;]+""", re.I)
FLAG_VALUE = re.compile(r"(--?(?:password|passwd|secret|token|api[_-]?key|auth)(?:=|\s+))(?!\[)[^\s\"']+", re.I)
URL_PASSWORD = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s/:@]*:)[^\s/@]+(?=@)", re.I)
BEARER = re.compile(r"\b((?:bearer|basic)[ \t]+)(?!\[)[A-Za-z0-9._~+/=-]{6,}", re.I)
JWT = re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{4,}")
VENDOR = re.compile(r"\bAIza[\w-]{30,}|\bxox[abprs]-[\w-]{10,}")
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
# 40 base64 characters standing alone: the shape of an AWS secret access key
BARE_40 = re.compile(r"(?<![A-Za-z0-9/+])(?=[A-Za-z0-9/+]*[/+])[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])")
CLASS_CHANGE = re.compile(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[A-Z])(?=[a-z0-9])|(?<=[0-9])(?=[A-Za-z])")
ENV_DEFAULT = ["CI", "SHELL", "LANG", "TERM", "VIRTUAL_ENV", "NODE_ENV", "AWS_PROFILE", "AWS_REGION"]
KEEP = 200_000  # characters kept from each stream
FORWARDED = (signal.SIGTERM, signal.SIGHUP)  # sent to the wrapper: passed on to the command


def shown(argv) -> str:
    """The command as recorded: values of secret-looking flags and variables removed."""
    out, hide = [], False
    for a in argv:
        name, eq, _ = a.partition("=")
        out.append("[removed]" if hide else f"{name}=[removed]" if eq and SECRET_NAME.search(name) else a)
        hide = bool(FLAG_SECRET.match(a))
    return redact(clean(" ".join(out)))


def bare_key(match) -> str:
    """Random keys change between upper case, lower case and digits far more often than paths and names do."""
    s = match[0]
    random = re.search("[a-z]", s) and re.search("[A-Z]", s) and len(CLASS_CHANGE.findall(s)) >= 11
    return "[removed]" if random else s


def redact(text) -> str:
    """Remove keys, tokens, passwords, and email addresses. A pattern match, not a guarantee."""
    text = PRIVATE_KEY.sub("[removed]", text)
    text = ASSIGNED.sub(r"\1[removed]", text)
    text = FLAG_VALUE.sub(r"\1[removed]", text)
    text = URL_PASSWORD.sub(r"\1[removed]", text)
    text = BEARER.sub(r"\1[removed]", text)
    text = JWT.sub("[removed]", text)
    text = VENDOR.sub("[removed]", text)
    text = BARE_40.sub(bare_key, text)
    return SECRET.sub("[removed]", text)


def parse(argv) -> tuple | None:
    env, capture, note = None, False, ""
    while argv and argv[0].startswith("-"):
        flag, *argv = argv
        if flag == "--":
            break
        name, eq, value = flag.partition("=")
        if name in ("--env", "--full", "--totally"):
            env = (env or []) + [v for v in value.split(",") if v]
        if name in ("--capture", "--full", "--totally"):
            capture = True
        elif name == "--note":
            if not eq:
                if not argv:
                    return None
                value, *argv = argv
            note = value
        elif name != "--env":
            return None
    return (argv, env, capture, note) if argv else None


def environment(extra) -> dict:
    names = dict.fromkeys(CONFIG.get("env_vars", ENV_DEFAULT) + extra)
    return {n: "[removed]" if SECRET_NAME.search(n) else redact(os.environ[n]) for n in names if n in os.environ}


def pump(source, sink, kept, on_broken=None) -> None:
    """Pass a stream through as it arrives and keep its tail. The copy stops when the reader on the far side has
    gone, and `on_broken` tells the command."""
    size = 0
    while chunk := os.read(source.fileno(), 65536):
        try:
            sink.write(chunk)
            sink.flush()
        except (OSError, ValueError):
            if on_broken:
                on_broken()
                source.close()  # programs the command started get SIGPIPE on their next write, as in a shell pipeline
            return
        kept.append(chunk)
        size += len(chunk)
        while size > KEEP and len(kept) > 1:
            size -= len(kept.pop(0))


def execute(argv, capture) -> tuple:
    """Run the command. Returns its exit code (minus the signal number if a signal ended it) and the captured streams."""
    streams = {"input": [], "output": [], "errors": []}
    feed = capture and sys.stdin is not None and not sys.stdin.isatty()  # typed input stays with the terminal
    child = None

    def forward(signum, _frame):  # the command gets the signal; we keep waiting so the run is still recorded
        if child is not None and child.poll() is None:
            child.send_signal(signum)

    def ignore(_signum, _frame):  # Ctrl-C reaches the command from the terminal; the wrapper must not die first
        pass

    def closed_reader():  # our output reader has gone: the command gets SIGPIPE, as it would in a shell pipeline
        if child is not None and child.poll() is None:
            child.send_signal(signal.SIGPIPE)

    handled = (signal.SIGINT, *FORWARDED)
    previous = {s: signal.getsignal(s) for s in handled}
    signal.signal(signal.SIGINT, ignore)
    for s in FORWARDED:
        signal.signal(s, forward)
    try:
        child = subprocess.Popen(argv, stdin=subprocess.PIPE if feed else None,
                                 stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE if capture else None)
        threads = []
        if capture:
            threads = [threading.Thread(target=pump, args=(child.stdout, sys.stdout.buffer, streams["output"], closed_reader)),
                       threading.Thread(target=pump, args=(child.stderr, sys.stderr.buffer, streams["errors"], closed_reader))]
        if feed:
            def forward_input():
                pump(sys.stdin, child.stdin, streams["input"])
                try:
                    child.stdin.close()
                except OSError:
                    pass
            threading.Thread(target=forward_input, daemon=True).start()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for pipe in (child.stdout, child.stderr):  # close our ends now; a file left to garbage collection can close a reused descriptor
            if pipe is not None:
                pipe.close()
        code = child.wait()
    except OSError as e:  # the command could not start
        print(f"tally: {e}", file=sys.stderr)
        code = 127
    finally:
        for s, handler in previous.items():
            if handler is not None:
                signal.signal(s, handler)
    return code, {k: b"".join(v).decode(errors="replace")[-KEEP:] for k, v in streams.items()}


def save_capture(name, streams) -> str:
    folder = OUT / "captures"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{name}.log"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        for title, text in streams.items():
            if text:
                f.write(f"== {title} ==\n{redact(text)}\n")
    return str(path).replace(str(HOME), "~")


def brief(argv) -> str:
    """A short name for a command nobody described: the program and its first word, such as "docker run"."""
    words = [w for w in argv if not re.match(r"\w+=", w)] or argv
    name = os.path.basename(words[0])
    first = next((w for w in words[1:2] if re.fullmatch(r"[a-z][\w:-]*", w)), "")
    return redact(clean(f"Ran {name} {first}".strip(), 80))


def record_run(argv, code, start, end, note, env, capture, streams) -> list:
    """Store the record. Returns problems instead of raising, so recording cannot change the command's result."""
    problems = []
    try:
        cwd = os.getcwd()
        record = dict(v=SCHEMA, id=f"cmd:{os.getpid()}:{start:.3f}", kind="command", by="Command", start=start, end=end,
                      what=[redact(clean(note)) if note else brief(argv)], component=shown(argv), breakdown=[], repo=repo_of("", cwd), env="",
                      folder=cwd.replace(str(HOME), "~"), thread="tally run", session=os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID", ""), exit_code=code, location=LOCATION,
                      result="succeeded" if code == 0 else f"failed (exit {code})")
        said = "\n".join(str((streams or {}).get(k) or "") for k in ("output", "errors"))
        if changed := summed(touched(shlex.join(argv), said, code != 0)):
            record["resources"] = [clean(c) for c in changed]
        if env is not None:
            record["variables"] = environment(env)
        if capture:
            try:
                record["capture"] = save_capture(f"{int(start)}-{os.getpid()}", streams)
            except OSError as e:
                problems.append(f"capture not saved: {e}")
        problems += store_records([record])
    except Exception as e:  # recording must never change the command's result
        problems.append(f"{type(e).__name__}: {e}")
    return problems


def note(line) -> None:
    try:
        print(line, file=sys.stderr)
    except (OSError, ValueError):
        pass


def wrap(argv) -> int:
    if argv[:1] in (["-h"], ["--help"]):
        print(USAGE)
        return 0
    parsed = parse(argv)
    if not parsed:
        print(USAGE, file=sys.stderr)
        return 2
    argv, env, capture, text = parsed
    if CONFIG_ERROR:
        note(f"tally: {clean(CONFIG_ERROR, 300)}; defaults used, the command ran as usual")
    start = time.time()
    code, streams = execute(argv, capture)
    for problem in record_run(argv, code, start, time.time(), text, env, capture, streams):
        note(f"tally: NOT RECORDED: {clean(problem, 300)}. The command's own result is unchanged.")
    if code < 0:  # ended by a signal: end this process the same way, so the caller sees the same thing
        signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return code if code >= 0 else 128 - code
