# Tally

Records how long coding sessions, commands, and deploys took, and what each one did.

For people who work with Claude Code or Codex and want to know where the hours went, and which model finishes a job without a redo. Tally reads the logs those tools already keep on your machine. It can also time any command and read your GitHub Actions runs.

```text
$ tally report
41 records since 12/23/2026

Work by repository                  items     clock    summed
web                                    18    6h 12m    7h 40m
api                                     9    2h 05m    2h 05m

Deploys                             items     clock    summed
prod web                                3    9m 30s    9m 30s
```

- **Nothing to log by hand.** Sessions, steps, and deploys come from logs.
- **It stays on your machine.** Nothing is sent anywhere unless you turn that on. Prompts and replies are never stored.
- **No other packages.** Only Python.

**Status:** pre-1.0 (`v0.x`). Commands and settings may still change, and the [changelog](CHANGELOG.md) says when they do.

## Install

macOS or Linux, with Python 3.9 or later. On Windows, use it inside WSL.

```sh
pipx install git+https://github.com/neon1llc/tally
```

`uv tool install git+https://github.com/neon1llc/tally` works too. So does a clone, with `bin/tally` and no install.

## Quick start

```sh
tally                     # read your session logs
tally list                # the newest rows
tally report              # totals for the last 7 days
tally run -- make test    # time any command, and record it
```

No settings are needed. `tally doctor` says what Tally found on your machine and what is missing.

To keep the record current without running `tally` yourself:

```sh
tally service install
```

## Commands

| Command | What it does |
|---|---|
| `tally` | Reads what is new in the logs. `--since YYYY-MM-DD` sets how far back, three days on the first run. `--no-github` skips GitHub. |
| `tally run -- COMMAND` | Times a command and records it. |
| `tally list` | Shows the newest rows. `-n ROWS` sets how many. |
| `tally report` | Totals by kind of work, repository, deploy, and model. `--since YYYY-MM-DD` sets the start. |
| `tally losses` | Time that went to failed and redone work, and the quiet gaps, for the last 24 hours. `--since` and `--until` set another stretch. |
| `tally add` | Adds rows of your own from standard input: one JSON object per line, with `id`, `start`, and `end`. |
| `tally credits` | Claude API cost from your cost log, and what is left of each credit grant. |
| `tally service` | Keeps the record current in the background: `install`, `uninstall`, or `status`. |
| `tally watch` | Does the same in this terminal, until you stop it. |
| `tally health` | Exits 1 if the last refresh failed or is old. |
| `tally doctor` | Shows what Tally found, and exits 1 if something set up does not work. |

Every command takes `--help`.

## Timing a command

`tally run` never changes what the command does. Its exit code, signals, input, and output pass through. If recording fails, the command still runs, and Tally prints `NOT RECORDED` and the reason.

It records the start, end, total, command, exit code, and repository. The rest is up to you:

| Option | Adds |
|---|---|
| `--note TEXT` | A description. |
| `--env`, `--env=A,B` | Selected environment variables, redacted. |
| `--capture` | Input and output, redacted, in a private file. Output then goes through a pipe, so some programs drop color. |
| `--full` | `--env` and `--capture`. |

## Where it's kept

Everything is in `~/.local/share/tally`:

- `records.jsonl` is the record: one JSON object per line, only ever added to. The newest line for an `id` wins. [What a record holds](docs/records.md) lists the fields, so your own scripts can read it.
- `records.backup.jsonl` is a copy of it. Both are on one disk, so keep another elsewhere if the record matters to you.
- `Timing.xlsx` is the same as a spreadsheet, for people who would rather sort and filter.

Titles, commands, and commit subjects are stored, with keys and email addresses removed by pattern. A pattern can miss one, so read a file before you share it.

## GitHub Actions

To add workflow runs and deploys, sign in to [`gh`](https://cli.github.com) and put this in `~/.config/tally/config.json`:

```json
{
  "github_owner": "your-account",
  "deploy_jobs": { "your-repo|deploy.yml|deploy": "prod" }
}
```

The account can be an organization or your own. [Settings](docs/settings.md) has the rest.

## Remove it

```sh
tally service uninstall
pipx uninstall tally
```

Your record stays until you delete `~/.local/share/tally` and `~/.config/tally`.

## Read more

- [Settings](docs/settings.md)
- [Keeping it running, and rows from other machines](docs/running.md)
- [What a record holds, and its limits](docs/records.md)
- [Contributing](CONTRIBUTING.md)
- [Report a security problem](SECURITY.md)

Licensed under [MIT](LICENSE).
