# Changelog

## Unreleased

- `tally usage --since` gives tokens by thread, model and effort since a moment, with a thread that changed model, and its helpers, each on their own line.
- Claude API calls from a cost log (`api_log`) show on an API sheet, and `tally credits` shows what is left of each credit grant and when it expires.
- A record of timed work: Claude Code and Codex jobs, commands run under `tally run`, GitHub Actions runs, and deploys, kept in one append-only file with a backup.
- `tally run` keeps a command's exit code, signals, input, and output unchanged, and removes secrets from what it saves.
- `tally watch` shows new rows within seconds. `tally health` restarts a stopped or stuck refresh, then reports it.
- Each job has a kind, an outcome, and whether a fix followed, worked out from git with no model calls. `tally report` compares them by model and effort, with the full cost of a finished job.
- `tally losses` totals the time of failed and redone work.
- `tally list` shows the newest rows, and `tally doctor` says what Tally found and what is missing.
- `tally service install` keeps the record current in the background, on macOS and Linux.
- GitHub runs of an organization or a personal account, set with `github_owner`.
- `tally add` and a queue branch take rows from other machines.
- The record is also written as a spreadsheet, and can be copied to a DynamoDB table.
- No settings are needed. Times are in the machine's own time zone unless `timezone` names another.
