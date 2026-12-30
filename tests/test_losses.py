# tests/test_losses.py - Tests for the time lost to failed and redone work, and the quiet gaps.
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally.losses import losses, show, summed

M = 60


def row(n, thread, start, end, **more):
    return dict({"id": str(n), "kind": "session turn", "by": "Claude", "thread": thread, "start": start * M, "end": end * M, "result": "", "commits": []}, **more)


class Losses(unittest.TestCase):
    rows = [row(1, "a", 0, 10), row(2, "a", 5, 10, kind="step", result="failed", reason="no key"),
            row(3, "a", 40, 50, commits=["x fix: it"]), row(4, "b", 0, 20, commits=["x fix: it", "y feat: more"]),
            row(5, "b", 0, 30, kind="CI run", by="GitHub Actions", result="failure"), row(6, "b", 0, 30, void=True)]

    def test_time_counts_once_in_a_thread(self):
        got = losses(self.rows, 0, 60 * M)
        self.assertEqual([summed(got[k]) / M for k in ("work", "failed", "fixed", "partly")], [40, 5, 10, 20])
        self.assertIn("38% to 88%", show(got, 0, 60 * M))

    def test_a_gap_is_told_apart_from_a_hold(self):
        gap = losses(self.rows, 0, 60 * M, [(20 * M, 30 * M)])["gaps"]
        self.assertEqual([(g[0] / M, g[1] / M, g[4]) for g in gap], [(20, 10, "a")])

    def test_sessions_without_a_name_stay_apart(self):
        got = losses([row(1, "", 0, 5, session="s1"), row(2, "", 50, 55, session="s2")], 0, 60 * M)
        self.assertEqual((sorted(got["work"]), got["gaps"]), (["unnamed s1", "unnamed s2"], []))

    def test_a_renamed_thread_is_one_thread(self):
        got = losses([row(1, "old", 0, 5, kind="step", cloud="c1"), row(2, "new", 6, 10, kind="step", cloud="c1"), row(3, "new", 0, 5)], 0, 60 * M)
        self.assertEqual((sorted(got["work"]), summed(got["work"]) / M), (["new"], 9))

    def test_a_step_that_made_a_fix_is_only_in_the_higher_figure(self):
        got = losses([row(1, "a", 0, 5, kind="step", commits=["x fix: it"])], 0, 60 * M)
        self.assertEqual((summed(got["fixed"]), summed(got["partly"]) / M), (0, 5))

    def test_only_the_part_inside_the_window_counts(self):
        self.assertEqual(summed(losses(self.rows, 45 * M, 60 * M)["work"]) / M, 5)


if __name__ == "__main__":
    unittest.main()
