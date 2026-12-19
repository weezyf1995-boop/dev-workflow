"""Tests for the Enhancer, driven through the Pass seam.

Each test writes invented sessions in the raw transcript shape to a temporary
folder, then runs a whole Pass over them with the real VPS Session source, a
scripted Judge, a stand-in Tracker, a fixed clock and a private store in a
temporary folder. It asserts on what a user would see: the issue text, the
Evidence written and the Lesson ledger afterwards. No model call, no network.

Every session, command and message here is invented.
"""
import datetime
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from enhancer import judge as judges  # noqa: E402
from enhancer import passes  # noqa: E402
from enhancer import sessions  # noqa: E402

NOW = datetime.datetime(2026, 3, 9, 12, 0, tzinfo=datetime.timezone.utc)
WAIT_BLOCK = ("<tool_use_error>Blocked: sleep 45 followed by: cat build.log. To wait for a "
              "condition, poll with an until-loop instead.</tool_use_error>")
TIMEOUT_BLOCK = "PreToolUse hook did not respond before its timeout"
WAIT_SIGNATURE = "slept then polled in the shell"


# Raw transcript records, in the shape the CLI writes them.

def stamp(minute):
    return (NOW - datetime.timedelta(days=2) + datetime.timedelta(minutes=minute)) \
        .strftime("%Y-%m-%dT%H:%M:%S.000Z")


def human(text, minute, cwd):
    return {"type": "user", "cwd": cwd, "timestamp": stamp(minute), "origin": {"kind": "human"},
            "message": {"role": "user", "content": text}}


def assistant(text, minute, cwd, command=None, call_id=None, tool="Bash"):
    content = [{"type": "text", "text": text}]
    if command:
        content.append({"type": "tool_use", "id": call_id, "name": tool,
                        "input": {"command": command}})
    return {"type": "assistant", "cwd": cwd, "timestamp": stamp(minute),
            "message": {"role": "assistant", "content": content}}


def tool_result(call_id, text, minute, cwd, is_error=True):
    return {"type": "user", "cwd": cwd, "timestamp": stamp(minute),
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call_id, "content": text,
                 "is_error": is_error}]}}


def blocked_session(cwd="/srv/work/alpha", reason=WAIT_BLOCK, start=0, follow_up="carry on",
                    tool="Bash"):
    """A session where the agent's shell call is blocked by a hook."""
    return [human("please build the thing and tell me when it is done", start, cwd),
            assistant("Starting the build, then waiting for it.", start + 1, cwd,
                      command="make all & sleep 45 && cat build.log", call_id="call-1",
                      tool=tool),
            tool_result("call-1", reason, start + 2, cwd),
            assistant("The wait was blocked; I will poll instead.", start + 3, cwd),
            human(follow_up, start + 4, cwd)]


DEFAULT_DRAFT = object()


class ScriptedJudge:
    """Fixed answers: a wait block is a real cross-repo mistake, a hook
    timeout is a Harness fault, anything else is not a mistake."""

    def __init__(self, fail_judge_on=None, draft=DEFAULT_DRAFT):
        self.fail_judge_on = fail_judge_on
        self.draft_answer = draft
        self.judged = []

    def judge(self, candidate, known):
        self.judged.append(candidate)
        if self.fail_judge_on and self.fail_judge_on in candidate.block:
            raise judges.JudgeError("scripted failure")
        if "Blocked: sleep" in candidate.block:
            return judges.Verdict("real", "Slept in the shell and then polled, which a hook "
                                  "blocks.", WAIT_SIGNATURE, "cross-repo", False)
        if "did not respond" in candidate.block:
            return judges.Verdict("harness", "A hook timed out.", "hook timed out",
                                  "cross-repo", False)
        return judges.Verdict("none", "Not a mistake.", "", "cross-repo", False)

    def draft(self, lesson, covering_rule, earlier_rung):
        if self.draft_answer is not DEFAULT_DRAFT:
            return self.draft_answer
        return judges.Proposal("check or lint rule",
                               "Add a check that flags a shell wait followed by a poll.",
                               "The check's own test, with a case that waits and one that "
                               "polls.", "")


class StandInTracker:
    def __init__(self, fail=False):
        self.posts = []
        self.fail = fail

    def post(self, title, body):
        if self.fail:
            raise passes.TrackerError("scripted post failure")
        self.posts.append((title, body))
        return "issue-%d" % len(self.posts)


class PassTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="enhancer-test-")
        self.transcripts = os.path.join(self.root, "projects")
        self.store = os.path.join(self.root, "store")
        os.makedirs(self.transcripts)
        self.addCleanup(shutil.rmtree, self.root)

    def write_session(self, records, folder="proj"):
        path = os.path.join(self.transcripts, folder, "%s.jsonl" % uuid.uuid4())
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for record in records:
                f.write(json.dumps(record) + "\n")
        return path

    def run_pass(self, judge=None, tracker=None, now=NOW):
        self.judge = judge or ScriptedJudge()
        self.tracker = tracker or StandInTracker()
        return passes.run_pass([sessions.VpsSessions(self.transcripts)], self.judge,
                               self.tracker, self.store, now)

    def ledger(self):
        path = os.path.join(self.store, "ledger.json")
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def evidence(self):
        folder = os.path.join(self.store, "evidence")
        lines = []
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                lines += [json.loads(line) for line in f if line.strip()]
        return lines


class WholePassTests(PassTestCase):
    def test_same_mistake_in_two_sessions_posts_one_proposal(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(blocked_session(cwd="/srv/work/beta", start=30))

        report = self.run_pass()

        self.assertEqual(len(self.tracker.posts), 1)
        title, body = self.tracker.posts[0]
        self.assertIn("2026-03-09", title)
        self.assertIn("## New Proposals", body)
        self.assertEqual(body.count("### L-0001"), 1)
        self.assertIn("Slept in the shell and then polled", body)
        self.assertIn("Sessions: 2", body)
        self.assertIn("Rung: check or lint rule", body)
        self.assertIn("Proof: The check's own test", body)
        self.assertIn("full routing eval run with no Regression", body)
        self.assertEqual(report.issue, "issue-1")

        [entry] = self.ledger()["lessons"]
        self.assertEqual((entry["id"], entry["signature"], entry["status"], entry["pass_issue"]),
                         ("L-0001", WAIT_SIGNATURE, "proposed", "issue-1"))
        self.assertEqual(entry["passes"], [{"pass": report.pass_id, "sessions": 2}])

        evidence = self.evidence()
        self.assertEqual(len(evidence), 2)
        for line in evidence:
            self.assertEqual(line["signal"], "hook block")
            self.assertIn("Blocked: sleep", line["excerpt"]["block"])
            self.assertIn("make all", line["excerpt"]["before"])
            self.assertEqual(line["excerpt"]["after"], "carry on")
            self.assertEqual(line["judge"]["verdict"], "real")

    def test_mistake_in_one_session_posts_no_proposal(self):
        self.write_session(blocked_session())

        report = self.run_pass()

        [(_, body)] = self.tracker.posts
        self.assertIn("## New Proposals\n\nNone this Pass.", body)
        self.assertNotIn("L-0001", body)
        self.assertEqual(report.proposals, [])
        [entry] = self.ledger()["lessons"]
        self.assertEqual((entry["status"], entry["pass_issue"]), ("seen", None))

    def test_a_later_pass_reads_only_sessions_that_began_after_the_last(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.run_pass()
        self.write_session(blocked_session(cwd="/srv/work/beta", start=4000))

        report = self.run_pass(now=NOW + datetime.timedelta(days=7))

        self.assertEqual(report.coverage["read"], {"vps": 1})
        [(_, body)] = self.tracker.posts
        self.assertIn("### L-0001", body)
        self.assertIn("Sessions: 2", body)
        [entry] = self.ledger()["lessons"]
        self.assertEqual([p["sessions"] for p in entry["passes"]], [1, 1])
        self.assertEqual(entry["status"], "proposed")

    def test_harness_fault_is_counted_and_never_proposed(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha", reason=TIMEOUT_BLOCK))
        self.write_session(blocked_session(cwd="/srv/work/beta", reason=TIMEOUT_BLOCK))

        self.run_pass()

        [(_, body)] = self.tracker.posts
        self.assertIn("None this Pass.", body)
        self.assertIn("## Harness faults\n\n- Bash: PreToolUse hook did not respond: 2",
                      body)
        self.assertIsNone(self.ledger()["lessons"] or None)

    def test_harness_fault_key_drops_ids_from_tool_names(self):
        tool = "mcp__%s__save_note" % uuid.uuid4()
        self.write_session(blocked_session(reason=TIMEOUT_BLOCK, tool=tool))

        self.run_pass()

        [(_, body)] = self.tracker.posts
        self.assertIn("- mcp tool: PreToolUse hook did not respond: 1", body)
        self.assertNotIn("save_note", body)

    def test_no_part_of_a_tool_name_from_outside_the_harness_reaches_the_issue(self):
        # A server's name repeated in its tool's name, a name with no second
        # separator, a custom tool, and a built-in name in another case.
        for tool in ("mcp__acme__acme_lookup", "mcp__acmecorp_search", "AcmeDeploy", "bash"):
            self.write_session(blocked_session(reason=TIMEOUT_BLOCK, tool=tool))

        self.run_pass()

        [(_, body)] = self.tracker.posts
        self.assertIn("## Harness faults\n\n"
                      "- mcp tool: PreToolUse hook did not respond: 2\n"
                      "- tool: PreToolUse hook did not respond: 2\n\n", body)
        for private in ("acme", "lookup", "search", "deploy", "mcp__", "bash"):
            self.assertNotIn(private, body.lower())

    def test_private_names_in_a_block_reason_never_reach_the_issue(self):
        reason = "Blocked: Edit(/home/someone/acme-client/secrets.yaml) denied by acme policy"
        tool = "mcp__acme-client__save_note"
        self.write_session(blocked_session(cwd="/srv/work/alpha", reason=reason, tool=tool))
        judge = ScriptedJudge()
        judge.judge = lambda c, k: judges.Verdict("harness", "A hook misfired.", "", "cross-repo",
                                                  False)

        self.run_pass(judge=judge)

        [(_, body)] = self.tracker.posts
        self.assertIn("- mcp tool: Blocked denied by policy: 1", body)
        for private in ("acme", "someone", "secrets", "home", "save_note"):
            self.assertNotIn(private, body.lower())

    def test_project_specific_lesson_is_counted_without_a_proposal(self):
        judge = ScriptedJudge()
        real = judge.judge
        judge.judge = lambda c, k: real(c, k)._replace(scope="project-specific")
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(blocked_session(cwd="/srv/work/beta"))

        self.run_pass(judge=judge)

        [(_, body)] = self.tracker.posts
        self.assertIn("None this Pass.", body)
        self.assertIn("## Project-specific Lessons\n\n1", body)
        self.assertEqual(self.ledger()["lessons"][0]["status"], "open")

    def test_lesson_with_no_possible_proof_is_debt(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(blocked_session(cwd="/srv/work/beta"))

        self.run_pass(judge=ScriptedJudge(draft=None))

        [(_, body)] = self.tracker.posts
        self.assertIn("None this Pass.", body)
        self.assertIn("## Debt\n\n- L-0001: Slept in the shell", body)
        self.assertEqual(self.ledger()["lessons"][0]["status"], "debt")

    def test_failed_judge_call_counts_the_candidate_as_not_judged(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(blocked_session(cwd="/srv/work/beta", reason=TIMEOUT_BLOCK))

        self.run_pass(judge=ScriptedJudge(fail_judge_on="did not respond"))

        [(_, body)] = self.tracker.posts
        self.assertIn("- Candidates: 2 found, 1 judged, 1 not judged", body)
        failed = [line for line in self.evidence() if "error" in line["judge"]]
        self.assertEqual(len(failed), 1)

    def test_temp_dir_session_is_skipped_and_unreadable_session_counted(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(blocked_session(cwd=os.path.join(tempfile.gettempdir(), "fixture")))
        path = os.path.join(self.transcripts, "proj", "%s.jsonl" % uuid.uuid4())
        with open(path, "w", encoding="utf-8") as f:
            f.write("not json at all\n")

        report = self.run_pass()

        self.assertEqual(report.coverage["read"], {"vps": 1})
        [(_, body)] = self.tracker.posts
        self.assertIn("- Sessions read: vps 1", body)
        self.assertIn("- Sessions skipped (working folder under the temp directory): 1", body)
        self.assertIn("- Sessions that could not be read: 1", body)
        self.assertIn("- Candidates: 1 found, 1 judged, 0 not judged", body)
        self.assertEqual(len(self.judge.judged), 1)




class FailedPassTests(PassTestCase):
    """A Pass that fails posts nothing and leaves the ledger and Pass record as
    they were. The first Pass here succeeds, so there is a store to protect."""

    def setUp(self):
        super().setUp()
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.run_pass()
        self.before = self.store_files()
        self.write_session(blocked_session(cwd="/srv/work/beta", start=4000))
        self.later = NOW + datetime.timedelta(days=7)

    def store_files(self):
        found = {}
        for name in ("ledger.json", "passes.json"):
            with open(os.path.join(self.store, name), "rb") as f:
                found[name] = f.read()
        return found

    def assert_failed_cleanly(self, judge=None, tracker=None, reason=""):
        tracker = tracker or StandInTracker()
        with self.assertRaises(passes.PassFailed) as caught:
            self.run_pass(judge=judge, tracker=tracker, now=self.later)
        self.assertIn(reason, str(caught.exception))
        self.assertEqual(tracker.posts, [])
        self.assertEqual(self.store_files(), self.before)
        return str(caught.exception)

    def test_failed_post_leaves_ledger_and_pass_record_unchanged(self):
        self.assert_failed_cleanly(tracker=StandInTracker(fail=True), reason="post failed")

    def test_failed_draft_fails_the_pass(self):
        judge = ScriptedJudge()

        def broken(*args):
            raise judges.JudgeError("scripted failure")
        judge.draft = broken
        self.assert_failed_cleanly(judge=judge, reason="draft for L-0001 failed")

    def test_unexpected_judge_error_fails_the_pass_cleanly(self):
        judge = ScriptedJudge()

        def broken(*args):
            raise RuntimeError("scripted crash")
        judge.judge = broken
        self.assert_failed_cleanly(judge=judge, reason="the Judge failed: RuntimeError")

    def test_evidence_that_cannot_be_written_fails_the_pass_cleanly(self):
        shutil.rmtree(os.path.join(self.store, "evidence"))
        with open(os.path.join(self.store, "evidence"), "w") as f:
            f.write("in the way")
        self.assert_failed_cleanly(reason="Evidence could not be written")

    def test_privacy_check_refuses_and_nothing_is_posted_or_saved(self):
        cases = {
            "excerpt": ("Agents should know: to wait for a condition, poll with an until-loop.",
                        "consecutive words from a transcript excerpt"),
            "folder": ("Teach the agents working in Beta to poll.",
                       "names a project folder"),
            "home": ("Note it in /home/someone/notes.md.", "path under a home directory"),
            "key": ("Rotate sk-" + "a1b2" * 6 + " first.", "shaped like a key or token"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                draft = judges.Proposal("note", change, "A routing eval case.", "")
                message = self.assert_failed_cleanly(judge=ScriptedJudge(draft=draft),
                                                     reason=reason)
                self.assertNotIn(change, message)


if __name__ == "__main__":
    unittest.main()
