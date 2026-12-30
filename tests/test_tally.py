# tests/test_tally.py - Tests for the log adapters, deploy rules, redaction and reports.
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally import claude, codex, report, run, sheets, store, turns
from tally.cli import log_sources


def write(rows):
    f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
    f.write("\n".join(json.dumps(r) for r in rows))
    f.close()
    return f.name


def at(second):
    return f"2026-01-02T15:00:{second:02}.000Z"


def assistant(second, blocks, tokens=100):
    usage = {"input_tokens": 1, "cache_read_input_tokens": tokens, "output_tokens": 5, "cache_creation_input_tokens": 0, "cache_creation": {"ephemeral_1h_input_tokens": second}}
    return {"type": "assistant", "timestamp": at(second), "message": {"id": f"m{second}", "model": "claude-x", "usage": usage, "content": blocks}}


class ClaudeLog(unittest.TestCase):
    def setUp(self):
        call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cd /tmp/shop && AWS_PROFILE=p ./scripts/deploy-dev.sh", "description": "Deploy the shop to dev"}}
        result = {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
        self.records = list(claude.claude_file(write([
            {"type": "user", "timestamp": at(0), "message": {"content": "do it"}},
            assistant(2, [call]),
            {"type": "user", "timestamp": at(32), "message": {"content": [result]}},
            assistant(40, [{"type": "text", "text": "done"}], 500)])))

    def test_turn_times_tokens_and_context(self):
        turn = self.records[0]
        self.assertEqual(turn["end"] - turn["start"], 40)
        self.assertEqual(turn["tools"]["Bash"], [1, 30.0])
        self.assertEqual((turn["ctx_start"], turn["ctx_peak"], turn["output"], turn["cache_write_1h"]), (101, 501, 10, 42))

    def test_deploy_command_becomes_a_deploy(self):
        deploy = self.records[1]
        self.assertEqual((deploy["kind"], deploy["env"], deploy["repo"], deploy["result"]), ("deploy", "dev", "unknown", "succeeded"))
        self.assertEqual(deploy["end"] - deploy["start"], 30)


class CodexLog(unittest.TestCase):
    def test_repeated_totals_count_once(self):
        usage = {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 3}
        count = {"type": "token_count", "info": {"last_token_usage": usage, "total_token_usage": usage}}
        rows = [{"type": "event_msg", "timestamp": at(0), "payload": {"type": "task_started"}},
                {"type": "event_msg", "timestamp": at(1), "payload": count},
                {"type": "event_msg", "timestamp": at(2), "payload": count}]
        turn = list(codex.codex_file(write(rows)))[0]
        self.assertEqual((turn["calls"], turn["input"], turn["cached"], turn["output"]), (1, 6, 4, 3))


class Rules(unittest.TestCase):
    def test_commands_that_only_mention_a_deploy_do_not_count(self):
        for command in ("cat scripts/deploy-dev.sh", "terraform plan", "aws s3 sync . s3://x --dryrun", "grep deploy x"):
            self.assertIsNone(store.DEPLOY_COMMAND.match(command), command)

    def test_heredoc_text_and_downloads_are_not_deploys(self):
        command = "cat > notes <<'E'\n./scripts/deploy-prod.sh\nE\naws s3 sync s3://bucket ./copy"
        lines = store.HEREDOC.sub("", command).split("\n")
        self.assertFalse([line for line in lines if store.DEPLOY_COMMAND.match(line)])

    def test_target_in_the_command_wins(self):
        self.assertEqual(store.env_of("terraform -chdir=envs/dev apply", "Match prod on dev"), "dev")
        self.assertEqual(store.env_of("./run", "Publish to production"), "prod")
        self.assertEqual(store.env_of("./run", "Compare dev and prod"), "unknown")

    def test_wrapper_hides_secret_values(self):
        text = run.shown(["tool", "--token", "abc", "API_KEY=xyz", "ok"])
        self.assertEqual(text, "tool --token [removed] API_KEY=[removed] ok")

    def test_run_options(self):
        self.assertEqual(run.parse(["--", "ls"]), (["ls"], None, False, ""))
        self.assertEqual(run.parse(["--full", "--note", "why", "--", "ls", "-a"]), (["ls", "-a"], [], True, "why"))
        self.assertEqual(run.parse(["--env=A,B", "ls"]), (["ls"], ["A", "B"], False, ""))
        self.assertIsNone(run.parse(["--nope", "ls"]))

    def test_every_commit_of_a_turn_is_kept_up_to_fifty(self):
        turn = turns.Turn(0)
        for n in range(60):
            turn.tool_start(str(n), "Bash", n, {"command": f'git commit -qm "feat: {n}"'}, "")
        turn.end = 100
        self.assertEqual(turn.record("x", {})["subjects"], [f"feat: {n}" for n in range(50)])

    def test_subjects_given_through_a_shell_function(self):
        command = 'c() { git add -A; git commit -qm "$1"; }; c "fix: it"\nx && c \'docs: two\'; c "$name"'
        self.assertEqual(turns.subject_of(command), ["fix: it", "docs: two"])
        self.assertEqual(turns.subject_of('function c {\n git commit -m "$1"\n}\nc "a"'), [])  # not the form c()
        self.assertEqual(turns.subject_of('c() {\n  git add -A\n  git commit -qm "${1}"\n}\nc "feat: lines"'), ["feat: lines"])
        self.assertEqual(turns.subject_of('c() { echo "$1"; }; c "fix: no commit"; git commit -m "real"'), ["real"])
        self.assertEqual(turns.subject_of('c "fix: defined elsewhere"'), [])
        self.assertEqual(turns.subject_of('c(){ m="$1"; shift; git add "$@" && git commit -qm "$m"; }; c "fix: it" a.py'), ["fix: it"])

    def test_captured_text_is_redacted(self):
        text = run.redact('password: hunter2\nAuthorization: Bearer abc.def\n{"api_key": "xyz123"}\nok')
        for secret in ("hunter2", "abc.def", "xyz123"):
            self.assertNotIn(secret, text)
        self.assertIn("\nok", text)

    def test_a_bare_aws_secret_key_is_removed(self):
        fake = "/".join(["wJalrXUtnFEMI", "K7MDENG", "bPxRfiCY" + "EXAMPLEKEY"])  # AWS's documented fake, split for scanners
        for line in (fake, f"  {fake}\n", f'"{fake}",', f"value={fake}.", f"one\t{fake}\ttwo"):
            self.assertNotIn(fake, run.redact(line))
            self.assertIn("[removed]", run.redact(line))

    def test_hashes_ids_and_paths_are_not_taken_for_keys(self):
        for text in ("3f786850e387550fdab836ed7e6dc881de23001b",  # git commit
                     "sha256-n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=",  # package integrity hash
                     "123e4567-e89b-12d3-a456-426614174000",
                     "/Users/someone/code/projects/tallyTools",
                     "src/main/java/com/Example/UserService12",
                     "app/Http/Controllers/UserAuthController"):
            self.assertEqual(run.redact(text), text)

    def test_secrets_are_removed_and_commit_hashes_kept(self):
        self.assertNotIn("someone@example.com", store.clean("mail someone@example.com"))
        self.assertNotIn("sk_" + "live_abcdefgh1234", store.clean("key sk_" + "live_abcdefgh1234"))
        self.assertIn("a" * 39 + "1", store.clean("a" * 39 + "1"))

    def test_spreadsheet_is_valid_xml(self):
        import xml.dom.minidom
        path = Path(tempfile.mkdtemp()) / "t.xlsx"
        sheets.xlsx(path, [("One", [("Text", 10), ("Number", 5)], [["• a\n• b <&>\x01", 3]])])
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                xml.dom.minidom.parseString(z.read(name))


class Deploys(unittest.TestCase):
    def records(self, deploys):
        turn = turns.Turn(100.0)
        turn.end = 200.0
        turn.deploys = deploys
        base = dict(kind="session turn", by="Claude", thread="t", session="s", repo="unknown", env="", folder="~")
        return [r for r in turns.emit_turns([turn], base, "s") if r["kind"] == "deploy"]

    @staticmethod
    def deploy(repo, start=150.0, env="dev"):
        return dict(step="Deploy script", label="Deploy site to dev", env=env, repo=repo, background=False, start=start, end=start + 10, failed=False)

    def test_repo_named_later_updates_the_same_deploy(self):
        first = self.records([self.deploy("unknown")])
        later = self.records([self.deploy("acme-web")])
        self.assertEqual([r["id"] for r in first], [r["id"] for r in later])
        self.assertEqual(later[0]["repo"], "acme-web")

    def test_two_deploys_to_one_environment_in_one_second_are_both_kept(self):
        ids = [r["id"] for r in self.records([self.deploy("a"), self.deploy("b")])]
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(set(ids)), 2)


class CountOnce(unittest.TestCase):
    @staticmethod
    def record(rid, repo, start=100.0, end=110.0, what=("Deploy web to dev",), session="s", kind="deploy"):
        return dict(id=rid, kind=kind, session=session, env="dev", repo=repo, start=start, end=end, what=list(what))

    def kept(self, *records):
        return [r["id"] for r in store.count_once(records)]

    def test_same_deploy_named_and_unknown_counts_once(self):
        self.assertEqual(self.kept(self.record("u", "unknown"), self.record("n", "acme-web")), ["n"])

    def test_wider_unknown_record_holding_the_named_deploy_stays(self):
        wide = self.record("u", "unknown", 50.0, 110.0, ("Deploy admin to dev", "Deploy web to dev"))
        self.assertEqual(self.kept(wide, self.record("n", "acme-web")), ["u"])

    def test_old_and_new_id_of_one_deploy_count_once(self):
        record = {"kind": "deploy", "session": "s", "repo": "shop", "env": "dev", "start": 1.0, "end": 9.0, "what": ["x"]}
        records = [dict(record, id="deploy:s:1:dev:shop"), dict(record, id="deploy:s:1:dev")]
        self.assertEqual([r["id"] for r in store.count_once(records)], ["deploy:s:1:dev"])

    def test_different_deploys_are_all_kept(self):
        first = self.record("u", "unknown")
        for other in (self.record("n", "acme-web", 200.0, 210.0), self.record("n", "acme-web", session="t"),
                      self.record("n", "acme-web", what=("Deploy api to dev",)),
                      self.record("n", "acme-web", 102.0, 108.0)):  # side by side: no shared timestamp
            self.assertEqual(self.kept(first, other), ["u", "n"], other)
        self.assertEqual(self.kept(self.record("a", "a"), self.record("b", "b")), ["a", "b"])

    def test_report_and_spreadsheet_count_it_once_and_delete_nothing(self):
        records = {r["id"]: r for r in (dict(self.record("u", "unknown"), by="Claude"), dict(self.record("n", "acme-web"), by="Claude"))}
        with mock.patch.object(report, "load", lambda: list(records.values())), contextlib.redirect_stdout(io.StringIO()) as out:
            report.report(["--since", "1969-12-01"])
        self.assertIn("1 records", out.getvalue())
        self.assertNotIn("dev unknown", out.getvalue())
        with mock.patch.object(sheets, "OUT", Path(tempfile.mkdtemp())), mock.patch.object(sheets, "session_costs", lambda *a: []):
            self.assertEqual(sheets.build(records, "1970-01-01"), (1, 0))
        self.assertEqual(len(records), 2)


class Sources(unittest.TestCase):
    def test_codex_archived_sessions_are_read(self):
        home = Path(tempfile.mkdtemp())
        for folder in ("sessions/2026/12/27", "archived_sessions"):
            (home / ".codex" / folder).mkdir(parents=True)
            (home / ".codex" / folder / "rollout.jsonl").write_text("")
        (home / ".claude/projects/p").mkdir(parents=True)
        (home / ".claude/projects/p/a.jsonl").write_text("")
        (home / ".claude/projects/claude-mem-observer-sessions").mkdir(parents=True)
        (home / ".claude/projects/claude-mem-observer-sessions/b.jsonl").write_text("")
        files = [str(f) for _, f in log_sources(home)]
        self.assertEqual(len(files), 3)
        self.assertTrue(any("archived_sessions" in f for f in files))
        self.assertFalse(any("claude-mem-observer" in f for f in files))


class Reruns(unittest.TestCase):
    def test_unread_earlier_attempt_is_fetched_even_when_the_latest_is_recorded(self):
        from tally import github
        run = {"id": 7, "run_attempt": 2}
        calls = []

        def fetch(api):
            calls.append(api)
            return {"conclusion": "failure", "run_attempt": 1}

        got = github.earlier_attempts("site", run, {"gh:7:2": {}}, fetch)
        self.assertEqual([(repo, prefix) for repo, _, prefix in got], [("site", "attempts/1/")])
        self.assertTrue(calls[0].endswith("/actions/runs/7/attempts/1"))

    def test_read_attempts_are_not_fetched_again(self):
        from tally import github
        self.assertEqual(github.earlier_attempts("site", {"id": 7, "run_attempt": 2}, {"gh:7:1": {}}, lambda api: self.fail(api)), [])


if __name__ == "__main__":
    unittest.main()
