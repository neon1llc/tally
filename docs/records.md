# What a record holds

## Shape

Every source writes the same JSON. These fields are always there:

| Field | Holds |
|---|---|
| `id` | A name that stays the same when the row is written again. The newest line for an `id` wins |
| `kind` | `session turn`, `subagent`, `Codex turn`, `command`, `deploy`, `CI run`, `step`, or `cloud thread` |
| `by` | What did it, such as `Claude`, `Codex`, `Command`, or `GitHub Actions` |
| `start`, `end` | Seconds since 1970, in UTC |
| `what`, `breakdown` | Lists of short lines: what was done, and where the time went |
| `repo`, `env` | The repository's name, and `dev`, `staging`, or `prod` for a deploy |
| `result` | How it ended, in words |

A row also holds what else its source knows: the thread, model, effort, context size, tokens, tool errors, files, test runs, interruptions, and compactions. Missing values show as unknown in the spreadsheet. A line with `"void": true` takes that `id` out of the totals. A deploy stored both with its repository and as unknown is counted once, and both lines stay in the record.

To add a row of your own, `id`, `start`, and `end` are enough:

```sh
echo '{"id": "backup-1", "start": 1798560000, "end": 1798560420, "what": ["Nightly backup"], "result": "done"}' | tally add
```

## Steps and failures

The Steps sheet has one row per step or failure: job, step, outcome, component, reason, what was done, where it was checked, a link, and the model and context size when the writer knows them. A failed GitHub job gets a row of its own, with the reason taken from its log, and either the next green run or "flaky" when the same commit later passed.

Each line ticked on a session's progress checklist also becomes a row, with its model and context size, so no one has to ask for one. Lines ticked in one update share the time since the one before, and say so.

## Location and resources

Location is where the work ran: this machine (`location` in settings, else its system name), `Cloud`, `GitHub runner`, `Mac runner` or `Own runner`, the last three from a job's runner labels. A queued row says its own.

Resources touched lists what a command created, changed or removed: AWS servers with type and region, buckets, functions and other AWS calls, Terraform resources from the apply output, and GitHub refs pushed. Only names and ids are kept. Reads are left out, and so is what a script does inside itself or what a GitHub job changes, since neither shows in the command.

Older rows get a location only where the record proves it. Logs still on disk are read again, which fills their resources.

## Kind of job and outcome

Each Claude or Codex job also gets these, read from the record and local git with no model calls. What cannot be known stays blank.

A job's commits are those git printed, and those found by their subject and the job's time: in its own repository, else in another clone when that one alone has the subject in that time. Fixes are traced in each clone that holds some of them.

- `job`: `deploy`; else for changes the type its commit subjects give, such as `feature`, `fix` or `docs`, or `change` without one; else `verify` (ran tests), the agent type it ran as, `research` (read or searched), `commands`, or `reply`.
- `fix_followed`: true when a commit starting `fix`, `hotfix` or `revert` changed or removed lines the job wrote, within 7 days, and those were at least a fifth of what it changed (imports and lone brackets aside); false when those days passed without one. `git blame` tells whose lines they were (the SZZ method). A fix that only adds lines names nobody, so some rework is missed, and a changed line does not prove the job caused the fault.
- `repaired_by`: the short hashes of every later fix that counts by the rule above, oldest first; absent when there are none.
- `outcome`: `passed first time` when the GitHub checks on its commits passed and no fix followed; `needed a fix` when a later fix changed its lines, or when a check failed that had not failed in the run before it and a later commit of the job's own turned it green. A failed check that nobody can tie to the job leaves it blank; `needed a stronger model` when a job of a stronger model made that fix. `model_order` in settings lists models from weaker to stronger, one list per maker.

`tally report` ends with a table by kind, model and effort: jobs, time, output tokens, outcomes, and the share that needed rework. A second table gives the full cost of a finished job (one with a known outcome), redos included: the jobs that made the fixes in `repaired_by`, and their fixes in turn, each counted once. A job that directly repaired several is split evenly between them. It shows the share that passed first time, and median time and output tokens for the job alone and with redos, over the same jobs. Time is summed working time, not the wait from start to the last fix. A job is `unknown` when a fix in its chain belongs to no recorded job or a job there has no token count. With `prices` in settings (dollars per million tokens of input, five-minute cache writes, one-hour cache writes, cache reads and output, by part of a model's name), it also gives the list price of those tokens. Rows need 10 finished jobs.

## Limits

Sessions that run on another machine are included only if something writes their rows to the queue. Claude Code deletes old logs, so run this often enough to keep them. A command run in the background has an unknown end.
