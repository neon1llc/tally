# Settings

Settings are optional. They go in `~/.config/tally/config.json`, or wherever `TALLY_CONFIG` points, as one JSON object. `tally doctor` says whether the file could be read and names any setting it does not know.

## Common

| Setting | What it does | Default |
|---|---|---|
| `github_owner` | The organization or personal account whose Actions runs are read. `github_org` is an older name for it. | none, so GitHub is skipped |
| `deploy_jobs` | Which workflow jobs are deploys, and to where. See below. | none |
| `timezone` | The time zone for what is shown, such as `Europe/Paris`. | this machine's |
| `clones_dir` | The folder your git clones are in. Tally looks there for the commits of each job. | `~/code` |
| `data_dir` | Where the record is kept. | `~/.local/share/tally` |
| `env_vars` | The environment variables `tally run --env` saves, as a list. | a few common ones |
| `location` | What to call this machine. | `Mac`, or the system's name |

### Deploy jobs

Each key is `repository|workflow file|job name`, and the value is the environment:

```json
{
  "github_owner": "your-account",
  "deploy_jobs": {
    "web|deploy.yml|deploy": "prod",
    "web|preview.yml|deploy": "staging"
  }
}
```

A job of a called workflow needs its whole name, such as `caller / job`. When you change this setting, the last 7 days are read again, and rows that no longer count as deploys leave the totals.

Deploy commands run in a session are found without any setting: `terraform apply`, `aws s3 sync` and similar, and scripts or `make` and `npm run` targets with `deploy` in the name.

## Prices and models

| Setting | What it does | Default |
|---|---|---|
| `prices` | Dollars per million tokens, by part of a model's name, in this order: input, five-minute cache writes, one-hour cache writes, cache reads, output. | none, so no prices are shown |
| `model_order` | Models from weaker to stronger, one list per maker. It tells when a job was handed to a stronger model. | `[["haiku", "sonnet", "opus", "fable"]]` |

A model that costs more for a long prompt gets a second entry:

```json
{
  "prices": {
    "model-a": [2, 2.5, 4, 0.2, 10],
    "model-a over 200000": [4, 5, 8, 0.4, 15]
  }
}
```

These numbers only show the shape. Take real ones from your provider's price list. The spreadsheet's Sessions sheet has costs without this setting if [`ccusage`](https://github.com/ryoppippi/ccusage) is installed.

## API cost and credits

| Setting | What it does | Default |
|---|---|---|
| `api_log` | A file your scripts add one JSON line to for each Claude API call: `id`, `at`, `job`, `step`, `batch`, `model`, `tier`, `input`, `cached`, `cache_write`, `cache_write_1h`, `output`, `price` in dollars, `result`, `session`. No prompts or keys. | none |
| `grants` | Credit grants you have, each with `name`, `amount`, `expires`, and if wanted `from` and `used` (spent before the log began). | none |

The calls appear on the API sheet. `tally credits` shows what is left of each grant:

```json
{
  "api_log": "~/.local/state/tally/api-calls.jsonl",
  "grants": [{ "name": "monthly credit", "amount": 50, "expires": "2027-02-01" }]
}
```

The Claude API reports cost but not credit balances or expiry dates, so this is your entered amounts less the logged cost, charged to the grant that expires first. The billing page of the Console is the record. A grant that renews needs a new entry.

## Less common

| Setting | What it does |
|---|---|
| `command_wrappers` | Patterns for commands that wrap a deploy, such as `["\\S*with-secrets"]` for a script that loads credentials first. |
| `github_token_file` | A file only you can read, holding a fine-grained token. It is used for calls about the account's repositories, and other calls use `gh`'s own sign-in. |
| `launchd_label` | The name of the background job on macOS. The default is `local.tally`. |
| `queue`, `session_url` | [Rows from other machines](running.md#rows-from-other-machines). |
| `heartbeat` | [Word that the machine is off](running.md#know-when-the-machine-is-off), through CloudWatch. |
| `push` | [A copy in DynamoDB](running.md#a-copy-in-dynamodb), for a web page. |

`CLAUDE_CONFIG_DIR` and `CODEX_HOME` are followed when set, as Claude Code and Codex do.
