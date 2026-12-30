# tests/test_usage.py - Tests for tokens by thread and model since a moment.
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally.usage import cloud_since, show, usage

H = 3600


def turn(n, model, start, **more):
    return dict({"id": str(n), "kind": "session turn", "thread": "a", "model": model, "effort": "medium", "location": "Mac",
                 "start": start, "end": start + 60, "input": 150, "cache_write": 50, "cached": 1000, "output": 10}, **more)


def total(model, end, output, start=0, **more):
    return dict({"id": f"cloud:s:{model}", "kind": "cloud thread", "thread": "c", "model": model, "location": "Cloud",
                 "start": start, "end": end, "input": 10, "cached": 100, "cache_write": 20, "output": output, "price": output / 100}, **more)


class Usage(unittest.TestCase):
    def test_a_thread_that_changed_model_has_a_line_for_each(self):
        rows = [turn(1, "old", 1 * H), turn(2, "old", 3 * H), turn(3, "new", 4 * H), turn(4, "small", 5 * H, kind="subagent")]
        got = {(m, w): g for _, m, _, w, g in usage({r["id"]: r for r in rows}, {}, 2 * H)}
        self.assertEqual(sorted(got), [("new", "Mac"), ("old", "Mac"), ("small", "helper")])
        self.assertEqual((got["old", "Mac"]["rows"], got["old", "Mac"]["input"], got["old", "Mac"]["output"]), (1, 100, 10))

    def test_a_cloud_thread_counts_only_what_came_after(self):
        copies = [total("old", 1 * H, 500), total("old", 3 * H, 800)]
        used, price, base, note = cloud_since(copies, 2 * H)
        self.assertEqual((used["output"], used["input"], round(price, 2), base), (300, 0, 3.0, 1 * H))
        self.assertIn("since its total of", note)

    def test_a_model_first_used_after_the_moment_counts_whole(self):
        rows = [total("old", 1 * H, 500), total("new", 3 * H, 70)]
        lines = usage({r["id"]: r for r in rows}, {r["id"]: [r] for r in rows}, 2 * H)
        self.assertEqual([(m, g["output"], g["note"]) for _, m, _, _, g in lines], [("new", 70, "no total from before; includes earlier work")])
        self.assertIn("new", show(lines, 2 * H))

    def test_a_model_the_thread_took_up_later_is_measured_from_its_other_totals(self):
        rows = [total("old", 1 * H, 500, session="s"), total("new", 3 * H, 70, session="s")]
        lines = usage({r["id"]: r for r in rows}, {r["id"]: [r] for r in rows}, 2 * H)
        self.assertEqual([(m, g["output"]) for _, m, _, _, g in lines], [("new", 70)])
        self.assertIn("since its total of", lines[0][-1]["note"])

    def test_a_thread_started_after_the_moment_needs_no_note(self):
        self.assertEqual(cloud_since([total("new", 3 * H, 70, start=2.5 * H)], 2 * H)[3], "")


if __name__ == "__main__":
    unittest.main()
