# Running it

## In the background

```sh
tally service install      # start it now, and whenever you sign in
tally service status
tally service uninstall
```

On macOS this writes a launchd agent, and on Linux a systemd user service. Neither needs administrator rights. Both run only while you are signed in, unless you turn on lingering on Linux with `loginctl enable-linger`. A job of the same name that you wrote yourself is left as it is.

The service runs `tally watch`, which does three things side by side:

| How often | What it reads |
|---|---|
| 5 seconds after a log changes, and at least every minute | Session logs, and rows from other machines |
| Every minute | GitHub runs of repositories pushed to in the last 3 hours |
| Every 15 minutes | All repositories, how each job turned out, and session costs |

Tally leaves half of GitHub's hourly limit for your other tools. When less is left, it waits and reads the rest later.

## Check that it works

`tally health` exits 1 when a refresh failed for 15 minutes, or when none finished in time. Add `--notify` for a desktop notification, repeated at most every six hours, and `--repair` to restart the service first. To check on a schedule, run `tally health --notify --repair` every 10 minutes from cron, launchd, or a systemd timer.

On macOS the service writes to `~/.local/share/tally/watch.log`. On Linux, use `journalctl --user -u tally`.

## Know when the machine is off

A machine that is off cannot report itself. With this setting, each full pass sends one data point to CloudWatch through the AWS CLI, and an alarm that treats missing data as breaching can then send you an email:

```json
{ "heartbeat": { "namespace": "Tally", "metric": "Refreshed", "profile": "your-profile", "region": "us-east-1" } }
```

## Rows from other machines

A machine that cannot write to this record can leave rows on a branch of a GitHub repository, one JSON file per row under `rows/`:

```json
{ "queue": { "repo": "your-account/your-repo", "branch": "tally-queue" } }
```

The next `tally` adds them. A row written again replaces the earlier copy. A row can name its cloud session in `cloud`, and `session_url` in settings turns that into a link. `names.json` on the same branch maps session ids to titles, for sessions whose own logs hold none.

## A copy in DynamoDB

With this setting, each refresh copies new rows to a DynamoDB table through the AWS CLI, so a web page can show them:

```json
{ "push": { "table": "your-table", "profile": "your-profile", "region": "us-east-1" } }
```

The table needs a partition key `pk` and a sort key `sk`, both strings. Rows go under `pk = TALLY`, sorted by start time. The first run sends the last 30 days. Only the fields a page would show are sent, and `tally/push.py` lists them.
