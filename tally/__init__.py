"""tally/__init__.py - A record of timed work and deploys.

Reads Claude Code and Codex session logs on this machine and an account's GitHub Actions runs,
appends to records.jsonl (the record of truth; newest line per id wins) and rebuilds Timing.xlsx.
"""
import sys

__version__ = "0.1.0"

if sys.platform == "win32":
    raise SystemExit("Tally runs on macOS and Linux. On Windows, use it inside WSL.")
