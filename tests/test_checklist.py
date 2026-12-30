# tests/test_checklist.py - Tests for step rows read from checklist updates.
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally.checklist import Checklist


class Steps(unittest.TestCase):
    def test_a_ticked_line_becomes_one_row_from_when_it_began(self):
        c = Checklist()
        self.assertEqual(list(c.update("Release\n\n✱ Build\n○ Ship", 10, 5)), [])
        first = list(c.update("Release\n\n✓ Build (1:40 AM)\n✱ Ship", 30, 5))
        second = list(c.update("Release\n\n✓ Build (1:40 AM)\n✓ Ship", 45, 5))
        self.assertEqual([(r["start"], r["end"]) for r in first + second], [(10, 30), (30, 45)])

    def test_a_bold_line_is_ticked_at_once(self):
        rows = list(Checklist().update("Release\n\n**\u2713 Build**\n\u25cb Ship", 30, 5))
        self.assertEqual([r["what"] for r in rows], [["Build"]])

    def test_a_reworded_line_or_new_title_does_not_repeat_a_step(self):
        c = Checklist()
        list(c.update("Release\n\n✓ Build\n✱ Ship", 10, 5))
        self.assertEqual(list(c.update("Release\n\n✓ Build and sign\n✱ Ship", 20, 5)), [])
        rows = list(c.update("Release, day two\n\n✓ Build and sign\n✓ Ship", 30, 5))
        self.assertEqual([(r["what"], r["start"]) for r in rows], [(["Ship"], 10)])

    def test_a_different_step_in_an_old_place_is_its_own_row(self):
        c = Checklist()
        list(c.update("Release\n\n✓ Build\n✱ Ship", 10, 5))
        rows = list(c.update("Release\n\n✓ Write the notes\n✓ Ship to dev", 20, 5))
        self.assertEqual([(r["what"], r["start"]) for r in rows], [(["Write the notes"], 10), (["Ship to dev"], 10)])

    def test_a_reworded_line_is_found_after_the_list_grew(self):
        c = Checklist()
        list(c.update("Release\n\n✱ Build the site", 10, 5))
        rows = list(c.update("Release\n\n○ Read the brief\n✓ Build the site and sign it", 30, 5))
        self.assertEqual([(r["what"], r["start"]) for r in rows], [(["Build the site and sign it"], 10)])

    def test_lines_ticked_together_share_the_time_and_say_so(self):
        rows = list(Checklist().update("Release\n\n✓ Build\n✓ Ship", 30, 5))
        self.assertEqual([(r["start"], r["end"], r["together"]) for r in rows], [(5, 30, 2)] * 2)


if __name__ == "__main__":
    unittest.main()
