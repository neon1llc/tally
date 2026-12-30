"""tests/test_watch.py - The watcher refreshes when a log changes and leaves slow work to its own process."""
import os
from pathlib import Path
import tempfile
import unittest

from tally.watch import watch


class WatchTest(unittest.TestCase):
    def run_watch(self, rounds, touch=(), cost=0.0, child_done=True, **more):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / ".claude/projects/p/s.jsonl"
            log.parent.mkdir(parents=True)
            log.write_text("{}\n")
            os.utime(log, (1000, 1000))
            now, calls, slow, lately = [0.0], [], [], []

            killed = self.killed = []

            def sleep(seconds):
                now[0] += seconds
                if now[0] in touch:
                    os.utime(log, (1000 + now[0], 1000 + now[0]))

            def refresh():
                calls.append(now[0])
                now[0] += cost

            class Child:
                dead = False

                def kill(self):
                    self.dead = True
                    killed.append(now[0])

                def poll(self):
                    return 0 if child_done or self.dead else None

            def start_slow(recent):
                (lately if recent else slow).append(now[0])
                return Child()

            watch(refresh, start_slow, home=Path(tmp), sleep=sleep, clock=lambda: now[0], rounds=rounds, **more)
            self.lately = lately
            return calls, slow

    def test_a_changed_log_is_read_on_the_next_look(self):
        self.assertEqual(self.run_watch(5, touch={10.0})[0], [0.0, 10.0])

    def test_queue_and_slow_work_run_on_timers(self):
        calls, slow = self.run_watch(181)
        self.assertEqual(calls[:3], [0.0, 60.0, 120.0])
        self.assertEqual(slow, [0.0, 900.0])
        self.assertEqual(self.lately[:3], [0.0, 60.0, 120.0])

    def test_slow_work_still_running_is_not_started_again(self):
        calls, slow = self.run_watch(61, child_done=False)
        self.assertEqual(slow, [0.0])
        self.assertGreater(len(calls), 3)

    def test_stuck_slow_work_is_stopped_and_started_again(self):
        _, slow = self.run_watch(365, child_done=False)
        self.assertEqual((self.killed[0], slow[:2]), (1805.0, [0.0, 1810.0]))

    def test_slow_work_that_gets_on_is_left_alone(self):
        self.assertEqual(self.run_watch(365, child_done=False, quiet=lambda: 5)[1], [0.0])

    def test_a_long_full_pass_does_not_hold_back_the_latest_runs(self):
        self.run_watch(61, child_done=False)
        self.assertEqual(self.lately, [0.0])

    def test_a_very_long_refresh_holds_back_the_next_by_half_a_minute_at_most(self):
        calls, _ = self.run_watch(8, touch={905.0}, cost=900.0)
        self.assertEqual(calls, [0.0, 930.0])

    def test_a_slow_refresh_spaces_out_the_next(self):
        self.assertEqual(len(self.run_watch(4, touch={25.0}, cost=20.0)[0]), 1)


if __name__ == "__main__":
    unittest.main()
