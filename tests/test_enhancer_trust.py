"""Tests for measuring the real Judge against a labelled set (enhancer/trust.py
and enhancer/measure.py). No model call: the scoring is pure, and the
measure runs with a scripted Judge over an invented labelled set in a
temporary private store. The trust gate itself is tested at the Pass seam, in
tests/test_enhancer_pass.py.

Every Candidate, session and message here is invented.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

from enhancer import judge as judges  # noqa: E402
from enhancer import measure as cli  # noqa: E402
from enhancer import trust  # noqa: E402
from test_enhancer_pass import (CORRECTION_MESSAGE, NOW, WAIT_BLOCK,  # noqa: E402
                                blocked_session, corrected_session)


def labelled_candidate(event, label, n=1):
    return {"signal": "hook block", "session": ["vps", "s-%d" % n], "position": n,
            "grouping_key": "Bash: blocked", "before": "Running it.", "event": event,
            "after": "", "label": label}


REAL = judges.Verdict("real", "A mistake.", "made a mistake", "cross-repo", False)
NONE = judges.Verdict("none", "Not a mistake.", "", "cross-repo", False)


class ScoringTests(unittest.TestCase):
    """trust.score: one run's verdicts against the labels, with no model call."""

    def labelled(self, labels, marks=((3,),)):
        return trust.LabelledSet(
            [labelled_candidate("event %d" % i, label, i) for i, label in enumerate(labels)],
            [trust.LabelledSession("one", None, [set(m) for m in marks])])

    def test_real_precision_is_the_share_of_real_verdicts_labelled_real(self):
        labelled = self.labelled(["real", "real", "real", "none", "harness"])
        score = trust.score(labelled, ["real", "real", "real", "real", "none"], {"one": {3}})
        self.assertEqual(score.real_precision, 0.75)
        self.assertEqual((score.called_real, score.called_real_right), (4, 3))

    def test_no_real_verdict_scores_nothing_on_precision(self):
        score = trust.score(self.labelled(["real", "none"]), ["none", "none"], {"one": {3}})
        self.assertEqual(score.real_precision, 0.0)

    def test_a_failed_judge_call_is_not_a_real_verdict(self):
        score = trust.score(self.labelled(["none", "real"]), [None, "real"], {"one": {3}})
        self.assertEqual(score.real_precision, 1.0)
        self.assertEqual(score.failed_calls, 1)

    def test_a_marked_mistake_is_found_when_a_real_verdict_falls_on_one_of_its_positions(self):
        labelled = self.labelled(["real"], marks=((3, 4), (9,), (12,)))
        score = trust.score(labelled, ["real"], {"one": {4, 12, 20}})
        self.assertEqual((score.marked, score.found), (3, 2))
        self.assertAlmostEqual(score.mistakes_found, 2 / 3)

    def test_worst_score_is_kept_for_each_bar_on_its_own(self):
        runs = [trust.Score(0.9, 0.5, 10, 9, 4, 2, 0), trust.Score(0.7, 0.75, 10, 7, 4, 3, 1),
                trust.Score(0.8, 1.0, 10, 8, 4, 4, 0)]
        self.assertEqual(trust.worst(runs), (0.7, 0.5))

    def test_the_bars_are_seventy_percent_and_half_and_both_are_required(self):
        self.assertEqual((trust.REAL_PRECISION_BAR, trust.MISTAKES_FOUND_BAR), (0.70, 0.50))
        self.assertEqual(trust.under_bars(0.70, 0.50), [])
        self.assertEqual(len(trust.under_bars(0.69, 0.50)), 1)
        self.assertEqual(len(trust.under_bars(0.70, 0.49)), 1)
        self.assertEqual(len(trust.under_bars(0.0, 0.0)), 2)


class GateTests(unittest.TestCase):
    """trust.refusal: why a Pass may not trust the Judge, or None."""

    def setUp(self):
        self.store = tempfile.mkdtemp(prefix="enhancer-test-")
        self.addCleanup(shutil.rmtree, self.store)

    def write(self, **fields):
        result = dict(format=trust.FORMAT, model=judges.JUDGE_MODEL, effort=judges.JUDGE_EFFORT,
                      real_precision=0.8, mistakes_found=0.6)
        result.update(fields)
        with open(os.path.join(self.store, trust.RESULT_FILE), "w") as f:
            json.dump(result, f)

    def refusal(self):
        return trust.refusal(self.store, judges.JUDGE_MODEL, judges.JUDGE_EFFORT)

    def test_a_passing_result_made_with_the_pinned_model_and_effort_is_trusted(self):
        self.write()
        self.assertIsNone(self.refusal())

    def test_no_result_is_refused(self):
        self.assertIn("no Judge result", self.refusal())

    def test_an_unreadable_or_foreign_result_is_refused(self):
        with open(os.path.join(self.store, trust.RESULT_FILE), "w") as f:
            f.write("not json")
        self.assertIn("could not be read", self.refusal())
        self.write(format="something else")
        self.assertIn("could not be read", self.refusal())
        self.write(real_precision="high")
        self.assertIn("could not be read", self.refusal())

    def test_a_result_from_another_model_or_effort_is_refused(self):
        self.write(model="another-model")
        self.assertIn("another-model", self.refusal())
        self.write(effort="low")
        self.assertIn("effort low", self.refusal())

    def test_a_score_under_either_bar_is_refused_with_both_named(self):
        self.write(real_precision=0.5)
        self.assertIn("real verdicts", self.refusal())
        self.write(mistakes_found=0.25)
        self.assertIn("marked mistakes", self.refusal())
        self.write(real_precision=0.5, mistakes_found=0.25)
        reason = self.refusal()
        self.assertIn("real verdicts", reason)
        self.assertIn("marked mistakes", reason)


class VaryingJudge:
    """Calls a wait block real; calls a correction real only on its first run,
    so the measure's later runs score worse on finding marked mistakes; and
    calls a block that names a decoy real on its second run only, so that run
    scores worse on real verdicts."""

    def __init__(self, fail_on=None):
        self.calls = 0
        self.run = 0
        self.seen = set()
        self.fail_on = fail_on

    def judge(self, candidate, known):
        self.calls += 1
        key = (candidate.session, candidate.position, candidate.event)
        if key in self.seen:
            self.seen.clear()
            self.run += 1
        self.seen.add(key)
        if self.fail_on and self.fail_on in candidate.event:
            raise judges.JudgeError("scripted failure")
        if "Blocked: sleep" in candidate.event:
            return REAL
        if "not what I asked" in candidate.event and self.run == 0:
            return REAL
        if "decoy" in candidate.event and self.run == 1:
            return REAL
        return NONE

    def match(self, lesson, rules):
        raise AssertionError("the measure never matches")

    def draft(self, lesson, covering, earlier_rung, need_removal=False):
        raise AssertionError("the measure never drafts")


class MeasureTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="enhancer-test-")
        self.addCleanup(shutil.rmtree, self.root)
        self.store = os.path.join(self.root, "store")
        self.folder = os.path.join(self.store, trust.LABELLED_FOLDER)

    def write_set(self, candidates=None, sessions=None):
        """An invented labelled set: two labelled Candidates (one real wait
        block, one decoy not a mistake) and two fully read sessions, one
        with its wait block marked and one with its correction marked."""
        os.makedirs(os.path.join(self.folder, "sessions"), exist_ok=True)
        for name, records in (("waited", blocked_session()), ("corrected", corrected_session())):
            with open(os.path.join(self.folder, "sessions", name + ".jsonl"), "w") as f:
                f.write("".join(json.dumps(r) + "\n" for r in records))
        if candidates is None:
            candidates = [labelled_candidate(WAIT_BLOCK, "real", 1),
                          labelled_candidate("Blocked: decoy step", "none", 2)]
        if sessions is None:
            # Line 3 of each invented session is its block or its correction.
            sessions = [{"transcript": "waited.jsonl", "mistakes": [{"positions": [3]}]},
                        {"transcript": "corrected.jsonl", "mistakes": [{"positions": [3]}]}]
        with open(os.path.join(self.folder, trust.SET_FILE), "w") as f:
            json.dump({"candidates": candidates, "sessions": sessions}, f)

    def result(self):
        with open(os.path.join(self.store, trust.RESULT_FILE)) as f:
            return json.load(f)


class MeasureTests(MeasureTestCase):
    def test_three_full_runs_keep_the_worst_score_for_each_bar(self):
        self.write_set()
        judge = VaryingJudge()
        result = trust.measure(self.store, judge, "model-a", "effort-b", NOW)
        # Each run judges both labelled Candidates and both sessions' one Candidate each.
        self.assertEqual(judge.calls, 3 * 4)
        self.assertEqual(result, self.result())
        self.assertEqual((result["model"], result["effort"], result["runs"]),
                         ("model-a", "effort-b", 3))
        self.assertEqual([r["real_precision"] for r in result["per_run"]], [1.0, 0.5, 1.0])
        self.assertEqual([r["mistakes_found"] for r in result["per_run"]], [1.0, 0.5, 0.5])
        self.assertEqual((result["real_precision"], result["mistakes_found"]), (0.5, 0.5))
        self.assertEqual(result["labelled_set"], {"candidates": 2, "sessions": 2, "marked": 2})
        self.assertEqual(result["measured_at"], NOW.isoformat())
        self.assertEqual(result["format"], trust.FORMAT)

    def test_the_result_holds_no_labelled_text(self):
        self.write_set()
        trust.measure(self.store, VaryingJudge(), "model-a", "effort-b", NOW)
        with open(os.path.join(self.store, trust.RESULT_FILE)) as f:
            text = f.read()
        for excerpt in (WAIT_BLOCK, CORRECTION_MESSAGE, "decoy", "waited", "/srv/work"):
            self.assertNotIn(excerpt, text)

    def test_a_failed_judge_call_counts_against_the_judge(self):
        self.write_set()
        result = trust.measure(self.store, VaryingJudge(fail_on="Blocked: sleep"), "m", "e", NOW)
        self.assertEqual(result["per_run"][0]["failed_calls"], 2)
        self.assertEqual(result["per_run"][0]["mistakes_found"], 0.5)

    def test_a_missing_or_malformed_labelled_set_fails_and_writes_nothing(self):
        for setup, needle in ((lambda: None, "labelled set"),
                              (lambda: self.write_set(candidates=[]), "no labelled Candidates"),
                              (lambda: self.write_set(sessions=[]), "no marked mistakes"),
                              (lambda: self.write_set(candidates=[dict(
                                  labelled_candidate("x", "maybe"))]), "label"),
                              (lambda: self.write_set(sessions=[
                                  {"transcript": "../escape.jsonl", "mistakes": [
                                      {"positions": [1]}]}]), "transcript"),
                              (lambda: self.write_set(sessions=[
                                  {"transcript": "gone.jsonl", "mistakes": [
                                      {"positions": [1]}]}]), "transcript")):
            with self.subTest(needle=needle):
                shutil.rmtree(self.store, ignore_errors=True)
                setup()
                with self.assertRaises(trust.MeasureFailed) as caught:
                    trust.measure(self.store, VaryingJudge(), "m", "e", NOW)
                self.assertIn(needle, str(caught.exception))
                self.assertFalse(os.path.exists(os.path.join(self.store, trust.RESULT_FILE)))

    def test_an_unexpected_judge_error_fails_the_measure_and_keeps_the_old_result(self):
        self.write_set()
        trust.measure(self.store, VaryingJudge(), "m", "e", NOW)
        before = self.result()

        class Broken(VaryingJudge):
            def judge(self, candidate, known):
                raise RuntimeError("boom")

        with self.assertRaises(trust.MeasureFailed):
            trust.measure(self.store, Broken(), "m", "e", NOW)
        self.assertEqual(self.result(), before)


class CommandLineTests(MeasureTestCase):
    def quiet_main(self, argv, judge=None):
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            return cli.main(argv, now=NOW, judge=judge)

    def test_the_measure_writes_the_pinned_model_and_effort(self):
        self.write_set()
        self.assertEqual(self.quiet_main(["--store", self.store], judge=VaryingJudge()), 0)
        result = self.result()
        self.assertEqual((result["model"], result["effort"]),
                         (judges.JUDGE_MODEL, judges.JUDGE_EFFORT))

    def test_the_store_must_be_outside_the_repository(self):
        self.assertEqual(self.quiet_main(["--store", os.path.join(REPO, "private")]), 2)
        self.assertFalse(os.path.exists(os.path.join(REPO, "private")))

    def test_a_failed_measure_exits_one(self):
        self.assertEqual(self.quiet_main(["--store", self.store], judge=VaryingJudge()), 1)


if __name__ == "__main__":
    unittest.main()
