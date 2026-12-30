# tests/test_outcomes.py - Tests for job kind, "fix followed", and the table by model.
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tally import commits, costs, outcomes, report

DAY = 86400


def job(**more):
    return dict({"id": "agent-a:100", "kind": "subagent", "by": "Claude", "session": "s", "start": 100, "end": 200, "model": "m", "repo": "r", "commits": []}, **more)


def commit(at, sha, subject, *files):
    return (at, sha, subject, frozenset(files))


class Fix(unittest.TestCase):
    built = commit(150, "aaaaaaa", "feat: add", "a.py")

    def followed(self, later, now=30 * DAY, **more):
        return outcomes.fix_followed(job(**more or {"commits": ["aaaaaaa feat: add"]}), [self.built, *later], now, lambda sha: {"aaaaaaa": 1})

    def test_later_fix_on_the_same_file(self):
        self.assertIs(self.followed([commit(DAY, "b", "fix: it", "a.py")]), True)
        self.assertIs(self.followed([commit(DAY, "b", "fix: it", "a.py")], files_edited=["~/x/r/a.py"]), True)

    def test_no_fix_is_false_only_after_the_window(self):
        other = [commit(DAY, "b", "fix: it", "other.py"), commit(9 * DAY, "c", "fix: late", "a.py")]
        self.assertIs(self.followed(other), False)
        self.assertEqual(self.followed(other, now=DAY), "")

    def test_a_fix_to_other_work_in_the_same_file_does_not_count(self):
        later = [self.built, commit(DAY, "b", "fix: it", "a.py")]
        told = lambda now, theirs: outcomes.fixed_by(job(commits=["aaaaaaa feat: add"]), later, now, lambda sha: theirs)
        self.assertEqual([told(30 * DAY, t) for t in ({"ccccccc": 1}, None, {"aaaaaaa": 1}, {"aaaaaaa": 1, "ccccccc": 9})], [False, None, "b", False])

    def test_unknown_stays_blank(self):
        self.assertEqual(outcomes.fix_followed(job(commits=["aaaaaaa x"]), None, 30 * DAY, None), "")
        self.assertEqual(self.followed([], files_edited=["~/x/never-committed.py"]), "")

    def test_rebased_copy_of_own_fix_does_not_count(self):
        built = commit(150, "aaaaaaa", "fix: it", "a.py")
        self.assertIs(outcomes.fix_followed(job(commits=["aaaaaaa fix: it"]), [built, commit(300, "b", "fix: it", "a.py")], 30 * DAY, None), False)


class Repaired(unittest.TestCase):
    def test_a_fix_names_the_commit_whose_line_it_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            git = lambda *a: subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null", *a], check=True, capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            made = []
            for text in ("one\n", "one\ntwo\n", "one\nTWO\n", "one\nTWO\nthree\n"):
                (Path(tmp) / "a.py").write_text(text)
                git("add", ".")
                git("commit", "-qm", text)
                made.append(git("rev-parse", "HEAD")[:7])
            place = Path(tmp) / "mended.json"
            mended = commits.Mended(place)
            self.assertEqual([mended.by(tmp, made[2]), mended.by(tmp, made[3])], [{made[1]: 1}, {}])
            mended.save()
            late = commits.Mended(place, clock=iter([0, 999, 999]).__next__)
            self.assertEqual([late.by(tmp, made[2]), late.by(tmp, made[1])], [{made[1]: 1}, None])


class TwoFiles(unittest.TestCase):
    def test_a_fix_in_two_files_names_the_writers_of_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            git = lambda *a: commits.sh(["git", "-C", tmp, "-c", "user.name=a", "-c", "user.email=a@b.c", "-c", "core.hooksPath=/dev/null", *a]).strip()
            git("init", "-q")
            made = []
            for name, text in (("a.py", "one = 1"), ("b.py", "two = 2"), (None, "")):
                for path in [name] if name else ["a.py", "b.py"]:
                    (Path(tmp) / path).write_text((text or "other = 3") + "\n")
                git("add", "-A")
                git("commit", "-qm", "x")
                made.append(git("rev-parse", "HEAD")[:7])
            mended = commits.Mended()
            self.assertEqual(mended.by(tmp, made[2]), {made[0]: 1, made[1]: 1})
            self.assertEqual((mended.by(tmp, "0" * 40), mended.held["0" * 7]), (commits.UNTOLD, None))


class Shared(unittest.TestCase):
    def test_the_same_commit_in_two_repositories_is_one(self):
        r = job(start=100, end=200, repo="x", subjects=["fix: it"])
        for other, taken in (("aaaaaaa", ["aaaaaaa fix: it"]), ("bbbbbbb", [])):
            index = {"fix: it": [(150, "aaaaaaa", "a"), (150, other, "b")]}
            self.assertEqual(outcomes.with_commits(r, [], lambda: index), taken)
        index["fix: it"].append((151, "aaaaaaa", "b"))  # b holds a second one with the same subject
        self.assertEqual(outcomes.with_commits(r, [], lambda: index), ["aaaaaaa fix: it"])


class Gone(unittest.TestCase):
    def test_a_verdict_stays_when_its_clone_is_gone(self):
        r = job(commits=["aaaaaaa fix: it"], job="fix", outcome=outcomes.FIXED, rule=1, repaired_by=["bbbbbbb"], fix_followed=True)
        with mock.patch.object(commits, "clones", return_value={}):
            self.assertEqual(outcomes.annotate({r["id"]: r}, now=DAY, agents={}), [])


class Joined(unittest.TestCase):
    def test_a_row_written_again_keeps_every_commit(self):
        held = [f"{n:07} x" for n in range(12)]
        self.assertEqual([outcomes.joined(None, held), outcomes.joined(held[:3], held)], [held, held])


class Clones(unittest.TestCase):
    """Two real clones: the job's own repository is r, and it also committed in s."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.paths = {}
        for name in ("r", "s"):
            self.paths[name] = str(self.root / name)
            commits.sh(["git", "init", "-q", self.paths[name]])
        for patch in (mock.patch.object(commits, "clones", return_value=self.paths),
                      mock.patch.object(outcomes, "clones", return_value=self.paths),
                      mock.patch.object(commits, "origin", lambda folder: Path(folder).name)):
            patch.start()
            self.addCleanup(patch.stop)
        commits.holders.cache_clear()
        self.addCleanup(commits.holders.cache_clear)

    def commit(self, repo, at, subject, text):
        path = self.paths[repo]
        (Path(path) / "a.py").write_text(text + "\n")
        git = ["git", "-C", path, "-c", "user.name=a", "-c", "user.email=a@b.c", "-c", "core.hooksPath=/dev/null"]
        commits.sh([*git, "add", "-A"])
        with mock.patch.dict("os.environ", GIT_AUTHOR_DATE=f"@{at} +0000", GIT_COMMITTER_DATE=f"@{at} +0000"):
            commits.sh([*git, "commit", "-qm", subject])
        return commits.sh([*git, "log", "-1", "--format=%h"]).strip()

    def run_twice(self, *rows):
        records = {r["id"]: r for r in rows}
        got = outcomes.annotate(records, now=40 * DAY, agents={}, mended=commits.Mended())
        records.update((r["id"], r) for r in got)
        self.assertEqual(outcomes.annotate(records, now=40 * DAY, agents={}, mended=commits.Mended()), [])
        return records

    def test_a_commit_in_another_clone_is_credited_and_its_fix_traced_there(self):
        t = 1_000_000
        here = self.commit("r", t + 10, "feat: here", "one = 1")
        there = self.commit("s", t + 20, "feat: there", "two = 2")
        fix = self.commit("s", t + 5000, "fix: there", "two = 3")
        mine = job(start=t, end=t + 100, model="claude-sonnet-5-6", subjects=["feat: here", "feat: there"])
        later = job(id="x:1", start=t + 4000, end=t + 6000, model="claude-opus-5-6", subjects=["fix: there"])
        got = self.run_twice(mine, later)
        self.assertEqual((got[mine["id"]]["commits"], got[mine["id"]]["repo"]), ([f"{here} feat: here", f"{there} feat: there"], "r"))
        self.assertEqual((got[mine["id"]]["repaired_by"], got[mine["id"]]["outcome"]), ([fix], outcomes.STRONGER))

    def test_a_job_of_no_known_repository_takes_the_one_that_has_the_subject(self):
        t = 1_000_000
        sha = self.commit("s", t + 20, "feat: there", "two = 2")
        got = self.run_twice(job(start=t, end=t + 100, repo="unknown", subjects=["feat: there"]))["agent-a:100"]
        self.assertEqual((got["commits"], got["repo"], got["fix_followed"]), ([f"{sha} feat: there"], "s", False))

    def test_a_subject_in_two_repositories_or_outside_the_time_is_not_credited(self):
        t = 1_000_000
        self.commit("r", t + 20, "chore: both", "one = 1")
        self.commit("s", t + 30, "chore: both", "two = 2")
        self.commit("s", t + 900, "chore: late", "two = 3")
        got = self.run_twice(job(start=t, end=t + 100, repo="other", subjects=["chore: both", "chore: late"]))["agent-a:100"]
        self.assertEqual((got["commits"], got["repo"]), ([], "other"))


class Trivial(unittest.TestCase):
    def test_comments_count_only_where_they_are_text(self):
        counts = lambda name, *lines: commits.Mended(run=lambda cmd: f"--- a/{name}\n@@ -1,9 +1 @@\n" if "show" in cmd else "\n".join(f"{'a' * 40} {n}) {line}" for n, line in enumerate(lines))).blame("p", "b")
        lines = ("# note", "  // note", "* note", "x = 1", "import os", "}", "#id { top: 0 }")
        self.assertEqual((counts("a.css", *lines), counts("a.md", *lines)), ({"aaaaaaa": 2}, {"aaaaaaa": 5}))


class Untold(unittest.TestCase):
    def test_a_fix_nobody_can_trace_leaves_the_job_blank(self):
        r = job(commits=["aaaaaaa feat: add"])
        later = [commit(150, "aaaaaaa", "feat: add", "a.py"), commit(300, "b", "fix: it", "a.py")]
        fix = outcomes.fixed_by(r, later, 30 * DAY, lambda sha: commits.UNTOLD)
        self.assertEqual((fix, outcomes.fix_followed(r, later, 30 * DAY, lambda sha: commits.UNTOLD)), (commits.UNTOLD, ""))
        self.assertEqual([outcomes.outcome(r, fix, {"aaaaaaa": {"ci": x}}, {}) for x in ("success", "failure")], ["", ""])

    def test_a_job_in_a_subfolder_is_told_from_the_top_of_its_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            git = lambda *a: commits.sh(["git", "-C", tmp, "-c", "user.name=a", "-c", "user.email=a@b.c", "-c", "core.hooksPath=/dev/null", *a]).strip()
            git("init", "-q")
            (Path(tmp) / "web").mkdir()
            for text in ("one = 1", "one = 2"):
                (Path(tmp) / "web/a.py").write_text(text + "\n")
                git("add", "-A")
                git("commit", "-qm", "x")
            with mock.patch.object(commits, "origin", return_value="r"):
                path = commits.clone_of("r", f"{tmp}/web")
            self.assertEqual(commits.Mended().by(path, git("rev-parse", "HEAD")), {git("rev-parse", "HEAD~1")[:7]: 1})


class Told(unittest.TestCase):
    def results(self, *runs):
        rows = []
        for n, (branch, *jobs) in enumerate(runs):
            rows.append(dict(id=f"gh:{n}:1", kind="CI run", repo="r", workflow="w", branch=branch, sha=f"{n}" * 7, session=str(n), attempt=1, start=n, result="failure" if jobs else "success"))
            rows += [dict(id=f"step:gh:{n}{j}", kind="step", session=str(n), attempt=1, component=j, start=n) for j in jobs]
        return [result for _, result in outcomes.told(rows)]

    def test_only_a_new_failure_counts(self):
        self.assertEqual(self.results(("dev",), ("dev", "a"), ("dev", "a"), ("dev", "a", "b"), ("new", "a")), ["success", "failure", outcomes.OLD, "failure", outcomes.OLD])
        self.assertEqual(self.results(("dev", "a")), [outcomes.OLD])  # nothing earlier to compare with


class Carried(unittest.TestCase):
    # a and b are pushed together with b checked; c comes by a merge m that also holds d
    graph = {"aaaaaaa": (10, []), "bbbbbbb": (20, ["aaaaaaa"]), "ccccccc": (30, ["bbbbbbb"]), "ddddddd": (30, ["bbbbbbb"]), "mmmmmmm": (40, ["ccccccc", "ddddddd"])}

    def result(self, first, second, *made):
        checks = {"bbbbbbb": {"ci": first}, "mmmmmmm": {"ci": second}}
        carried = commits.carriers(self.graph, [(25, "bbbbbbb"), (45, "mmmmmmm")])
        return outcomes.outcome(job(commits=[c * 7 + " x" for c in made]), "", checks, {}, carried)

    def test_a_commit_takes_the_result_of_the_first_check_that_holds_it(self):
        self.assertEqual(self.result("success", "failure", "a"), outcomes.FIRST)
        self.assertEqual(self.result("failure", "success", "a", "b"), "")  # it may have failed for something else
        self.assertEqual(self.result("failure", "success", "a", "b", "c", "d"), outcomes.FIXED)  # its own later commits turned it green
        self.assertEqual(self.result("failure", "success", "a", "b", "c"), "")  # that push held other work too
        self.assertEqual(self.result("failure", "success", "c"), outcomes.FIRST)

    def test_a_failure_shared_with_other_work_is_not_put_on_one_job(self):
        self.assertEqual(self.result("success", "failure", "c"), "")


class Annotate(unittest.TestCase):
    def test_job_kind_and_no_second_write(self):
        records = {r["id"]: r for r in [
            job(repo="unknown", files_edited=["x"]),
            job(id="agent-b:100", repo="unknown", session="t"),
            job(id="agent-c:100", repo="unknown", session="u"),
            {"id": "d", "kind": "deploy", "by": "Claude", "session": "s", "start": 120, "end": 130}]}
        changed = outcomes.annotate(records, agents={"agent-b": "Explore", "agent-c": "general-purpose"})
        self.assertEqual([(r["job"], r["fix_followed"]) for r in changed], [("deploy", ""), ("Explore", ""), ("reply", "")])
        records.update((r["id"], r) for r in changed)
        self.assertEqual(outcomes.annotate(records, agents={"agent-b": "Explore"}), [])

    def test_table_leaves_unknown_outcomes_out_of_the_rate(self):
        rows = [job(job="fix", effort="high", output=2000, outcome=o) for o in (outcomes.FIRST, outcomes.FIXED, outcomes.STRONGER, "")]
        last = report.models(rows).split("\n")[-1].split()
        self.assertEqual(last, ["fix", "m", "high", "4", "6m", "40s", "1m", "40s", "8k", "3", "1", "1", "1", "67%"])


class Outcome(unittest.TestCase):
    def run_annotate(self, *others, fix_model="claude-opus-5-6", later=(), **more):
        built = commit(150, "aaaaaaa", "feat: add", "a.py")
        mine = job(model="claude-sonnet-5-6", subjects=["feat: add"], **more)
        records = {r["id"]: r for r in (mine, *others)}
        with mock.patch.object(outcomes, "history", return_value=[built, *later]):
            return next(r for r in outcomes.annotate(records, now=DAY, agents={}, mended=mock.Mock(by=lambda path, sha: {"aaaaaaa": 1})) if r["id"] == mine["id"])

    def test_the_commit_is_found_by_subject_and_its_checks_tell(self):
        ci = lambda n, result: dict(id=f"gh:{n}:1", kind="CI run", by="GitHub Actions", sha="aaaaaaa999", workflow="ci", start=n, end=n, result=result)
        got = self.run_annotate(ci(200, "success"))
        self.assertEqual((got["commits"], got["job"], got["outcome"]), (["aaaaaaa feat: add"], "feature", outcomes.FIRST))
        at = lambda n, result, sha: dict(ci(n, result), sha=sha, session=str(n), branch="dev", repo="r")
        green = at(90, "success", "9999999")
        broken = dict(id="step:gh:7", kind="step", by="GitHub Actions", session="200", component="r / test", start=200, end=201)
        self.assertEqual(self.run_annotate(green, at(200, "failure", "aaaaaaa999"), broken)["outcome"], "")
        self.assertEqual(self.run_annotate(at(200, "failure", "aaaaaaa999"), broken)["outcome"], "")
        self.assertEqual(self.run_annotate(ci(200, "failure"), ci(300, "success"))["outcome"], outcomes.FIRST)  # flaky
        self.assertEqual(self.run_annotate()["outcome"], "")

    def test_a_cloud_thread_takes_the_commits_its_steps_name(self):
        thread = job(id="cloud:X:m", kind="cloud thread", session="X", repo="", job="feature", outcome="")
        step = dict(id="step:1", kind="step", by="Cloud session", start=100, end=200, repo="r", commits=["aaaaaaa feat: add"], cloud="X")
        ci = dict(id="gh:1:1", kind="CI run", by="GitHub Actions", sha="aaaaaaa999", workflow="ci", start=200, end=201, result="success")
        with mock.patch.object(outcomes, "history", return_value=[commit(150, "aaaaaaa", "feat: add", "a.py")]):
            records = {r["id"]: r for r in (thread, step, ci)}
            got = outcomes.annotate(records, now=DAY, agents={})[0]
            self.assertEqual((got["repo"], got["job"], got["outcome"]), ("r", "feature", outcomes.FIRST))
            self.assertEqual(outcomes.annotate({**records, got["id"]: got}, now=DAY, agents={}), [])

    def test_a_fix_by_a_stronger_model_says_so(self):
        fix = commit(5000, "bbbbbbb", "fix: it", "a.py")
        by = lambda model: job(id="x:4000", start=4000, end=6000, model=model, commits=["bbbbbbb fix: it"])
        self.assertEqual(self.run_annotate(by("claude-opus-5-6"), later=[fix])["outcome"], outcomes.STRONGER)
        self.assertEqual(self.run_annotate(by("claude-haiku-5-5"), later=[fix])["outcome"], outcomes.FIXED)
        self.assertEqual(self.run_annotate(by("gpt-6-luna"), later=[fix])["outcome"], outcomes.FIXED)


class Repairs(unittest.TestCase):
    built = commit(150, "aaaaaaa", "feat: add", "a.py")
    later = [built, commit(300, "bbbbbbb", "fix: one", "a.py"), commit(400, "ccccccc", "fix: other work", "a.py"), commit(500, "ddddddd", "fix: two", "a.py"),
             commit(500, "eeeeeee", "fix: two", "a.py")]
    theirs = {"ccccccc": {"9999999": 1}}

    def annotate(self, records, mended=None):
        mended = mended or mock.Mock(by=lambda path, sha: self.theirs.get(sha, {"aaaaaaa": 1}))
        with mock.patch.object(outcomes, "history", return_value=self.later):
            return outcomes.annotate(records, now=DAY, agents={}, mended=mended)

    def test_every_fix_oldest_first_and_written_once(self):
        records = {r["id"]: r for r in [job(commits=["aaaaaaa feat: add"]), job(id="x:450", start=450, end=600, commits=["eeeeeee fix: two"])]}
        got = self.annotate(records)[0]
        self.assertEqual((got["repaired_by"], got["fix_followed"], got["outcome"]), (["bbbbbbb", "eeeeeee"], True, outcomes.FIXED))
        records.update((r["id"], r) for r in self.annotate(records))
        self.assertEqual(self.annotate(records), [])

    def test_a_list_not_yet_whole_is_left_for_later_without_a_second_write(self):
        records = {"agent-a:100": job(commits=["aaaaaaa feat: add"])}
        slow = mock.Mock(by=lambda path, sha: None if sha == "ddddddd" else {"aaaaaaa": 1})
        got = self.annotate(records, slow)[0]
        self.assertEqual((got["outcome"], got["rule"], "repaired_by" in got), (outcomes.FIXED, 0, False))
        self.assertEqual(self.annotate({got["id"]: got}, slow), [])

    def test_a_list_that_no_longer_holds_goes(self):
        old = job(commits=["aaaaaaa feat: add"], repaired_by=["bbbbbbb"])
        got = self.annotate({old["id"]: old}, mock.Mock(by=lambda path, sha: {}))[0]
        self.assertNotIn("repaired_by", got)
        self.assertNotIn("repaired_by", outcomes.merged(old, got))
        self.assertEqual(outcomes.merged(dict(old, subjects=["x"]), got)["rule"], 0)  # read again meanwhile


def done(name, sha, *repaired_by, **more):
    return job(**dict({"id": name, "start": ord(name), "end": ord(name) + 60, "commits": [f"{sha} x"], "output": 1000, "outcome": outcomes.FIRST,
                       "repaired_by": list(repaired_by)}, **more))


class FullCost(unittest.TestCase):
    def output(self, *records):
        return {name: tokens[1] for name, (_, tokens, _) in costs.full_costs(records).items()}

    def test_a_chain_counts_each_job_once(self):
        rows = [done("a", "a1", "b1"), done("b", "b1", "c1"), done("c", "c1")]
        self.assertEqual(self.output(*rows), {"a": 3000, "b": 2000, "c": 1000})
        self.assertEqual(costs.full_costs(rows)["a"][0], (60, 180))
        rows[0]["repaired_by"] = ["b1", "c1"]  # c repaired both a and b: half each, and all of it reaches a once
        self.assertEqual(self.output(*rows), {"a": 3000, "b": 1500, "c": 1000})

    def test_a_cycle_ends_and_a_job_is_not_its_own_fix(self):
        self.assertEqual(self.output(done("a", "a1", "b1", "a1"), done("b", "b1", "a1")), {"a": 2000, "b": 2000})

    def test_a_fixing_job_is_split_between_the_jobs_it_repaired(self):
        self.assertEqual(self.output(done("a", "a1", "c1"), done("b", "b1", "c1"), done("c", "c1", "d1"), done("d", "d1")),
                         {"a": 2000, "b": 2000, "c": 2000, "d": 1000})

    def test_what_cannot_be_known_is_not_zero(self):
        got = self.output(done("a", "a1", "nobody"), done("b", "b1", "c1"), done("c", "c1", output=None), done("d", "d1", "a1"), done("e", "e1", outcome=""))
        self.assertEqual(got, {"a": None, "b": None, "c": None, "d": None})

    def test_price_needs_a_count_of_each_kind_and_one_price(self):
        prices = {"small": [1, 2, 3, 0.1, 10], "small over 100": [2, 4, 6, 0.2, 20]}
        r = dict(model="x-small-1", input=3e6, cache_write=1e6, cache_write_1h=0, cached=1e7, output=1e6, ctx_start=50, ctx_peak=90)
        both = [costs.price_of(dict(r, **more), prices) for more in ({}, {"ctx_start": 101, "ctx_peak": 200}, {"ctx_peak": 200}, {"cache_write_1h": None}, {"model": "big"}, {"cache_write_1h": 1e6}, {"kind": "cloud thread"}, {"kind": "cloud thread", "model": "big", "price": 4.2})]
        self.assertEqual(both, [15, 30, None, None, None, 16, 16, 4.2])

    def test_table_needs_ten_known_outcomes(self):
        rows = [done(chr(65 + n), f"s{n}", job="fix", effort="high") for n in range(10)]
        rows[0]["repaired_by"] = ["nobody"]
        rows += [done("z", "z1", job="docs")]
        table = report.full_cost(rows, costs.full_costs(rows)).split("\n")
        self.assertEqual(table[3].split(), ["fix", "m", "high", "10", "100%", "1m", "00s", "1m", "00s", "1.0k", "1.0k", "10"])
        self.assertEqual(table[4], "Left out, under 10 finished jobs: docs m (1)")


if __name__ == "__main__":
    unittest.main()
