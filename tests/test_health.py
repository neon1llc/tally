"""tests/test_health.py - Checks that a stale or failed refresh is reported, and notifications do not repeat."""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally import health

NOW = 1_800_000_000.0


class Health(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.sent = []
        self.original_notify = health.notify
        health.notify = self.sent.append

    def tearDown(self):
        health.notify = self.original_notify

    def test_no_record_is_unhealthy(self):
        ok, message, _ = health.status(self.folder, NOW)
        self.assertFalse(ok)
        self.assertIn("no saved refresh", message)

    def test_a_long_pass_that_gets_on_is_not_stale(self):
        folder = Path(tempfile.mkdtemp())
        health.write(True, [], "ok", folder=folder, now=NOW - 60, part="quick")
        health.write(True, [], "ok", folder=folder, now=NOW - 3600, part="slow")
        self.assertFalse(health.status(folder, NOW)[0])
        health.advance(folder)
        os.utime(folder / "slow.alive", (NOW - 30, NOW - 30))
        self.assertTrue(health.status(folder, NOW)[0])
        self.assertFalse(health.status(folder, NOW + 5 * 3600)[0])

    def test_a_long_wait_for_the_limit_is_told_without_a_restart(self):
        for part, ago in (("quick", 60), ("slow", 60), ("recent", 5500)):
            health.write(True, [], "ok", folder=self.folder, now=NOW - ago, part=part)
        self.assertEqual(health.status(self.folder, NOW), (False, "Tally has not read the latest GitHub runs for 91 minutes.", False))

    def test_recent_good_refresh_is_healthy(self):
        health.write(True, [], "12/27: 1 deploys", self.folder, NOW - 600)
        ok, message, _ = health.status(self.folder, NOW)
        self.assertTrue(ok)
        self.assertIn("OK", message)

    def test_one_loop_that_stops_is_seen_while_the_other_runs(self):
        for stopped, going, minutes in (("quick", "slow", 16), ("slow", "quick", 46)):
            health.write(True, [], "old", self.folder, NOW - minutes * 60, part=stopped)
            health.write(True, [], "new", self.folder, NOW, part=going)
            ok, message, restartable = health.status(self.folder, NOW)
            self.assertEqual((ok, restartable), (False, True))
            self.assertIn(f"for {minutes} minutes", message)
            health.write(True, [], "back", self.folder, NOW, part=stopped)

    def test_a_short_failure_is_not_reported(self):
        health.write(False, ["GitHub: no network"], "bad", self.folder, NOW - 60)
        self.assertTrue(health.status(self.folder, NOW)[0])

    def test_failed_refresh_names_first_problem_and_keeps_last_good_time(self):
        health.write(True, [], "good", self.folder, NOW - 1800)
        health.write(False, ["GitHub: CalledProcessError: gh auth"], "bad", self.folder, NOW - 960)
        health.write(False, ["GitHub: CalledProcessError: gh auth"], "bad", self.folder, NOW - 60)
        ok, message, restartable = health.status(self.folder, NOW)
        self.assertFalse(ok)
        self.assertFalse(restartable)
        self.assertIn("for 16 minutes", message)
        self.assertIn("GitHub: CalledProcessError", message)
        self.assertEqual(health.read(self.folder)["parts"]["quick"]["good_at"], NOW - 1800)

    def test_unreadable_health_file_is_unhealthy(self):
        health.path_of(self.folder).write_text("{not json")
        ok, *_ = health.status(self.folder, NOW)
        self.assertFalse(ok)

    def test_check_exit_code_and_notification_do_not_repeat(self):
        health.write(False, ["Claude: ValueError: odd log"], "bad", self.folder, NOW - 900)
        health.write(False, ["Claude: ValueError: odd log"], "bad", self.folder, NOW)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(health.check(notify_on_problem=True, folder=self.folder, now=NOW), 1)
            self.assertEqual(health.check(notify_on_problem=True, folder=self.folder, now=NOW + 600), 1)
            health.write(False, ["Claude: ValueError: odd log"], "bad", self.folder, NOW + 6 * 3600)
        self.assertEqual(len(self.sent), 1)
        with redirect_stdout(io.StringIO()):
            health.check(notify_on_problem=True, folder=self.folder, now=NOW + 6 * 3600 + 1)
        self.assertEqual(len(self.sent), 2)

    def test_check_healthy_returns_zero_and_never_notifies(self):
        health.write(True, [], "fine", self.folder, NOW)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(health.check(notify_on_problem=True, folder=self.folder, now=NOW), 0)
        self.assertEqual(self.sent, [])

    def test_a_stopped_refresh_is_restarted_and_reported_only_if_that_fails(self):
        health.write(True, [], "old", self.folder, NOW - 3600)
        original, restarts = health.restart, []
        self.addCleanup(setattr, health, "restart", original)
        with redirect_stdout(io.StringIO()):
            health.restart = lambda: restarts.append(1)
            args = dict(notify_on_problem=True, folder=self.folder, now=NOW, repair=True, wait=lambda s: None)
            self.assertEqual(health.check(**args), 1)
            self.assertEqual((len(restarts), len(self.sent)), (1, 1))
            health.restart = lambda: health.write(True, [], "back", self.folder, NOW)
            self.assertEqual(health.check(**args), 0)
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
