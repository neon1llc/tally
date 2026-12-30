"""tally/arguments.py - The command line's help and options."""
import argparse

from . import __version__
from .store import OUT

ABOUT = """Records how long coding sessions, commands, and deploys took, and what each one did.

With no command, it reads what is new in the logs, then writes the record and the spreadsheet."""

COMMANDS = {
    "run": "time a command and record it: tally run -- make test",
    "list": "the newest rows",
    "report": "totals by kind of work, repository, deploy, and model",
    "credits": "Claude API cost, and what is left of each credit grant",
    "losses": "time that went to failed and redone work",
    "usage": "tokens by thread and model since a moment",
    "add": "add rows of your own: one JSON object per line on standard input",
    "service": "keep the record current in the background: install, uninstall, or status",
    "watch": "the same in this terminal, until you stop it",
    "health": "whether the last refresh worked; exit 1 if not",
    "doctor": "what Tally found on this machine, and what is missing",
}


def parser() -> argparse.ArgumentParser:
    listed = "\n".join(f"  {name:<9} {text}" for name, text in COMMANDS.items())
    p = argparse.ArgumentParser(prog="tally", description=ABOUT, formatter_class=argparse.RawDescriptionHelpFormatter,
                                usage="tally [--since YYYY-MM-DD] [--no-github]\n       tally COMMAND [options]",
                                epilog=f"commands:\n{listed}\n\n`tally COMMAND --help` tells more. Records are in {OUT}")
    p.add_argument("--since", metavar="YYYY-MM-DD", help="read logs from this day on (the first run reads three days)")
    p.add_argument("--no-github", action="store_true", help="skip GitHub")
    p.add_argument("--version", action="version", version=f"tally {__version__}")
    return p


def options(name, *flags) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=f"tally {name}", description=COMMANDS.get(name, "").capitalize())
    for flag, text in flags:
        p.add_argument(flag, action="store_true", help=text)
    return p
