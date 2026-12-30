# Contributing

Issues and pull requests are welcome.

```sh
python3 -m unittest discover -s tests
bin/tally --help
```

- Python 3.9 or later, and no other packages. Open an issue before adding one.
- A new source is one module in `tally/` that yields records, like `claude.py`, `codex.py`, or `github.py`. [What a record holds](docs/records.md) lists the fields.
- The record is only ever added to. Nothing may delete or shorten it.
- `tally run` must never change what a command does, even when recording fails.
- Every file opens with a line that says what it is for.
- Tests use no network and never touch your own record.
- Use [Conventional Commits](https://www.conventionalcommits.org/), and add a line to `CHANGELOG.md` for any change users would notice.

Don't paste your own records or session logs into an issue. They can hold titles, paths, and commands from private work.

`python3 scripts/verify_records.py` compares a day of your record with the logs it came from, which helps after a change to how logs are read.
