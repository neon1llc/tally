# tests/test_cli.py - Tests for corrections to rows already in the record, and for runs read again.
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally import cli, github, store
from tally.names import short_repos


class Corrections(unittest.TestCase):
    def test_a_deploy_under_an_old_id_goes_only_when_the_new_one_is_there(self):
        rows = {i: {"id": i, "kind": "deploy"} for i in ("deploy:s:1:dev", "deploy:s:1:dev:site", "deploy:s:1:dev#2", "deploy:s:9:dev:site", "deploy:gh:5:1:deploy")}
        self.assertEqual([r["id"] for r in cli.renamed(rows)], ["deploy:s:1:dev:site"])

    def test_a_repository_has_one_name(self):
        self.assertEqual(short_repos([{"repo": "org/site"}, {"repo": "site"}, {}]), [{"repo": "site"}])

    def test_a_row_another_process_is_writing_is_not_put_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            a, b, c = ({"id": i, "start": 1, "end": 2} for i in "abc")
            store.append_to(out / store.BACKUP, [a, b, c])
            store.append_to(out / store.RECORDS, [a])
            records = store.read_records(out / store.RECORDS)[0]
            with mock.patch("tally.store.OUT", out), mock.patch("time.sleep", lambda _: store.append_to(out / store.RECORDS, [b])):
                self.assertEqual(store.restore_lost(records), 1)
            self.assertEqual(sorted(records), ["a", "b", "c"])
            self.assertEqual(len((out / store.RECORDS).read_text().splitlines()), 3)


class Latest(unittest.TestCase):
    def test_only_added_lines_are_read_and_a_new_file_starts_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.jsonl"
            self.assertEqual(store.latest_records(path), ({}, 0))
            path.write_text('{"id": "a", "n": 1}\nnot json\n{"id": "b"}\n{"id": "c"')
            got, bad = store.latest_records(path)
            self.assertEqual((sorted(got), bad), (["a", "b"], 1))
            got.clear()  # the caller's copy
            with path.open("a") as f:
                f.write('}\n{"id": "a", "n": 2}\n')
            self.assertEqual(store.latest_records(path), store.read_records(path))
            path.write_text('{"id": "z"}\n')
            self.assertEqual(list(store.latest_records(path)[0]), ["z"])


class ReadAgain(unittest.TestCase):
    def test_runs_of_a_workflow_named_later_are_read_again_once(self):
        run = {"id": 5, "run_attempt": 1, "conclusion": "success", "path": ".github/workflows/release.yml"}
        for records, added, want in (({}, (), 1), ({"gh:5:1": {}}, (), 0), ({"gh:5:1": {}}, {"r|release.yml"}, 1),
                                     ({"gh:5:1": {}, "deploy:gh:5:1:tag": {}}, {"r|release.yml"}, 0), ({"gh:5:1": {}}, {"r|other.yml"}, 0)):
            runs = []
            github.pick("r", [run], records, runs, [], added)
            self.assertEqual(len(runs), want)


    def test_added_jobs_are_marked_done_one_repository_at_a_time(self):
        asked = []

        def cut_off_at_b(since, records, save, added, only):
            asked.append((only, sorted(added)))
            return only != "b" or len(asked) > 2

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cli, "OUT", Path(tmp)), mock.patch.object(cli, "github", cut_off_at_b), \
                mock.patch.object(cli, "DEPLOY_JOBS", {"a|x.yml|one": "dev", "a|y.yml|two": "dev", "b|z.yml|three": "prod"}):
            mine = {"jobs": ["a|x.yml|one"]}
            for _ in range(3):
                cli.read_added(mine, {}, None)
        self.assertEqual(asked, [("a", ["a|y.yml"]), ("b", ["b|z.yml"]), ("b", ["b|z.yml"])])



class Limit(unittest.TestCase):
    def test_an_answer_that_did_not_change_is_read_from_the_copy(self):
        asked = []

        def gh(args):
            asked.append(args)
            if "-H" in args:
                raise subprocess.CalledProcessError(1, args, output="HTTP/2.0 304 Not Modified\nX-Ratelimit-Remaining: 7\n\n")
            return 'HTTP/2.0 200 OK\nEtag: W/"x"\n\n{"n": 1}'

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(store, "OUT", Path(tmp)):
            self.assertEqual([store.unchanged_or_new("a/b", gh) for _ in range(2)], [{"n": 1}] * 2)
            self.assertEqual(store.limit["remaining"], 7)
            self.assertEqual(asked[1][-1], 'If-None-Match: W/"x"')

            def down(args):
                raise subprocess.CalledProcessError(1, args, output="HTTP/2.0 502 Bad Gateway\n\n")
            self.assertRaises(subprocess.CalledProcessError, store.unchanged_or_new, "a/b", down)

    def test_a_used_up_limit_is_a_wait_and_not_a_failure(self):
        def refused(remaining):
            def gh(args):
                raise subprocess.CalledProcessError(1, args, output=f"HTTP/2.0 403 Forbidden\nX-Ratelimit-Limit: 5000\nX-Ratelimit-Remaining: {remaining}\n\n{{}}")
            return gh

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(store, "OUT", Path(tmp)):
            with mock.patch.object(github, "unchanged_or_new", lambda path: store.unchanged_or_new(path, refused(0))):
                self.assertTrue(github.low())
            with mock.patch.object(github, "unchanged_or_new", lambda path: store.unchanged_or_new(path, refused(9))):
                self.assertRaises(subprocess.CalledProcessError, github.low)

    def test_a_run_without_jobs_is_asked_for_once(self):
        run = {"id": 5, "run_attempt": 1, "run_started_at": "2026-12-28T10:00:00Z", "name": "ci", "head_branch": "dev", "conclusion": "cancelled", "path": "x/ci.yml"}
        new, runs = [], []
        github.add_run("r", run, [], new, {}, set())
        github.pick("r", [run], {r["id"]: r for r in new}, runs, [])
        self.assertEqual((runs, store.count_once(new)), ([], []))

    def test_half_the_limit_is_left_for_other_work(self):
        for left, wait in ((2600, False), (2400, True)):
            head = f"HTTP/2.0 200 OK\nX-Ratelimit-Limit: 5000\nX-Ratelimit-Remaining: {left}\n"
            with mock.patch.object(github, "unchanged_or_new", lambda path: store.note_limit(head)):
                self.assertIs(github.low(), wait)


if __name__ == "__main__":
    unittest.main()
