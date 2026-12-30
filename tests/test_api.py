# tests/test_api.py - Tests for API call rows and credit grants.
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally import api, costs

GRANTS = [{"name": "later", "amount": 10, "expires": "2027-03-01"}, {"name": "sooner", "amount": 1, "expires": "2027-02-01"}]
CALL = dict(at="2027-01-10T12:00:00Z", job="review", step="change", batch="b1", model="claude-sonnet", tier="batch",
            input=10, cached=0, cache_write=0, cache_write_1h=0, output=5, price=0.75, result="ok")


class Api(unittest.TestCase):
    def setUp(self):
        self.log = Path(tempfile.mkdtemp()) / "calls.jsonl"
        lines = [dict(CALL, id="a"), dict(CALL, id="a"), dict(CALL, id="b")]
        self.log.write_text("".join(json.dumps(c) + "\n" for c in lines))

    def test_the_grant_that_expires_first_pays_first(self):
        found = api.calls(self.log)
        left = api.spend(found, GRANTS)
        self.assertEqual([c["grant"] for c in found], ["sooner", "sooner + later"])
        self.assertEqual([(g["name"], round(g["left"], 2)) for g in left], [("sooner", 0), ("later", 9.5)])

    def test_one_row_for_a_batch_step_and_a_repeat_counts_once(self):
        with mock.patch.object(api, "CONFIG", {"grants": GRANTS}):
            (row,) = api.parse(self.log)
        self.assertEqual((row["calls"], row["input"], row["price"], row["grant"]), (2, 20, 1.5, "sooner + later"))
        self.assertEqual(costs.price_of(row), 1.5)

    def test_a_bad_line_is_reported_not_skipped(self):
        self.log.write_text('{"id": "a"}\n')
        with self.assertRaises(ValueError):
            api.calls(self.log)


if __name__ == "__main__":
    unittest.main()
