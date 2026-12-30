# tests/test_records.py - Tests for rows a later read corrects, session names, titles, and the alarm's heartbeat.
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally import cli, github, heartbeat, names, run, store, turns

JOBS = {"site|deploy.yml|dev / rebuild / deploy": "dev", "admin|dev.yml|deploy": "dev"}


class Corrections(unittest.TestCase):
    def test_only_the_named_job_of_a_called_workflow_is_a_deploy(self):
        with mock.patch.object(github, "DEPLOY_JOBS", JOBS):
            env = lambda job, repo="site", file="deploy.yml": github.deploy_env(repo, f".github/workflows/{file}", job)
            self.assertEqual([env("dev / rebuild / deploy"), env("dev / sync"), env("dev / rebuild / behavior (0)")], ["dev", None, None])
            self.assertEqual(env("deploy (us)", "admin", "dev.yml"), "dev")

    def test_a_wrong_deploy_row_is_voided_and_can_come_back(self):
        row = lambda job: dict(id=f"deploy:gh:1:1:{job}", kind="deploy", repo="site", start=1, end=2)
        records = {r["id"]: r for r in (row("dev / sync"), row("dev / rebuild / deploy"))}
        with mock.patch.object(github, "DEPLOY_JOBS", JOBS), mock.patch.object(cli, "DEPLOY_JOBS", JOBS):
            changed = cli.misfiled(records)
            self.assertEqual([(r["id"], r["void"]) for r in changed], [("deploy:gh:1:1:dev / sync", True)])
            records.update((r["id"], r) for r in changed)
            self.assertEqual(cli.misfiled(records), [])
            self.assertEqual([r["id"] for r in store.count_once(records.values())], ["deploy:gh:1:1:dev / rebuild / deploy"])
        with mock.patch.object(github, "DEPLOY_JOBS", {"site|deploy.yml|dev / sync": "dev"}), mock.patch.object(cli, "DEPLOY_JOBS", {"x": 1}):
            self.assertNotIn("void", cli.misfiled(records)[0])

    def test_a_checklist_row_the_new_read_does_not_give_is_retired(self):
        old = {i: dict(id=i, session=s, start=t) for i, s, t in (("step:list:a", "s", 10), ("step:list:b", "s", 10), ("step:list:c", "other", 10), ("step:list:d", "s", 1), ("step:mine", "s", 10))}
        got = [dict(id="s:1", kind="session turn", session="s", start=10), dict(id="step:list:a", kind="step", session="s", start=10)]
        self.assertEqual([r["id"] for r in cli.retired(old, got, 5)], ["step:list:b"])


class Names(unittest.TestCase):
    def test_project_name_wins_then_the_app_then_the_lane(self):
        home, out = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        store = home / names.STORE / "account/org"
        store.mkdir(parents=True)
        (home / ".codex").mkdir()
        app = lambda n, **more: (store / f"local_{n}.json").write_text(json.dumps(dict(cliSessionId=n, **more)))
        app("one", title="Local session (from a project)", remoteControlSpawn={"ccrSessionId": "session_X"})
        app("two", title="Fix the menu")
        app("three", title="Local session (from a project)")
        (store / "local_bad.json").write_text("{")
        (out / "names.json").write_text(json.dumps({"cse_X": "Ship the release"}))
        (home / ".codex/session_index.jsonl").write_text(json.dumps({"id": "lane", "thread_name": "audit-1"}) + "\n")
        got = names.session_names(home, out)
        self.assertEqual(got, {"one": "Ship the release", "two": "Fix the menu", "lane": "audit-1", "X": "Ship the release"})
        rows = [dict(id=str(n), kind=k, session=s, thread=t) for n, (k, s, t) in enumerate((("session turn", "one", "unknown"), ("step", "one", "List"), ("session turn", "two", "Fix the menu"), ("session turn", "three", "unknown")))]
        self.assertEqual([(r["id"], r["thread"]) for r in names.named(rows, got)], [("0", "Ship the release")])
        self.assertEqual(names.named([dict(kind="deploy", session="three", cloud="X", thread="unknown")], got)[0]["thread"], "Ship the release")


class Titles(unittest.TestCase):
    def test_commit_subjects(self):
        self.assertEqual(turns.subject_of('git add -A && git commit -q -m "feat: x (y)" && git push'), ["feat: x (y)"])
        self.assertEqual(turns.subject_of("git commit -m \"$(cat <<'EOF'\nfix: long one\n\nbody\nEOF\n)\""), ["fix: long one"])
        self.assertEqual(turns.subject_of("git log --grep commit"), [])

    def test_a_deploy_nobody_described_says_what_and_where(self):
        self.assertEqual(turns.deploy_label("Deploy script", "bash scripts/deploy-dev.sh", "dev", "acme-admin"), "Deploy acme-admin to dev (deploy-dev.sh)")
        self.assertEqual(turns.deploy_label("Terraform apply", "terraform -chdir=infra/envs/dev apply", "dev", "unknown"), "Terraform apply to dev (envs/dev)")

    def test_a_command_without_a_note_gets_a_short_name(self):
        self.assertEqual(run.brief(["docker", "run", "-e", "TOKEN=abc", "image"]), "Ran docker run")
        self.assertEqual(run.brief(["A=1", "/usr/bin/make", "-j2"]), "Ran make")

    def test_a_github_step_nobody_named(self):
        self.assertEqual(github.step_name("Run actions/checkout@abc123", "build"), "actions/checkout")
        self.assertEqual(github.step_name('Run skip="false"', "build"), "unnamed step of build")


class Heartbeat(unittest.TestCase):
    def test_sent_only_when_set_and_a_failure_is_a_problem(self):
        self.assertIsNone(heartbeat.beat({}))
        sent = []
        self.assertIsNone(heartbeat.beat({"namespace": "tally", "metric": "refresh", "profile": "p", "region": "r"}, lambda a: sent.append(a) or ""))
        self.assertIn("put-metric-data", sent[0])

        def refuse(args):
            raise OSError("no network")

        self.assertIn("no network", heartbeat.beat({"namespace": "tally", "metric": "refresh"}, refuse))


if __name__ == "__main__":
    unittest.main()
