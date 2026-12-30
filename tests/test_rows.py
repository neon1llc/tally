# tests/test_rows.py - Tests for added and queued rows, failure reasons, and the Steps sheet.
import base64
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally import github, rows, sheets, store

ROW = dict(id="step:a:1", start=100, end=160, thread="release", what=["build"], result="failed", reason="token=abc123def", where="https://x/runs/1")


class Token(unittest.TestCase):
    def test_only_the_organization_reads_use_the_token_file(self):
        with tempfile.NamedTemporaryFile("w") as f, mock.patch.object(store, "ORG_NAME", "acme"), \
                mock.patch.object(store, "TOKEN_FILE", f.name):
            f.write("t0k\n"), f.flush()
            self.assertEqual(store.token_env(["gh", "api", "-i", "repos/acme/a/actions/runs"])["GH_TOKEN"], "t0k")
            self.assertIsNone(store.token_env(["gh", "api", "repos/other/a/git/trees/main"]))
            self.assertIsNone(store.token_env(["git", "log", "repos/acme/a"]))


class Rows(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(m, "OUT", self.out) for m in (store, rows, sheets)]
        self.patches.append(mock.patch.object(sheets, "session_costs", return_value=[]))
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_add_stores_the_row_and_writes_the_steps_sheet(self):
        with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(rows.add([json.dumps(ROW)]), 0)
            self.assertEqual(rows.add(["not json", json.dumps({"id": "x"})]), 1)
        stored = store.read_records(self.out / store.RECORDS)[0]
        self.assertEqual(list(stored), ["step:a:1"])
        sheet = zipfile.ZipFile(self.out / "Timing.xlsx").read("xl/worksheets/sheet1.xml").decode()
        self.assertIn("https://x/runs/1", sheet)

    def test_queue_adds_only_rows_not_yet_recorded(self):
        def fake(args, cwd=None):
            if "trees" in args[2]:
                return json.dumps({"tree": [{"type": "blob", "path": "rows/step-a-1.json", "sha": "1"}, {"type": "blob", "path": "rows/step-b.json", "sha": sha}]})
            self.assertTrue(args[2].endswith("/" + sha))
            return json.dumps({"content": base64.b64encode(json.dumps(dict(ROW, id="step:b", v=4)).encode()).decode()})

        got, sha = [], "2"
        (self.out / "queue.json").write_text(json.dumps({"step-a-1.json": "1"}))
        with mock.patch.object(rows, "QUEUE", {"repo": "o/r"}), mock.patch.object(rows, "sh", fake), \
                mock.patch.object(rows, "unchanged_or_new", lambda path: json.loads(fake(["gh", "api", path]))):
            rows.pull({}, got.extend)
            rows.pull({}, got.extend)
            self.assertEqual([r["id"] for r in got], ["step:b"])
            sha = "3"  # written again
            rows.pull({}, got.extend)
        self.assertEqual([r["id"] for r in got], ["step:b", "step:b"])


class Link(unittest.TestCase):
    def test_a_cloud_row_gets_its_link_here(self):
        with mock.patch.object(rows, "SESSION_URL", "https://x/"):
            self.assertEqual(rows.tidy(dict(ROW, cloud="A"))["link"], "https://x/A")
            self.assertNotIn("link", rows.tidy(ROW))


class Failures(unittest.TestCase):
    def test_reason_prefers_the_failing_lines(self):
        log = "2026-01-02T00:00:00Z ok one\n2026-01-02T00:00:01Z FAIL [gpu] back never reached\n2026-01-02T00:00:02Z ##[error]Process completed with exit code 1.\n"
        self.assertEqual(github.reason_of(log), "FAIL [gpu] back never reached")
        self.assertEqual(github.reason_of("Z make content\nknowledge: a name is missing\nmake: *** [knowledge] Error 1"), "Z make content | knowledge: a name is missing")

    def test_a_later_green_run_of_the_same_commit_marks_a_flaky_job(self):
        row = dict(repo="r", workflow="w", branch="dev", start=1, sha="abc")
        run = dict(repo="r", workflow="w", branch="dev", start=2, result="success", sha="abc")
        self.assertTrue(sheets.followed(row, sheets.green([dict(run, kind="CI run")])).startswith("flaky"))
        self.assertEqual(sheets.followed(row, {}), "no green run yet")


if __name__ == "__main__":
    unittest.main()
