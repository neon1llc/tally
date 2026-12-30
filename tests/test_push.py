"""tests/test_push.py - New rows are copied to the web table once, and in order."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tally.push import push

TARGET = {"table": "t"}


class PushTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.sent = []

    def add(self, *rows):
        with (self.folder / "records.jsonl").open("a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))

    def run_cli(self, args):
        self.sent += [p["PutRequest"]["Item"] if "PutRequest" in p else p for p in json.loads(args[-1])["t"]]
        return "{}"

    def push(self, run=None):
        return push(TARGET, self.folder, run or self.run_cli, now=lambda: 100 * 86400)

    def test_sends_recent_rows_once_with_only_page_fields(self):
        day = 86400
        self.add({"id": "old", "start": day, "end": day}, {"id": "a", "start": 99 * day, "end": 99 * day, "files": ["x"]},
                 {"id": "a", "start": 99 * day, "end": 99 * day, "result": "passed"})
        self.assertIsNone(self.push())
        self.assertEqual([i["sk"]["S"] for i in self.sent], ["1970-04-10T00:00:00Z#a"])
        self.assertEqual(self.sent[0]["result"], {"S": "passed"})
        self.assertNotIn("files", self.sent[0])
        self.assertIsNone(self.push())
        self.assertEqual(len(self.sent), 1)

    def test_a_void_or_moved_row_is_removed_from_the_table(self):
        day = 86400
        self.add({"id": "a", "start": 98 * day, "end": 98 * day, "was": 99 * day}, {"id": "b", "start": 99 * day, "end": 99 * day, "void": True})
        self.assertIsNone(self.push())
        gone = [i["DeleteRequest"]["Key"]["sk"]["S"] for i in self.sent if "DeleteRequest" in i]
        self.assertEqual(gone, ["1970-04-10T00:00:00Z#a", "1970-04-10T00:00:00Z#b"])
        self.assertEqual(len(self.sent), 3)

    def test_a_large_copy_is_left_to_the_slow_process(self):
        self.add(*({"id": str(n), "start": 99 * 86400, "end": 99 * 86400} for n in range(5)))
        self.assertIsNone(push(TARGET, self.folder, self.run_cli, now=lambda: 100 * 86400, most=4))
        self.assertEqual(self.sent, [])

    def test_a_copy_cut_off_goes_on_from_there(self):
        self.add(*({"id": str(n), "start": 99 * 86400, "end": 99 * 86400} for n in range(4)))
        calls = []

        def cut_off(args):
            calls.append(args)
            if len(calls) == 3:
                raise subprocess.TimeoutExpired("aws", 1)
            return self.run_cli(args)

        with mock.patch("tally.push.CHUNK", 1):  # one row a time
            self.assertEqual(self.push(cut_off), "push: timed out")
            self.assertEqual(len(self.sent), 2)
            self.add({"id": "old", "start": 86400, "end": 86400})
            self.assertIsNone(self.push())
        self.assertEqual([i["sk"]["S"][-1] for i in self.sent], ["0", "1", "2", "3"])

    def test_a_failure_keeps_the_place_and_hides_the_rows(self):
        self.add({"id": "a", "start": 99 * 86400, "end": 99 * 86400})

        def refuse(args):
            raise subprocess.CalledProcessError(1, args, stderr="AccessDenied")

        self.assertEqual(self.push(refuse), "push: AccessDenied")
        self.assertIsNone(self.push())
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
