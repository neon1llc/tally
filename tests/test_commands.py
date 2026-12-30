"""tests/test_commands.py - What a new user meets: each command's help, plain messages for mistakes, and an empty machine."""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tally import github, service  # noqa: E402
from tally.claude import claude_file  # noqa: E402


class Commands(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)

    def tally(self, *args, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TALLY", "CLAUDE", "CODEX", "TZ"))}
        return subprocess.run([sys.executable, str(ROOT / "bin/tally"), *args], env={**env, "HOME": str(self.home), **extra},
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def settings(self, **values):
        path = self.home / ".config/tally/config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(values))

    def test_every_command_has_help(self):
        for name in ("run", "list", "report", "losses", "add", "service", "watch", "health", "doctor"):
            got = self.tally(name, "--help")
            self.assertEqual((got.returncode, got.stdout[:6]), (0, "usage:"), name)
        self.assertIn("tally service", self.tally("service", "--help").stdout)
        self.assertRegex(self.tally("--version").stdout, r"^tally \d+\.\d+\.\d+$")

    def test_mistakes_get_a_plain_message(self):
        for args in (["bogus"], ["--since", "soon"], ["report", "--since", "soon"], ["losses", "--hold", "x"], ["service"], ["--wrong"]):
            got = self.tally(*args)
            self.assertEqual(got.returncode, 2, args)
            self.assertIn("error:", got.stderr)
            self.assertNotIn("Traceback", got.stderr)

    def test_an_empty_machine_says_what_to_do(self):
        self.assertIn("tally run -- COMMAND", self.tally().stdout)
        for name in ("list", "report"):
            self.assertIn("Nothing recorded yet", self.tally(name).stdout)

    def test_a_first_command_is_listed(self):
        self.assertEqual(self.tally("run", "--note", "Try it", "--", "false").returncode, 1)
        self.assertRegex(self.tally("list").stdout, r"command .*failed \(exit 1\).*Try it")
        self.assertNotIn("Deploys", self.tally("report").stdout)

    def test_a_reader_that_leaves_early_is_no_error(self):
        self.tally("run", "--", "true")
        got = subprocess.run(["sh", "-c", '"$0" "$1" list | true', sys.executable, str(ROOT / "bin/tally")], env={**os.environ, "HOME": str(self.home)}, capture_output=True, text=True, timeout=60)
        self.assertEqual(got.stderr, "")

    def test_doctor_names_what_needs_fixing(self):
        good = self.tally("doctor")
        self.assertNotIn("Traceback", good.stderr)
        self.assertIn("Settings      defaults", good.stdout)
        self.settings(github_ower="acme")
        got = self.tally("doctor")
        self.assertEqual(got.returncode, 1)
        self.assertIn("does not know: github_ower", got.stdout)

    def test_time_zone_is_the_machine_s_unless_set(self):
        self.assertIn("Asia/Tokyo", self.tally("doctor", TZ="Asia/Tokyo").stdout)
        self.settings(timezone="Europe/Paris")
        self.assertIn("Europe/Paris", self.tally("doctor", TZ="Asia/Tokyo").stdout)
        self.settings(timezone="Nowhere")
        self.assertIn("timezone not used", self.tally("list").stderr)

    def test_logs_are_found_where_the_tools_were_told_to_keep_them(self):
        log = self.home / "elsewhere/projects/p/s.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text("{}\n")
        self.assertIn("1 session logs", self.tally("doctor", CLAUDE_CONFIG_DIR=str(self.home / "elsewhere")).stdout)


class Service(unittest.TestCase):
    def test_a_launchd_agent(self):
        with mock.patch.object(service.sys, "platform", "darwin"):
            got = plistlib.loads(service.text_of("/opt/py"))
        self.assertEqual(got["ProgramArguments"], ["/opt/py", "-m", "tally", "watch"])
        self.assertTrue(got["KeepAlive"] and got["RunAtLoad"] and got["EnvironmentVariables"]["PATH"])

    def test_a_systemd_unit(self):
        with mock.patch.object(service.sys, "platform", "linux"), mock.patch.dict(os.environ, {"PATH": '/a b:/100%'}):
            got = service.text_of("/opt/my py").decode()
        self.assertIn('ExecStart="/opt/my py" -m tally watch\n', got)
        self.assertIn('Environment="PATH=/a b:/100%%"\n', got)

    def test_a_job_set_up_by_hand_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            for platform, text in (("linux", "[Service]\n"), ("darwin", "<plist><dict/></plist>")):
                path = Path(tmp) / platform
                path.write_text(text)
                with mock.patch.object(service.sys, "platform", platform):
                    self.assertFalse(service.own(path))
                    path.write_bytes(service.text_of())
                    self.assertTrue(service.own(path))


class Account(unittest.TestCase):
    def names(self, login):
        def ask(path):
            asked.append(path)
            if path.startswith("orgs/"):
                raise subprocess.CalledProcessError(1, "gh", output="HTTP/2.0 404 Not Found\n")
            return {"login": login} if path == "user" else [{"name": "site"}]
        asked = []
        with mock.patch.object(github, "ORG_NAME", "Sam"):
            self.assertEqual(github.repositories(ask=ask), [{"name": "site"}])
        return asked[-1]

    def test_a_personal_account_is_read_too(self):
        self.assertTrue(self.names("sam").startswith("user/repos?affiliation=owner&"))
        self.assertTrue(self.names("kim").startswith("users/Sam/repos?"))

    def test_an_organization_s_later_pages_are_read(self):
        pages = {"": [{"name": str(n)} for n in range(100)], "2": [{"name": "last"}]}
        got = github.repositories(ask=lambda path: pages[path.partition("&page=")[2]])
        self.assertEqual((len(got), got[-1]["name"]), (101, "last"))


class TodoList(unittest.TestCase):
    def test_claude_code_s_own_list_gives_steps(self):
        def call(second, *todos):
            use = {"type": "tool_use", "id": f"t{second}", "name": "TodoWrite", "input": {"todos": [{"content": c, "status": s} for c, s in todos]}}
            return {"type": "assistant", "timestamp": f"2026-01-02T15:00:{second:02}Z", "message": {"id": f"m{second}", "model": "claude-x", "content": [use]}}
        rows = [{"type": "user", "timestamp": "2026-01-02T15:00:00Z", "message": {"content": "go"}},
                call(5, ("Read it", "in_progress"), ("Fix it", "pending")), call(20, ("Read it", "completed"), ("Fix it", "in_progress"))]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "s.jsonl"
            log.write_text("\n".join(map(json.dumps, rows)))
            steps = [r for r in claude_file(str(log)) if r["kind"] == "step"]
        self.assertEqual([(r["what"], r["end"] - r["start"]) for r in steps], [(["Read it"], 15)])


if __name__ == "__main__":
    unittest.main()
