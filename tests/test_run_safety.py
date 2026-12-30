# tests/test_run_safety.py - Tests that tally run stays transparent and the record never loses data.
"""`tally run` must never change what the command does, and the record must not lose data.
Most tests run the real bin/tally in a temporary folder with its own settings and data folder."""
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tally import run, store  # noqa: E402

TALLY = [sys.executable, str(ROOT / "bin" / "tally")]
# Fake secrets, split in the source so that secret scanners do not flag this file.
GOOGLE_KEY = "AIza" + "SyD-1234567890abcdefghijklmnopqrstu"
SLACK_KEY = "xox" + "b-1234567890-abcdefghij"
JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0In0.SflKxwRJSMeKKF2QT4f"
AWS_FAKE = "wJalrXUtn/K7MDENG" + "/bPxRfiCYEXAMPLEKEY"
GITHUB_TOKEN = "ghp" + "_abcdefgh12345678"
SECRETS = ["hunter2", "s3cretPW", "tok123456", "eyJhbGciOiJIUzI1NiJ9", GOOGLE_KEY, SLACK_KEY, AWS_FAKE, GITHUB_TOKEN]
LEAKY = (f'echo "--password hunter2"; echo "https://bob:s3cretPW@host.example/x"; echo "Bearer tok123456"; '
         f'echo "{JWT}"; echo "{GOOGLE_KEY}"; echo "{SLACK_KEY}"; '
         f'echo "aws_secret_access_key={AWS_FAKE}"; echo "GITHUB_TOKEN={GITHUB_TOKEN}"')


class Sandbox(unittest.TestCase):
    """A temporary settings file, data folder and home folder, so no real data is read or written."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.data = self.dir / "data"
        self.config = self.dir / "config.json"
        self.config.write_text(json.dumps({"data_dir": str(self.data)}))
        (self.dir / "home").mkdir()
        self.env = dict(os.environ, TALLY_CONFIG=str(self.config), HOME=str(self.dir / "home"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def wrap(self, *args, **kwargs):
        if "input" not in kwargs:
            kwargs.setdefault("stdin", subprocess.DEVNULL)
        return subprocess.run(TALLY + ["run", *args], env=self.env, capture_output=True, timeout=60, **kwargs)

    def records(self):
        return store.read_records(self.data / store.RECORDS)

    def last_record(self):
        records, _ = self.records()
        return max(records.values(), key=lambda r: r["start"])


class Transparent(Sandbox):
    def test_exit_code_and_output_are_unchanged(self):
        script = 'printf "out\\n"; printf "err\\n" >&2; exit 3'
        direct = subprocess.run(["sh", "-c", script], capture_output=True)
        for flags in ([], ["--capture"]):
            wrapped = self.wrap(*flags, "--", "sh", "-c", script)
            self.assertEqual((wrapped.returncode, wrapped.stdout, wrapped.stderr),
                             (direct.returncode, direct.stdout, direct.stderr), flags)
        self.assertEqual(self.last_record()["exit_code"], 3)

    def test_input_reaches_the_command(self):
        for flags in ([], ["--capture"]):
            r = self.wrap(*flags, "--", "cat", input=b"hello\n")
            self.assertEqual(r.stdout, b"hello\n", flags)

    def test_a_command_killed_by_a_signal_ends_the_same_way(self):
        r = self.wrap("--", "sh", "-c", "kill -TERM $$")
        self.assertEqual(r.returncode, -signal.SIGTERM)
        self.assertEqual(self.last_record()["exit_code"], -signal.SIGTERM)

    def test_a_signal_sent_to_the_wrapper_reaches_the_command(self):
        p = subprocess.Popen(TALLY + ["run", "--", "sh", "-c", "echo started; exec sleep 20"],
                             env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        self.assertEqual(p.stdout.readline(), b"started\n")
        begun = time.time()
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=15)
        self.assertLess(time.time() - begun, 15)
        self.assertEqual(p.returncode, -signal.SIGTERM)
        self.assertEqual(self.last_record()["exit_code"], -signal.SIGTERM)

    def test_a_closed_reader_does_not_hang_the_command(self):
        p = subprocess.Popen(TALLY + ["run", "--capture", "--", "sh", "-c", "yes"],
                             env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        p.stdout.read(10)
        p.stdout.close()
        p.wait(timeout=20)  # before the fix this never returned


class Recording(Sandbox):
    def test_the_command_runs_when_settings_are_broken(self):
        self.config.write_text("{bad")
        marker = self.dir / "ran"
        r = self.wrap("--", "sh", "-c", f"touch {marker}")
        self.assertTrue(marker.exists())
        self.assertEqual(r.returncode, 0)
        self.assertIn(b"settings not read", r.stderr)

    def test_a_failed_record_is_reported_and_the_result_kept(self):
        (self.dir / "afile").write_text("not a folder")
        self.config.write_text(json.dumps({"data_dir": str(self.dir / "afile")}))
        marker = self.dir / "ran"
        r = self.wrap("--", "sh", "-c", f"touch {marker}; exit 4")
        self.assertTrue(marker.exists())
        self.assertEqual(r.returncode, 4)
        self.assertIn(b"NOT RECORDED", r.stderr)

    def test_a_torn_last_line_does_not_spoil_the_next_record(self):
        self.data.mkdir(parents=True)
        (self.data / store.RECORDS).write_bytes(b'{"id": "torn"')  # a crash cut the last line short
        self.assertEqual(self.wrap("--", "true").returncode, 0)
        records, bad = self.records()
        self.assertEqual(bad, 1)
        self.assertEqual(len(records), 1)


class FullDiskAndLocks(unittest.TestCase):
    def test_a_full_disk_is_reported_and_the_result_kept(self):
        folder = Path(tempfile.mkdtemp())
        full = OSError(errno.ENOSPC, "No space left on device")
        with patch.object(store, "OUT", folder), patch.object(store, "append_to", side_effect=full):
            self.assertEqual(run.wrap(["--", "sh", "-c", "exit 5"]), 5)
            problems = run.record_run(["x"], 0, 1.0, 2.0, "", None, False, {"output": [], "input": [], "errors": []})
        self.assertTrue(problems)
        self.assertIn("No space", problems[0])

    def test_a_record_held_by_another_writer_is_reported_not_dropped(self):
        folder = Path(tempfile.mkdtemp())
        with open(folder / "records.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with patch.object(store, "OUT", folder), patch.object(store, "LOCK_WAIT", 0.3):
                problems = store.store_records([{"id": "x"}])
        self.assertEqual(len(problems), 2)  # backup and record both reported
        self.assertFalse((folder / store.RECORDS).exists())


class Concurrency(Sandbox):
    def test_parallel_runs_lose_nothing(self):
        procs = [subprocess.Popen(TALLY + ["run", "--", "true"], env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(30)]
        for p in procs:
            self.assertEqual(p.wait(timeout=120), 0)
        records, bad = self.records()
        self.assertEqual(bad, 0)
        self.assertEqual(len(records), 30)
        self.assertEqual(len((self.data / store.BACKUP).read_bytes().splitlines()), 30)


class Redaction(Sandbox):
    def test_capture_holds_no_secret_values(self):
        r = self.wrap("--capture", "--", "sh", "-c", LEAKY)
        self.assertEqual(r.returncode, 0)
        capture = next((self.data / "captures").glob("*.log")).read_text()
        for secret in SECRETS:
            self.assertNotIn(secret, capture)
        self.assertIn("[removed]", capture)
        self.assertIn("host.example", capture)  # the rest of the line is kept
        for secret in SECRETS:
            self.assertNotIn(secret, (self.data / store.RECORDS).read_text())


class Backup(Sandbox):
    def test_the_backup_is_seeded_and_restores_a_lost_record(self):
        self.data.mkdir(parents=True)
        old = {"v": 3, "id": "old:1", "kind": "command", "by": "Command", "start": 1.0, "end": 2.0, "what": ["old run"],
               "breakdown": [], "repo": "unknown", "env": "", "result": "succeeded"}
        (self.data / store.RECORDS).write_text(json.dumps(old) + "\n")
        self.assertEqual(self.wrap("--", "true").returncode, 0)
        backup, _ = store.read_records(self.data / store.BACKUP)
        self.assertEqual(len(backup), 2)  # the old record was copied in first
        (self.data / store.RECORDS).unlink()  # the record file is lost
        collect = subprocess.run(TALLY, env=self.env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(collect.returncode, 0, collect.stderr)
        records, _ = self.records()
        self.assertEqual(set(records), set(backup))
        self.assertEqual(len(store.read_records(self.data / store.BACKUP)[0]), 2)


if __name__ == "__main__":
    unittest.main()
