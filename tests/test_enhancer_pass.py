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
from unittest import mock
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from enhancer import commits  # noqa: E402
from enhancer import judge as judges  # noqa: E402
from enhancer import ledger as ledgers  # noqa: E402
from enhancer import passes  # noqa: E402
from enhancer import rules as repo_rules  # noqa: E402
from enhancer import sessions  # noqa: E402
from enhancer import trust  # noqa: E402
from enhancer.tracker import Ruling  # noqa: E402

NOW = datetime.datetime(2026, 3, 9, 12, 0, tzinfo=datetime.timezone.utc)
WAIT_BLOCK = ("<tool_use_error>Blocked: sleep 45 followed by: cat build.log. To wait for a "
              "condition, poll with an until-loop instead.</tool_use_error>")
TIMEOUT_BLOCK = "PreToolUse hook did not respond before its timeout"
WAIT_SIGNATURE = "slept then polled in the shell"
DENIED_FETCH = "Permission to use WebFetch has been denied."
CORRECTION_MESSAGE = "No, that is not what I asked. Put the changelog back."
UNAVAILABLE = "The server-side auto mode classifier gave no answer, so the call was denied."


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


def denial(call_id, text, minute, cwd, kind="permission-rule"):
    """A tool result the CLI marks as a permission denial."""
    record = tool_result(call_id, text, minute, cwd)
    if kind:
        record["toolDenialKind"] = kind
    return record


def corrected_session(cwd="/srv/work/alpha", start=0, correction=None):
    """A session where the person corrects the agent's answer."""
    return [human("tidy the release notes", start, cwd),
            assistant("I rewrote the notes and deleted the old changelog.", start + 1, cwd),
            human(correction or CORRECTION_MESSAGE, start + 2, cwd),
            assistant("Restoring it now.", start + 3, cwd),
            human("thanks", start + 4, cwd)]


def subagent_records(records):
    """A session's records as its subagent's transcript writes them."""
    return [dict(r, isSidechain=True, agentId="a0001") for r in records]


def many_blocks(n, reason, cwd, start=0, tool="Bash", kind=None):
    """A session with n blocked (or, with kind, denied) calls in a row."""
    records = [human("run the checks", start, cwd)]
    for i in range(n):
        call = "call-%d" % i
        records.append(assistant("Trying step %d." % i, start + 1, cwd, command="step %d" % i,
                                 call_id=call, tool=tool))
        records.append(denial(call, reason, start + 1, cwd, kind=kind) if kind
                       else tool_result(call, reason, start + 1, cwd))
    return records


def trust_the_judge(store, **fields):
    """Write a Judge result to the store: by default one that clears both
    Bars on the pinned model and effort, with today's Judge prompt and Filter
    code, so the trust gate lets a Pass run."""
    result = {"format": trust.FORMAT, "model": judges.JUDGE_MODEL,
              "effort": judges.JUDGE_EFFORT, "runs": 3, "real_precision": 0.8,
              "mistakes_found": 0.6, "fingerprints": trust.fingerprints()}
    result.update(fields)
    os.makedirs(store, exist_ok=True)
    with open(os.path.join(store, trust.RESULT_FILE), "w", encoding="utf-8") as f:
        json.dump(result, f)


# An invented repository: its workflow file sits exactly at its size budget.
WORKFLOW_TEXT = "# Workflow\n\nPoll with an until-loop; never sleep and then poll.\n"


def invented_repo(root, workflow=WORKFLOW_TEXT, budget=None):
    files = {repo_rules.WORKFLOW_FILE: workflow,
             repo_rules.BUDGET_FILE: "%s\n" % (len(workflow.encode()) if budget is None
                                               else budget),
             "skills/sample-skill/SKILL.md": "# Sample skill\n\nWrite the test first.\n",
             "checks/10-sample.sh": "#!/usr/bin/env bash\nexit 0\n"}
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    return root


DEFAULT_DRAFT = object()
COVERED = judges.Covering("the workflow's bullet on waiting in the shell", "note")


CALL_TOKENS = 1000  # the tokens the scripted Judge says each call used


class ScriptedJudge:
    """Fixed answers: a wait block is a real cross-repo mistake, a hook
    timeout is a Harness fault, anything else is not a mistake. No rule covers
    a Lesson unless `covering` is given. `draft` is one answer for every
    draft call, or a list of answers given in turn."""

    def __init__(self, fail_judge_on=None, draft=DEFAULT_DRAFT, covering=None):
        self.fail_judge_on = fail_judge_on
        self.draft_answer = draft
        self.covering = covering
        self.judged = []
        self.matched = []
        self.drafts = []
        self.counted = []
        self.tokens = 0  # invented usage: CALL_TOKENS for every call

    def judge(self, candidate, known):
        self.tokens += CALL_TOKENS
        self.judged.append(candidate)
        if self.fail_judge_on and self.fail_judge_on in candidate.event:
            raise judges.JudgeError("scripted failure")
        if "Blocked: sleep" in candidate.event:
            return judges.Verdict("real", "Slept in the shell and then polled, which a hook "
                                  "blocks.", WAIT_SIGNATURE, "cross-repo", False)
        if candidate.event.startswith("Permission to use"):
            return judges.Verdict("real", "Fetched a page the rules deny.", "fetched a denied "
                                  "page", "cross-repo", False)
        if "not what I asked" in candidate.event:
            return judges.Verdict("real", "Did more than it was asked.", "did more than asked",
                                  "cross-repo", False)
        if "did not respond" in candidate.event or "classifier gave no" in candidate.event:
            return judges.Verdict("harness", "A hook timed out.", "hook timed out",
                                  "cross-repo", False)
        return judges.Verdict("none", "Not a mistake.", "", "cross-repo", False)

    def match(self, lesson, rules):
        self.tokens += CALL_TOKENS
        self.matched.append((lesson["id"], rules))
        return self.covering

    def draft(self, lesson, covering, earlier_rung, need_removal=False):
        self.tokens += CALL_TOKENS
        self.drafts.append((lesson["id"], covering, earlier_rung, need_removal))
        if isinstance(self.draft_answer, list):
            return self.draft_answer[len(self.drafts) - 1]
        if self.draft_answer is not DEFAULT_DRAFT:
            return self.draft_answer
        return judges.Proposal("check or lint rule",
                               "Add a check that flags a shell wait followed by a poll.",
                               "The check's own test, with a case that waits and one that "
                               "polls.", "")


    def count_rounds(self, message):
        """The Fix-rounds line when there is one, else the number of times
        the message says a review sent the work back."""
        self.tokens += CALL_TOKENS
        self.counted.append(message)
        lines = commits.fixed_lines(message)
        if lines.get("Fix-rounds", "").isdigit():
            return int(lines["Fix-rounds"])
        return message.count("sent back")


class StandInTracker:
    """Records posts. Rulings are {issue: Ruling}; an issue not in them is
    open with no tickets."""

    def __init__(self, fail=False, rulings=None, fail_rulings=False):
        self.posts = []
        self.fail = fail
        self.ruling_answers = rulings or {}
        self.fail_rulings = fail_rulings
        self.asked = []

    def rulings(self, issue):
        self.asked.append(issue)
        if self.fail_rulings:
            raise passes.TrackerError("scripted rulings failure")
        return self.ruling_answers.get(issue, Ruling(False, {}))

    @staticmethod
    def short_ref(ref):
        return ref.upper()

    def post(self, title, body):
        if self.fail:
            raise passes.TrackerError("scripted post failure")
        self.posts.append((title, body))
        return "issue-%d" % len(self.posts)


def message_of(commit):
    """An invented ticket commit message carrying a commit's fixed lines."""
    return "Invented ticket\n\nReviewed by a stand-in: approve.\n\n" + "".join(
        "%s: %s\n" % kv for kv in commit.lines.items())


class StandInHistory:
    """Commits carrying fixed lines, in order; names are the private
    repository names the privacy check must refuse. messages are every
    commit's message (commits.Message); by default, one per commit in found."""

    def __init__(self, found=(), names=(), fail=False, messages=None, fail_messages=False):
        self.found = list(found)
        self.private = list(names)
        self.fail = fail
        self.since = []
        self.messages = (list(messages) if messages is not None else
                         [commits.Message(c.sha, c.at, message_of(c)) for c in self.found])
        self.fail_messages = fail_messages
        self.periods = []

    def all_messages(self, start, end):
        self.periods.append((start, end))
        if self.fail_messages:
            raise commits.CommitHistoryError("repository 1 on the list could not be read")
        return [m for m in self.messages if start <= m.at < end]

    def fixed_line_commits(self, since):
        self.since.append(since)
        if self.fail:
            raise commits.CommitHistoryError("repository 1 on the list could not be read")
        return [c for c in self.found if since is None or c.at > since]

    def names(self):
        return self.private


class PassTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="enhancer-test-")
        self.transcripts = os.path.join(self.root, "projects")
        self.store = os.path.join(self.root, "store")
        os.makedirs(self.transcripts)
        self.addCleanup(shutil.rmtree, self.root)
        trust_the_judge(self.store)
        self.repo = invented_repo(os.path.join(self.root, "repo"))

    def write_session(self, records, folder="proj"):
        path = os.path.join(self.transcripts, folder, "%s.jsonl" % uuid.uuid4())
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for record in records:
                f.write(json.dumps(record) + "\n")
        return path

    def run_pass(self, judge=None, tracker=None, now=NOW, history=None):
        self.judge = judge or ScriptedJudge()
        self.tracker = tracker or StandInTracker()
        self.history = history or getattr(self, "history", None) or StandInHistory()
        return passes.run_pass([sessions.VpsSessions(self.transcripts)], self.judge,
                               self.tracker, self.history, self.store, now, repo=self.repo)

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
        self.assertEqual(entry["passes_seen"], [{"pass": report.pass_id, "sessions": 2}])

        evidence = self.evidence()
        self.assertEqual(len(evidence), 2)
        for line in evidence:
            self.assertEqual(line["signal"], "hook block")
            self.assertIn("Blocked: sleep", line["excerpt"]["event"])
            self.assertIn("make all", line["excerpt"]["before"])
            self.assertEqual(line["excerpt"]["after"], "carry on")
            self.assertIn("build the thing", line["excerpt"]["asked"])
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
        self.assertEqual([p["sessions"] for p in entry["passes_seen"]], [1, 1])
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




class SignalTests(PassTestCase):
    """The three signals, subagent transcripts, and what is not a signal."""

    def write_subagent(self, parent, records, name="agent-a0001"):
        folder = os.path.join(os.path.splitext(parent)[0], "subagents")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name + ".jsonl"), "w", encoding="utf-8") as f:
            for record in subagent_records(records):
                f.write(json.dumps(record) + "\n")

    def signals(self):
        return [(c.signal, c.grouping_key) for c in self.judge.judged]

    def test_correction_after_an_assistant_turn_is_a_candidate(self):
        self.write_session(corrected_session())

        self.run_pass()

        [c] = self.judge.judged
        self.assertEqual((c.signal, c.grouping_key), ("correction", None))
        self.assertIn("deleted the old changelog", c.before)
        self.assertEqual((c.event, c.after), (CORRECTION_MESSAGE, "thanks"))
        [(_, body)] = self.tracker.posts
        self.assertIn("- Candidates by signal: hook block 0, permission denial 0, correction 1",
                      body)

    def test_same_wording_in_a_subagent_brief_is_not_a_correction(self):
        parent = self.write_session([human("start", 0, "/srv/work/alpha"),
                                     assistant("Handing it to a helper.", 1, "/srv/work/alpha")])
        brief = corrected_session()
        brief[0] = human("You are a helper. Fix the notes.", 0, "/srv/work/alpha")
        self.write_subagent(parent, brief)

        self.run_pass()

        self.assertEqual(self.judge.judged, [])

    def test_correction_needs_an_assistant_turn_just_before(self):
        cwd = "/srv/work/alpha"
        self.write_session([human(CORRECTION_MESSAGE, 0, cwd),
                            assistant("Understood.", 1, cwd),
                            human("Looks good, ship it.", 2, cwd),
                            human("please stop adding comments", 3, cwd)])

        self.run_pass()

        self.assertEqual(self.judge.judged, [])

    def test_hook_block_in_a_subagent_counts_for_the_parent_session(self):
        parent = self.write_session([human("start", 0, "/srv/work/alpha"),
                                     assistant("Handing it to a helper.", 1, "/srv/work/alpha")])
        self.write_subagent(parent, blocked_session(cwd="/srv/work/alpha"))
        other = self.write_session(blocked_session(cwd="/srv/work/beta", start=30))

        self.run_pass()

        parent_id, other_id = (os.path.splitext(os.path.basename(p))[0] for p in (parent, other))
        by_session = {c.session.id: c for c in self.judge.judged}
        self.assertEqual(sorted(by_session), sorted([parent_id, other_id]))
        self.assertIn("make all", by_session[parent_id].before)
        self.assertEqual(by_session[parent_id].after, "")  # a brief is not a person's turn
        [(_, body)] = self.tracker.posts
        self.assertIn("### L-0001", body)
        self.assertIn("Sessions: 2", body)
        self.assertIn("- Sessions read: vps 2", body)

    def test_permission_denial_is_a_candidate_with_a_grouping_key(self):
        cwd = "/srv/work/alpha"
        for start in (0, 30):
            self.write_session([human("look it up", start, cwd),
                                assistant("Fetching the page.", start + 1, cwd,
                                          command="https://example.com/x", call_id="c1",
                                          tool="WebFetch"),
                                denial("c1", DENIED_FETCH, start + 2, cwd)])

        self.run_pass()

        self.assertEqual(self.signals(),
                         [("permission denial", "WebFetch: denied")] * 2)
        [(_, body)] = self.tracker.posts
        self.assertIn("### L-0001: Fetched a page the rules deny.", body)

    def test_denial_in_a_subagent_counts_for_the_parent_session(self):
        cwd = "/srv/work/alpha"
        parent = self.write_session([human("start", 0, cwd), assistant("Delegating.", 1, cwd)])
        self.write_subagent(parent, [human("brief", 0, cwd),
                                     assistant("Fetching.", 1, cwd, command="x", call_id="c1",
                                               tool="WebFetch"),
                                     denial("c1", DENIED_FETCH, 2, cwd)])

        self.run_pass()

        [line] = self.evidence()
        self.assertEqual((line["signal"], line["session"][1]),
                         ("permission denial", os.path.splitext(os.path.basename(parent))[0]))

    def test_denial_judged_a_harness_fault_is_counted_never_proposed_nor_kept(self):
        cwd = "/srv/work/alpha"
        for start in (0, 30):
            self.write_session([human("go", start, cwd),
                                assistant("Running.", start + 1, cwd, command="ls", call_id="c1"),
                                denial("c1", UNAVAILABLE, start + 2, cwd,
                                       kind="automode-unavailable")])

        self.run_pass()

        [(_, body)] = self.tracker.posts
        self.assertIn("## Harness faults\n\n"
                      "- Bash: denied The server-side auto mode classifier: 2\n",
                      body)
        self.assertIn("## New Proposals\n\nNone this Pass.", body)
        self.assertEqual(self.ledger()["lessons"], [])

    def test_hostile_names_in_a_denial_never_reach_the_issue(self):
        cwd = "/srv/work/alpha"
        reason = ("Permission to use mcp__acme-client__vault_read has been denied for "
                  "/home/someone/acme/keys.txt by AcmePolicy")
        self.write_session([human("go", 0, cwd),
                            assistant("Reading.", 1, cwd, command="x", call_id="c1",
                                      tool="mcp__acme-client__vault_read"),
                            denial("c1", reason, 2, cwd)])
        judge = ScriptedJudge()
        judge.judge = lambda c, k: judges.Verdict("harness", "A rule misfired.", "",
                                                  "cross-repo", False)

        self.run_pass(judge=judge)

        [(_, body)] = self.tracker.posts
        self.assertIn("- mcp tool: denied for by: 1", body)
        for private in ("acme", "vault", "someone", "keys", "home", "policy"):
            self.assertNotIn(private, body.lower())

    def test_tool_errors_interrupts_and_repeated_calls_are_not_signals(self):
        cwd = "/srv/work/alpha"
        records = [human("build it", 0, cwd)]
        for i in range(3):
            records.append(assistant("Building.", 1, cwd, command="make", call_id="c%d" % i))
            records.append(tool_result("c%d" % i, "Exit code 2\nmake: *** no target", 2, cwd))
        records.append(assistant("Trying once more.", 3, cwd, command="make", call_id="c9"))
        records.append(denial("c9", "[Tool call interrupted: the session ended]", 3, cwd,
                              kind="interrupted"))
        interrupt = human("[Request interrupted by user]", 4, cwd)
        interrupt["message"]["content"] = [{"type": "text",
                                            "text": "[Request interrupted by user]"}]
        records += [interrupt, human("[Request interrupted by user for tool use]", 5, cwd)]
        self.write_session(records)

        report = self.run_pass()

        self.assertEqual(self.judge.judged, [])
        self.assertEqual(report.coverage["candidates"], 0)

    def test_issue_states_coverage_by_source_skipped_and_not_judged(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(corrected_session(cwd="/srv/work/beta", start=30))
        self.write_session(blocked_session(cwd=os.path.join(tempfile.gettempdir(), "fixture")))

        self.run_pass(judge=ScriptedJudge(fail_judge_on="not what I asked"))

        [(_, body)] = self.tracker.posts
        coverage = body.split("## Coverage\n\n")[1].split("\n## Cost")[0]
        self.assertEqual(coverage,
                         "- Sessions read: vps 2\n"
                         "- Sessions skipped (working folder under the temp directory): 1\n"
                         "- Sessions that could not be read: 0\n"
                         "- Candidates by signal: hook block 1, permission denial 0, "
                         "correction 1\n"
                         "- Candidates carried from the last Pass: 0\n"
                         "- Candidates: 2 found, 1 judged, 1 not judged\n"
                         "- Candidates not judged go first in the next Pass.\n")


class QuotedReplyTests(PassTestCase):
    """The app puts the passage a person replies to above their own words."""

    def corrections(self, message):
        shutil.rmtree(self.transcripts)
        shutil.rmtree(self.store)
        trust_the_judge(self.store)
        self.write_session(corrected_session(correction=message))
        self.run_pass()
        return [c.event for c in self.judge.judged if c.signal == "correction"]

    def test_a_correction_under_a_quoted_reply_is_a_candidate_with_its_quote(self):
        for marker in ("<!-- reply -->", "<!-- reply 2 -->"):
            with self.subTest(marker):
                message = marker + "\n> I deleted the old changelog.\n\n" + CORRECTION_MESSAGE
                self.assertEqual(self.corrections(message), [message])

    def test_a_correction_under_the_second_of_two_quoted_replies_is_a_candidate(self):
        message = ("<!-- reply 1 -->\n> The notes are done.\n\nthanks\n\n"
                   "<!-- reply 2 -->\n> I deleted the old changelog.\n\nPut it back.")
        self.assertEqual(self.corrections(message), [message])

    def test_a_correction_phrasing_only_in_the_quote_is_not_a_candidate(self):
        self.assertEqual(self.corrections(
            "<!-- reply 1 -->\n> No, that is wrong.\n> Don't undo it.\n\ngo ahead"), [])


class JudgeCapTests(PassTestCase):
    """At most 150 Candidates a Pass, in the spec's order; the rest carry."""

    def test_the_cap_is_150(self):
        self.assertEqual(passes.JUDGE_CAP, 150)

    def test_over_the_cap_blocks_and_denials_go_first_by_group_then_corrections_newest(self):
        # 60 blocks and 89 denials: 149 events, then 3 + 2 corrections.
        self.write_session(many_blocks(60, WAIT_BLOCK, "/srv/work/alpha"))
        self.write_session(many_blocks(89, DENIED_FETCH, "/srv/work/alpha", start=10,
                                       tool="WebFetch", kind="permission-rule"))
        older = corrected_session(cwd="/srv/work/beta", start=20)
        older += [assistant("Done again.", 26, "/srv/work/beta"),
                  human("wrong file, again", 27, "/srv/work/beta"),
                  assistant("Fixed.", 28, "/srv/work/beta"),
                  human("still broken", 29, "/srv/work/beta")]
        self.write_session(older)
        self.write_session(corrected_session(cwd="/srv/work/gamma", start=40,
                                             correction="Why did you skip the tests?"))
        self.write_session(corrected_session(cwd="/srv/work/gamma", start=50,
                                             correction="Don't touch that file."))

        report = self.run_pass()

        judged = self.judge.judged
        self.assertEqual(len(judged), 150)
        self.assertEqual([c.signal for c in judged[:89]], ["permission denial"] * 89)
        self.assertEqual([c.signal for c in judged[89:149]], ["hook block"] * 60)
        self.assertEqual(judged[149].event, "Don't touch that file.")
        self.assertEqual(report.coverage["not_judged"], 4)
        [(_, body)] = self.tracker.posts
        self.assertIn("- Candidates: 154 found, 150 judged, 4 not judged", body)
        waiting = [line["excerpt"]["event"] for line in self.evidence()
                   if "not_judged" in line["judge"]]
        self.assertEqual(waiting, ["Why did you skip the tests?", "still broken",
                                   "wrong file, again", CORRECTION_MESSAGE])

        # The next Pass judges those four first, before anything new.
        self.write_session(blocked_session(cwd="/srv/work/delta", start=9000))
        later = NOW + datetime.timedelta(days=7)
        report = self.run_pass(now=later)

        self.assertEqual([c.event for c in self.judge.judged[:4]], waiting)
        self.assertEqual(self.judge.judged[4].signal, "hook block")
        self.assertEqual((report.coverage["carried"], report.coverage["not_judged"]), (4, 0))
        [(_, body)] = self.tracker.posts
        self.assertIn("- Candidates carried from the last Pass: 4", body)
        self.assertIn("- Candidates: 5 found, 5 judged, 0 not judged", body)

    def test_a_carried_candidates_folder_is_still_kept_out_of_the_issue(self):
        self.write_session(blocked_session(cwd="/srv/work/zebracorn"))
        self.run_pass(judge=ScriptedJudge(fail_judge_on="Blocked: sleep"))
        before = {name: open(os.path.join(self.store, name), "rb").read()
                  for name in ("ledger.json", "passes.json")}
        judge = ScriptedJudge(draft=judges.Proposal(
            "check or lint rule", "Check the zebracorn build.", "Its own test.", ""))
        judge.judge = lambda c, k: judges.Verdict("real", "Broke the build again.",
                                                  "broke the build", "cross-repo", True)
        tracker = StandInTracker()

        with self.assertRaises(passes.PassFailed) as caught:
            self.run_pass(judge=judge, tracker=tracker, now=NOW + datetime.timedelta(days=7))

        self.assertIn("names a project folder", str(caught.exception))
        self.assertEqual(tracker.posts, [])
        self.assertEqual({name: open(os.path.join(self.store, name), "rb").read()
                          for name in before}, before)

    def test_candidates_lost_with_the_last_passes_evidence_are_counted(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.run_pass(judge=ScriptedJudge(fail_judge_on="Blocked: sleep"))
        shutil.rmtree(os.path.join(self.store, "evidence"))

        report = self.run_pass(now=NOW + datetime.timedelta(days=7))

        self.assertEqual((report.coverage["carried"], report.coverage["lost"]), (0, 1))
        [(_, body)] = self.tracker.posts
        self.assertIn("- Candidates the last Pass did not judge, lost because its Evidence "
                      "is gone: 1", body)

    def test_a_failed_judge_call_carries_to_the_next_pass(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.run_pass(judge=ScriptedJudge(fail_judge_on="Blocked: sleep"))

        self.run_pass(now=NOW + datetime.timedelta(days=7))

        [c] = self.judge.judged
        self.assertEqual(c.signal, "hook block")
        [entry] = self.ledger()["lessons"]
        self.assertEqual(entry["signature"], WAIT_SIGNATURE)


class LessonsAcrossPassesTests(PassTestCase):
    """The Lesson ledger carries signatures, session counts, costliness and
    scope from one Pass to the next."""

    LATER = NOW + datetime.timedelta(days=7)

    def test_one_session_now_and_one_in_a_later_pass_make_a_lesson(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        first = self.run_pass()
        [entry] = self.ledger()["lessons"]
        self.assertEqual(entry["status"], "seen")
        self.write_session(blocked_session(cwd="/srv/work/beta", start=4000))

        second = self.run_pass(now=self.LATER)

        # The later Pass judged only the new session's block.
        self.assertEqual(len(self.judge.judged), 1)
        self.assertEqual(second.coverage["read"], {"vps": 1})
        self.assertEqual(second.proposals, ["L-0001"])
        [entry] = self.ledger()["lessons"]
        self.assertEqual(entry["passes_seen"], [{"pass": first.pass_id, "sessions": 1},
                                           {"pass": second.pass_id, "sessions": 1}])
        self.assertEqual(entry["status"], "proposed")

    def test_a_single_costly_occurrence_is_a_lesson_at_once(self):
        judge = ScriptedJudge()
        real = judge.judge
        judge.judge = lambda c, k: real(c, k)._replace(costly=True)
        self.write_session(blocked_session())

        report = self.run_pass(judge=judge)

        self.assertEqual(report.proposals, ["L-0001"])
        [entry] = self.ledger()["lessons"]
        self.assertEqual((entry["costly"], entry["status"]), (True, "proposed"))
        [(_, body)] = self.tracker.posts
        self.assertIn("### L-0001", body)
        self.assertIn("Sessions: 1", body)

    def test_an_existing_signature_grows_its_entry_and_a_new_one_makes_a_new_entry(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.run_pass()
        self.write_session(blocked_session(cwd="/srv/work/beta", start=4000))
        self.write_session(blocked_session(cwd="/srv/work/gamma", start=4100,
                                           reason=DENIED_FETCH, tool="WebFetch"))
        judge = ScriptedJudge()
        offered = []
        real = judge.judge

        def judging(candidate, known):
            offered.append(list(known))
            return real(candidate, known)
        judge.judge = judging

        self.run_pass(judge=judge, now=self.LATER)

        # The Judge was shown what the ledger already held.
        self.assertIn((WAIT_SIGNATURE, "Slept in the shell and then polled, which a hook "
                       "blocks."), offered[0])
        lessons = self.ledger()["lessons"]
        self.assertEqual([(e["id"], e["signature"]) for e in lessons],
                         [("L-0001", WAIT_SIGNATURE), ("L-0002", "fetched a denied page")])
        self.assertEqual([p["sessions"] for p in lessons[0]["passes_seen"]], [1, 1])
        self.assertEqual([p["sessions"] for p in lessons[1]["passes_seen"]], [1])
        self.assertEqual([e["status"] for e in lessons], ["proposed", "seen"])

    def test_a_project_specific_lesson_stays_open_until_an_occurrence_is_cross_repo(self):
        judge = ScriptedJudge()
        real = judge.judge
        judge.judge = lambda c, k: real(c, k)._replace(scope="project-specific")
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(blocked_session(cwd="/srv/work/beta"))
        self.run_pass(judge=judge)
        self.write_session(blocked_session(cwd="/srv/work/alpha", start=4000))

        report = self.run_pass(judge=judge, now=self.LATER)

        self.assertEqual(report.proposals, [])
        [(_, body)] = self.tracker.posts
        self.assertIn("## New Proposals\n\nNone this Pass.", body)
        self.assertIn("## Project-specific Lessons\n\n1\n", body)
        self.assertNotIn("L-0001", body)
        [entry] = self.ledger()["lessons"]
        self.assertEqual((entry["scope"], entry["status"]), ("project-specific", "open"))

        # One cross-repo occurrence makes the entry cross-repo, and it is proposed.
        self.write_session(blocked_session(cwd="/srv/work/beta", start=14000))
        report = self.run_pass(now=self.LATER + datetime.timedelta(days=7))

        self.assertEqual(report.proposals, ["L-0001"])
        [entry] = self.ledger()["lessons"]
        self.assertEqual((entry["scope"], entry["status"]), ("cross-repo", "proposed"))
        [(_, body)] = self.tracker.posts
        self.assertIn("## Project-specific Lessons\n\n0\n", body)

    def test_the_ledger_holds_the_spec_fields_and_no_transcript_text(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(corrected_session(cwd="/srv/work/beta", start=30))
        self.write_session(blocked_session(cwd="/srv/work/gamma", start=60))
        self.run_pass()

        with open(os.path.join(self.store, "ledger.json"), encoding="utf-8") as f:
            raw = f.read()
        lessons = json.loads(raw)["lessons"]
        self.assertEqual(len(lessons), 2)
        fields = {"id", "signature", "description", "scope", "costly", "passes_seen",
                  "covering_rule", "pass_issue", "ticket", "fix_rung", "fix_commit", "status",
                  "debt_reason", "proposal_rung", "landed_at", "after_fix",
                  "fix_commits"}
        for entry in lessons:
            self.assertEqual(set(entry), fields)
        for excerpt in ("make all", "build.log", "release notes", "changelog", "alpha",
                        "/srv/work", "carry on", "not what I asked"):
            self.assertNotIn(excerpt, raw)

    def test_a_carried_candidate_does_not_count_its_session_twice(self):
        # Two identical blocks in one session; the Judge fails on the second, so
        # it carries to the next Pass. That session still counts once.
        self.write_session(blocked_session(cwd="/srv/work/alpha")
                           + many_blocks(1, WAIT_BLOCK, "/srv/work/alpha", start=10))
        judge = ScriptedJudge()
        real, calls = judge.judge, []

        def second_fails(candidate, known):
            calls.append(candidate)
            if len(calls) == 2:
                raise judges.JudgeError("scripted failure")
            return real(candidate, known)
        judge.judge = second_fails
        self.run_pass(judge=judge)

        report = self.run_pass(now=self.LATER)

        self.assertEqual(report.coverage["carried"], 1)
        self.assertEqual(report.proposals, [])
        [entry] = self.ledger()["lessons"]
        self.assertEqual(sum(p["sessions"] for p in entry["passes_seen"]), 1)
        self.assertEqual(entry["status"], "seen")

    def test_a_failed_passes_evidence_does_not_hide_a_session(self):
        # The first Pass cannot judge the block, so it carries. The second
        # judges it real but its post fails, so nothing it counted was saved.
        # The third carries it again, with a new session: that makes two.
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.run_pass(judge=ScriptedJudge(fail_judge_on="Blocked: sleep"))
        with self.assertRaises(passes.PassFailed):
            self.run_pass(tracker=StandInTracker(fail=True), now=self.LATER)
        self.write_session(blocked_session(cwd="/srv/work/beta", start=14000))

        report = self.run_pass(now=self.LATER + datetime.timedelta(days=1))

        self.assertEqual(report.coverage["carried"], 1)
        [entry] = self.ledger()["lessons"]
        self.assertEqual(sum(p["sessions"] for p in entry["passes_seen"]), 2)
        self.assertEqual(entry["status"], "proposed")

    def test_a_ledger_saved_with_the_old_passes_key_still_loads(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        first = self.run_pass()
        path = os.path.join(self.store, "ledger.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for entry in data["lessons"]:
            entry["passes"] = entry.pop("passes_seen")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        self.write_session(blocked_session(cwd="/srv/work/beta", start=4000))

        second = self.run_pass(now=self.LATER)

        [entry] = self.ledger()["lessons"]
        self.assertNotIn("passes", entry)
        self.assertEqual(entry["passes_seen"], [{"pass": first.pass_id, "sessions": 1},
                                                {"pass": second.pass_id, "sessions": 1}])
        self.assertEqual(entry["status"], "proposed")

    def test_old_evidence_with_no_folder_is_counted_lost_not_carried(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.run_pass(judge=ScriptedJudge(fail_judge_on="Blocked: sleep"))
        folder = os.path.join(self.store, "evidence")
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            with open(path, encoding="utf-8") as f:
                lines = [json.loads(line) for line in f if line.strip()]
            with open(path, "w", encoding="utf-8") as f:
                for line in lines:
                    line.pop("folder")
                    f.write(json.dumps(line) + "\n")

        report = self.run_pass(now=self.LATER)

        self.assertEqual((report.coverage["carried"], report.coverage["lost"]), (0, 1))
        self.assertEqual(self.judge.judged, [])

    # Verdicts holding words or names from the first Pass's own session, which
    # no later Pass reads: (field, text, why it is refused).
    LEAKS = {
        "excerpt in the description": (
            "description", "Told to build the thing and tell me when it is done, it slept.",
            "consecutive words from a transcript excerpt"),
        "folder in the description": (
            "description", "Slept in the Alpha checkout.", "names a project folder"),
        "excerpt in the signature": (
            "signature", "build the thing and tell me when it is done",
            "consecutive words from a transcript excerpt"),
        "folder in the signature": (
            "signature", "slept in alpha", "names a project folder"),
    }

    @staticmethod
    def other_request():
        """A later blocked session sharing no request with the first Pass's."""
        return [human("find out why the port test is flaky", 4000, "/srv/work/beta")
                ] + blocked_session(cwd="/srv/work/beta", start=4000)[1:]

    def leaking_first_pass(self, field, text):
        shutil.rmtree(self.root)
        os.makedirs(self.transcripts)
        trust_the_judge(self.store)
        self.repo = invented_repo(os.path.join(self.root, "repo"))
        judge = ScriptedJudge()
        real = judge.judge
        judge.judge = lambda c, k: real(c, k)._replace(**{field: text})
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        return self.run_pass(judge=judge)

    def test_words_from_an_earlier_passes_sessions_are_never_kept_or_posted(self):
        for name, (field, text, reason) in self.LEAKS.items():
            with self.subTest(name):
                first = self.leaking_first_pass(field, text)
                self.assertEqual(self.ledger()["lessons"], [])
                self.assertEqual(first.coverage["not_judged"], 1)
                [line] = self.evidence()
                self.assertIn(reason, line["judge"]["error"])
                self.write_session(self.other_request())

                second = self.run_pass(now=self.LATER)

                # The refused Candidate is judged again, so its session counts.
                self.assertEqual(second.coverage["carried"], 1)
                [entry] = self.ledger()["lessons"]
                self.assertEqual(sum(p["sessions"] for p in entry["passes_seen"]), 2)
                [(_, body)] = self.tracker.posts
                self.assertIn("### L-0001: Slept in the shell", body)
                self.assertNotIn(text, body)

    def test_a_refused_signature_is_not_offered_to_later_candidates(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(blocked_session(cwd="/srv/work/beta", start=100))
        judge = ScriptedJudge()
        real, offered = judge.judge, []

        def leaks_first(candidate, known):
            offered.append(list(known))
            verdict = real(candidate, known)
            return verdict._replace(signature="slept in alpha") if len(offered) == 1 else verdict
        judge.judge = leaks_first
        self.run_pass(judge=judge)

        self.assertEqual(offered, [[], []])
        [entry] = self.ledger()["lessons"]
        self.assertEqual(entry["signature"], WAIT_SIGNATURE)

    def test_a_private_repository_name_never_enters_the_ledger(self):
        judge = ScriptedJudge()
        real = judge.judge
        judge.judge = lambda c, k: real(c, k)._replace(description="Waited in ACME-ledger.")
        self.write_session(blocked_session())

        report = self.run_pass(judge=judge, history=StandInHistory(names=["acme-ledger"]))

        self.assertEqual((self.ledger()["lessons"], report.coverage["not_judged"]), ([], 1))

    def test_a_known_lesson_keeps_its_description_so_a_leaking_repeat_still_counts(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.run_pass()
        self.write_session(blocked_session(cwd="/srv/work/beta", start=4000))
        judge = ScriptedJudge()
        real = judge.judge
        judge.judge = lambda c, k: real(c, k)._replace(description="Slept in Beta.")

        report = self.run_pass(judge=judge, now=self.LATER)

        self.assertEqual((report.coverage["not_judged"], report.proposals), (0, ["L-0001"]))
        [entry] = self.ledger()["lessons"]
        self.assertNotIn("Beta", entry["description"])

    def carried_candidate(self, edit=lambda excerpt: None):
        """The Candidate a second Pass judges after the first Pass's call on
        it failed, with its Evidence line's excerpt edited in between."""
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        first = self.run_pass(judge=ScriptedJudge(fail_judge_on="Blocked: sleep"))
        path = os.path.join(self.store, "evidence", first.pass_id + ".jsonl")
        with open(path, encoding="utf-8") as f:
            [line] = [json.loads(line) for line in f if line.strip()]
        edit(line["excerpt"])
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
        self.run_pass(now=self.LATER)
        [candidate] = self.judge.judged
        return candidate

    def test_a_carried_candidate_keeps_what_the_agent_was_asked(self):
        self.assertIn("build the thing", self.carried_candidate().asked)

    def test_a_carried_candidate_from_before_evidence_held_the_request_is_still_judged(self):
        self.assertEqual(self.carried_candidate(lambda e: e.pop("asked")).asked, "")


class ProposalTests(PassTestCase):
    """Proposals as the spec draws them: the Judge's match finds a covering
    rule, its draft returns the Rung, change, proof and any removal, and the
    size budget holds the workflow file. The invented workflow file sits at
    its budget, so any Proposal that adds to it must name a removal."""

    def setUp(self):
        super().setUp()
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(blocked_session(cwd="/srv/work/beta", start=30))

    def section(self, body, heading):
        start = body.index("## %s\n" % heading)
        end = body.find("\n## ", start + 1)
        return body[start:end if end >= 0 else None]

    def test_a_proposal_shows_every_part_and_the_proof_its_rung_needs(self):
        draft = judges.Proposal("note", "Say in the waiting bullet to poll, never sleep.",
                                "A routing eval case where the agent must wait on a build.",
                                "Shorten the relay paragraph by one sentence.", 60)
        self.run_pass(judge=ScriptedJudge(draft=draft))

        [(_, body)] = self.tracker.posts
        proposal = self.section(body, "New Proposals")
        for part in ("### L-0001: Slept in the shell and then polled",
                     "- Sessions: 2", "- Rung: note",
                     "- Change: Say in the waiting bullet to poll, never sleep.",
                     "- Proof: A routing eval case where the agent must wait on a build. "
                     "(a note or skill edit needs a new routing eval case that fails before "
                     "the change and passes after)",
                     "full routing eval run with no Regression",
                     "- Removes: Shorten the relay paragraph by one sentence."):
            self.assertIn(part, proposal)
        self.assertEqual(len(self.judge.drafts), 1)

    def test_the_proof_named_matches_the_rung(self):
        for rung, needed in judges.PROOF_FOR_RUNG.items():
            with self.subTest(rung):
                shutil.rmtree(self.store)
                trust_the_judge(self.store)
                self.run_pass(judge=ScriptedJudge(draft=judges.Proposal(rung, "c.", "p.", "")))
                [(_, body)] = self.tracker.posts
                self.assertIn("- Rung: %s\n" % rung, body)
                self.assertIn("- Proof: p. (%s)" % needed, body)
                self.assertIn("full routing eval run with no Regression", body)

    def test_a_short_rung_name_in_the_draft_reply_shows_as_the_canonical_rung(self):
        judge = ScriptedJudge()
        judge.draft = lambda *args, **kwargs: judges.parse_proposal(
            '{"rung": "invariant", "change": "Add an invariant on waiting.", '
            '"proof": "A routing eval case.", "removal": "", "adds": 0}')
        self.run_pass(judge=judge)

        [(_, body)] = self.tracker.posts
        self.assertIn("- Rung: changeable-software invariant\n", body)
        self.assertEqual(self.ledger()["lessons"][0]["proposal_rung"],
                         "changeable-software invariant")

    def test_match_reads_the_workflow_file_the_skills_and_the_checks(self):
        self.run_pass()

        [(lesson, rules)] = self.judge.matched
        self.assertEqual(lesson, "L-0001")
        self.assertEqual(rules.workflow, WORKFLOW_TEXT)
        self.assertEqual(list(rules.skills), ["sample-skill"])
        self.assertEqual(rules.checks, ["10-sample.sh"])

    def test_a_covered_lesson_is_proposed_a_rung_higher_not_as_a_second_note(self):
        self.run_pass(judge=ScriptedJudge(covering=COVERED))

        [(_, covering, earlier, _)] = self.judge.drafts
        self.assertEqual((covering, earlier), (COVERED, None))
        [(_, body)] = self.tracker.posts
        self.assertIn("- Rung: check or lint rule", body)
        self.assertIn("- Moves up from the note that covers it now: the workflow's bullet on "
                      "waiting in the shell", body)
        [entry] = self.ledger()["lessons"]
        self.assertEqual((entry["status"], entry["covering_rule"]),
                         ("proposed", COVERED.rule))

    def test_a_lesson_covered_by_a_check_is_debt_with_no_draft(self):
        covering = judges.Covering("the shell-wait check", "check or lint rule")
        self.run_pass(judge=ScriptedJudge(covering=covering))

        self.assertEqual(self.judge.drafts, [])
        [(_, body)] = self.tracker.posts
        self.assertIn("## New Proposals\n\nNone this Pass.", body)
        self.assertIn("Debt because %s." % ledgers.NO_HIGHER_RUNG, self.section(body, "Debt"))
        [entry] = self.ledger()["lessons"]
        self.assertEqual((entry["status"], entry["debt_reason"]), ("debt", ledgers.NO_HIGHER_RUNG))

    def test_a_lesson_with_no_possible_proof_is_debt_listed_with_no_rung(self):
        self.run_pass(judge=ScriptedJudge(draft=None))

        [(_, body)] = self.tracker.posts
        debt = self.section(body, "Debt")
        self.assertIn("- L-0001: Slept in the shell and then polled, which a hook blocks. "
                      "Debt because no proof can be written.", debt)
        self.assertNotIn("Rung", debt.replace(ledgers.NO_HIGHER_RUNG, ""))
        self.assertNotIn("L-0001", self.section(body, "New Proposals"))
        [entry] = self.ledger()["lessons"]
        self.assertEqual((entry["status"], entry["debt_reason"]), ("debt", ledgers.NO_PROOF))

    def test_a_draft_over_the_budget_with_no_removal_is_asked_once_more(self):
        first = judges.Proposal("note", "Add a waiting bullet.", "A routing eval case.", "", 80)
        second = first._replace(removal="Drop the second relay example.")
        self.run_pass(judge=ScriptedJudge(draft=[first, second]))

        self.assertEqual([d[3] for d in self.judge.drafts], [False, True])
        [(_, body)] = self.tracker.posts
        self.assertIn("- Removes: Drop the second relay example.", body)
        size = len(WORKFLOW_TEXT.encode())
        self.assertIn("- Workflow file: adds about 80 bytes; %d bytes, size budget %d"
                      % (size, size), body)
        self.assertEqual(self.ledger()["lessons"][0]["status"], "proposed")

    def test_a_draft_that_still_names_no_removal_becomes_debt_with_that_reason(self):
        first = judges.Proposal("note", "Add a waiting bullet.", "A routing eval case.", "", 80)
        self.run_pass(judge=ScriptedJudge(draft=[first, first, first]))

        self.assertEqual(len(self.judge.drafts), 2)
        [(_, body)] = self.tracker.posts
        self.assertIn("## New Proposals\n\nNone this Pass.", body)
        self.assertIn("Debt because %s." % ledgers.NO_REMOVAL, self.section(body, "Debt"))
        [entry] = self.ledger()["lessons"]
        self.assertEqual((entry["status"], entry["debt_reason"]), ("debt", ledgers.NO_REMOVAL))

    def test_a_draft_that_fits_the_budget_needs_no_removal(self):
        invented_repo(self.repo, budget=len(WORKFLOW_TEXT.encode()) + 100)
        draft = judges.Proposal("note", "Add a waiting bullet.", "A routing eval case.", "", 80)
        self.run_pass(judge=ScriptedJudge(draft=draft))

        self.assertEqual(len(self.judge.drafts), 1)
        self.assertEqual(self.ledger()["lessons"][0]["status"], "proposed")

    def test_a_draft_that_adds_nothing_needs_no_removal(self):
        self.run_pass(judge=ScriptedJudge(draft=judges.Proposal("eval case or test", "c.",
                                                                "p.", "")))
        self.assertEqual(len(self.judge.drafts), 1)
        self.assertNotIn("Workflow file:", self.tracker.posts[0][1])


def minute_of(when):
    """The `start` minute that puts an invented session at that time."""
    return int((when - (NOW - datetime.timedelta(days=2))).total_seconds() // 60)


DAY = datetime.timedelta(days=1)
HOUR = datetime.timedelta(hours=1)
NOTE_DRAFT = judges.Proposal("note", "Say in the waiting bullet to poll.",
                             "A routing eval case that waits on a build.", "", 0)
TEST_DRAFT = judges.Proposal("eval case or test", "Add an eval case that waits on a build.",
                             "The case itself.", "", 0)
CHECK_DRAFT = judges.Proposal("check or lint rule", "Add a check that flags a shell wait.",
                              "The check's own test.", "", 0)


def landing(at, lesson="L-0001", sha="c0ffee12345678900000000000000000000000ab"):
    return commits.Commit(sha, at, {"Lesson": lesson, "Fix-rounds": "0"})


class LifecycleTests(PassTestCase):
    """Rulings and whether a fix held. Pass 1 (at NOW) proposes L-0001 in
    issue-1; each later Pass runs a week after the one before."""

    def setUp(self):
        super().setUp()
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(blocked_session(cwd="/srv/work/beta", start=30))

    def first_pass(self, draft=NOTE_DRAFT):
        self.run_pass(judge=ScriptedJudge(draft=draft))
        self.assertEqual(self.ledger()["lessons"][0]["status"], "proposed")

    def week(self, n):
        return NOW + n * 7 * DAY

    def later_pass(self, n, rulings=None, found=(), draft=CHECK_DRAFT, judge=None):
        self.history = StandInHistory(found)
        self.run_pass(judge=judge or ScriptedJudge(draft=draft),
                      tracker=StandInTracker(rulings=rulings), now=self.week(n))
        [(_, body)] = self.tracker.posts
        return body, self.ledger()["lessons"][0]

    def recur(self, *when):
        for i, at in enumerate(when):
            self.write_session(blocked_session(cwd="/srv/work/r%d" % i, start=minute_of(at)))

    section = ProposalTests.section

    def land(self, draft=NOTE_DRAFT):
        """Pass 1 proposes; pass 2 reads the ticket and the landing commit,
        made a day after pass 1."""
        self.first_pass(draft)
        ticket = {"issue-1": Ruling(False, {"L-0001": "ticket-7"})}
        return self.later_pass(1, rulings=ticket, found=[landing(NOW + DAY)])

    def test_a_ticket_naming_the_lesson_makes_it_approved_and_it_waits_to_land(self):
        self.first_pass()
        body, entry = self.later_pass(1, rulings={"issue-1": Ruling(False, {"L-0001": "t-9"})})

        self.assertEqual(self.tracker.asked, ["issue-1"])
        self.assertEqual((entry["status"], entry["ticket"]), ("approved", "t-9"))
        self.assertIn("- L-0001: Slept in the shell and then polled, which a hook blocks. (T-9)",
                      self.section(body, "Proposals approved and waiting to land"))
        self.assertIn("None.", self.section(body, "Proposals waiting on a ruling"))
        self.assertEqual(self.judge.drafts, [])

    def test_a_closed_issue_with_no_ticket_rejects_it_for_good(self):
        self.first_pass()
        _, entry = self.later_pass(1, rulings={"issue-1": Ruling(True, {"L-0009": "t-1"})})
        self.assertEqual(entry["status"], "rejected")

        self.recur(self.week(1) + DAY, self.week(1) + 2 * DAY)
        body, entry = self.later_pass(2)
        self.assertEqual(entry["status"], "rejected")
        self.assertEqual((self.judge.matched, self.judge.drafts), ([], []))
        self.assertEqual(self.tracker.asked, [])
        self.assertIn("## New Proposals\n\nNone this Pass.", body)
        self.assertNotIn("L-0001", body)

    def test_a_proposal_in_an_open_issue_stays_proposed_and_waits(self):
        self.first_pass()
        self.recur(NOW + DAY, NOW + 2 * DAY)
        body, entry = self.later_pass(1)

        self.assertEqual((entry["status"], entry["pass_issue"]), ("proposed", "issue-1"))
        self.assertEqual(self.judge.drafts, [])
        self.assertIn("- L-0001: Slept in the shell and then polled, which a hook blocks. (ISSUE-1)",
                      self.section(body, "Proposals waiting on a ruling"))
        self.assertNotIn("L-0001", self.section(body, "New Proposals"))

    def test_the_sections_come_in_the_spec_order(self):
        self.first_pass()
        body, _ = self.later_pass(1)
        order = ["Scoreboard", "New Proposals", "Proposals waiting on a ruling",
                 "Proposals approved and waiting to land", "Fixes that did not hold",
                 "Harness faults", "Project-specific Lessons", "Debt", "Coverage"]
        self.assertEqual([body.index("## %s\n" % h) for h in order],
                         sorted(body.index("## %s\n" % h) for h in order))

    def test_a_commit_carrying_the_lesson_line_lands_it_with_rung_and_commit(self):
        body, entry = self.land()

        self.assertEqual(self.history.since, [None])
        self.assertEqual((entry["status"], entry["fix_rung"], entry["fix_commit"],
                          entry["landed_at"]),
                         ("landed", "note", landing(NOW).sha, (NOW + DAY).isoformat()))
        self.assertIn("None.", self.section(body, "Proposals approved and waiting to land"))

    def test_a_fix_commit_dated_before_the_last_pass_still_lands(self):
        # A fast-forward landing keeps the build's committer date.
        self.first_pass()
        ticket = {"issue-1": Ruling(False, {"L-0001": "ticket-7"})}
        _, entry = self.later_pass(1, rulings=ticket, found=[landing(NOW - DAY)])
        self.assertEqual((entry["status"], entry["landed_at"]),
                         ("landed", (NOW - DAY).isoformat()))

    def test_a_commit_for_a_lesson_with_no_ticket_does_not_land_it(self):
        self.first_pass()
        _, entry = self.later_pass(1, found=[landing(NOW + DAY)])
        self.assertEqual((entry["status"], entry["fix_commit"]), ("proposed", None))

    def test_four_quiet_passes_since_landing_make_it_held(self):
        self.land()
        self.recur(self.week(1) + DAY)  # one session after landing is not enough
        for n in (2, 3):
            _, entry = self.later_pass(n)
            self.assertEqual(entry["status"], "landed")
        _, entry = self.later_pass(4)
        self.assertEqual((entry["status"], entry["after_fix"]), ("held", 1))
        self.assertEqual(self.judge.drafts, [])

    def test_two_sessions_after_landing_make_it_not_hold_and_it_is_proposed_higher(self):
        self.first_pass()
        ticket = {"issue-1": Ruling(False, {"L-0001": "ticket-7"})}
        # One session began before the landing commit, two after it.
        self.recur(NOW + DAY / 2, NOW + 2 * DAY, NOW + 3 * DAY)
        body, entry = self.later_pass(1, rulings=ticket, found=[landing(NOW + DAY)],
                                      draft=TEST_DRAFT)

        self.assertEqual([(d[0], d[2]) for d in self.judge.drafts], [("L-0001", "note")])
        self.assertEqual((entry["status"], entry["proposal_rung"], entry["after_fix"],
                          entry["pass_issue"], entry["ticket"]),
                         ("proposed", "eval case or test", 2, "issue-1", None))
        new = self.section(body, "New Proposals")
        self.assertIn("- Rung: eval case or test", new)
        self.assertIn("- Proposed again: its note fix in commit c0ffee123456 did not hold.", new)
        self.assertIn("- L-0001: Slept in the shell", self.section(body, "Fixes that did not hold"))

        # Approved again, the old fix commit does not land it; only a new one does.
        ticket = {"issue-1": Ruling(False, {"L-0001": "ticket-8"})}
        _, entry = self.later_pass(2, rulings=ticket, found=[landing(NOW + DAY)])
        self.assertEqual(entry["status"], "approved")
        _, entry = self.later_pass(3, found=[landing(NOW + DAY),
                                             landing(self.week(2) + DAY, sha="d" * 40)])
        self.assertEqual((entry["status"], entry["fix_rung"], entry["fix_commit"],
                          entry["after_fix"], entry["fix_commits"]),
                         ("landed", "eval case or test", "d" * 40, 0,
                          [landing(NOW).sha, "d" * 40]))

    def test_a_held_fix_that_recurs_does_not_hold(self):
        self.land()
        for n in (2, 3, 4):
            _, entry = self.later_pass(n)
        self.assertEqual(entry["status"], "held")
        self.recur(self.week(4) + DAY, self.week(4) + 2 * DAY)
        body, entry = self.later_pass(5, draft=TEST_DRAFT)
        self.assertEqual((entry["status"], entry["proposal_rung"]),
                         ("proposed", "eval case or test"))

    def test_a_fix_that_was_already_a_check_gets_no_proposal_and_is_listed(self):
        self.land(draft=CHECK_DRAFT)
        self.recur(self.week(1) + DAY, self.week(1) + 2 * DAY)
        body, entry = self.later_pass(2)

        self.assertEqual((self.judge.matched, self.judge.drafts), ([], []))
        self.assertEqual((entry["status"], entry["debt_reason"]), ("did not hold", None))
        self.assertIn("## New Proposals\n\nNone this Pass.", body)
        listed = self.section(body, "Fixes that did not hold")
        self.assertIn("- L-0001: Slept in the shell", listed)
        self.assertIn("Its fix was already a check or lint rule, so no Rung is higher and "
                      "there is no Proposal; rule on it.", listed)
        self.assertIn("None.", self.section(body, "Debt"))

        # It stays did not hold, listed, in later Passes, and is never drafted.
        body, entry = self.later_pass(3)
        self.assertEqual(entry["status"], "did not hold")
        self.assertEqual(self.judge.drafts, [])
        self.assertIn("L-0001", self.section(body, "Fixes that did not hold"))

    def test_a_did_not_hold_lesson_covered_by_a_check_stays_did_not_hold(self):
        self.land()
        self.recur(self.week(1) + DAY, self.week(1) + 2 * DAY)
        covering = judges.Covering("the shell-wait check", "check or lint rule")
        body, entry = self.later_pass(2, judge=ScriptedJudge(covering=covering))
        self.assertEqual((entry["status"], entry["debt_reason"]), ("did not hold", None))
        self.assertIn("its note fix in commit c0ffee123456: 2. The rule that covers it is "
                      "already a check or lint rule, so no Rung is higher",
                      self.section(body, "Fixes that did not hold"))
        self.assertEqual(self.judge.drafts, [])

    def test_a_did_not_hold_lesson_with_no_proof_becomes_debt(self):
        self.land()
        self.recur(self.week(1) + DAY, self.week(1) + 2 * DAY)
        _, entry = self.later_pass(2, draft=None)
        self.assertEqual((entry["status"], entry["debt_reason"]), ("debt", ledgers.NO_PROOF))

    def saved(self):
        found = {}
        for name in ("ledger.json", "passes.json", "scoreboard.json"):
            with open(os.path.join(self.store, name), "rb") as f:
                found[name] = f.read()
        return found

    def assert_fails_cleanly(self, reason, **kwargs):
        before = self.saved()
        tracker = StandInTracker(**kwargs.pop("tracker", {}))
        with self.assertRaises(passes.PassFailed) as caught:
            self.run_pass(tracker=tracker, now=self.week(1), **kwargs)
        self.assertIn(reason, str(caught.exception))
        self.assertEqual(len(str(caught.exception).splitlines()), 1)
        self.assertEqual(tracker.posts, [])
        self.assertEqual(before, self.saved())

    def test_a_failed_read_of_rulings_fails_the_pass(self):
        self.first_pass()
        self.assert_fails_cleanly("rulings could not be read",
                                  tracker={"fail_rulings": True})

    def test_an_unreadable_repository_fails_the_pass(self):
        self.first_pass()
        self.assert_fails_cleanly("Commit history could not be read",
                                  history=StandInHistory(fail=True))

    def test_a_private_repository_name_never_passes_the_privacy_check(self):
        for name in ("acme-ledger", "Client.Portal", "zz top"):
            with self.subTest(name=name):
                shutil.rmtree(self.store)
                trust_the_judge(self.store)

                class Costly(ScriptedJudge):
                    def judge(self, candidate, known):
                        return super().judge(candidate, known)._replace(costly=True)

                draft = judges.Proposal("check or lint rule", "Check %s's shell." % name.upper(),
                                        "Its own test.", "")
                with self.assertRaises(passes.PassFailed) as caught:
                    self.run_pass(judge=Costly(draft=draft), history=StandInHistory(names=[name]))
                self.assertIn("names a project folder", str(caught.exception))
                self.assertNotIn(name.lower(), str(caught.exception).lower())
                self.assertEqual(self.tracker.posts, [])


def quiet_session(cwd="/srv/work/alpha", start=0):
    """A session with no Candidate in it."""
    return [human("list the files", start, cwd),
            assistant("Here they are.", start + 1, cwd),
            human("thanks", start + 2, cwd)]


def ticket(at, sha, rounds="0", tokens="1000"):
    lines = {}
    if rounds is not None:
        lines["Fix-rounds"] = rounds
    if tokens is not None:
        lines["Ticket-tokens"] = tokens
    return commits.Commit(sha, at, lines)


MONDAY = NOW.replace(hour=0)  # NOW is a Monday; the week before began a week earlier


def earlier_pass(store, run_at):
    """A Pass record holding one earlier Pass, so the next Pass is not the
    first and does not backfill."""
    ledgers.write_json(os.path.join(store, "passes.json"), {"passes": [
        {"id": run_at.strftime("P-%Y%m%dT%H%M%SZ"), "run_at": run_at.isoformat(),
         "issue": "issue-0", "coverage": {"not_judged": 0}}]})


class ScoreboardTests(PassTestCase):
    """Weeks run Monday to Sunday in UTC. NOW is Monday 9 March 2026 at noon,
    so the week of 2 March has ended and the week of 9 March has not. An
    earlier Pass ran ten weeks before, so these Passes do not backfill
    (BackfillTests)."""

    def setUp(self):
        super().setUp()
        earlier_pass(self.store, MONDAY - 70 * DAY)

    def scoreboard(self, body):
        return ProposalTests.section(self, body, "Scoreboard")

    def history_file(self):
        with open(os.path.join(self.store, "scoreboard.json"), encoding="utf-8") as f:
            return {w["week_start"]: w for w in json.load(f)["weeks"]}

    def session_at(self, when, kind=blocked_session, cwd="/srv/work/alpha"):
        self.write_session(kind(cwd=cwd, start=minute_of(when)))

    def body(self, now=NOW, found=()):
        self.run_pass(now=now, history=StandInHistory(found))
        return self.tracker.posts[-1][1]

    def test_an_ended_week_shows_its_three_numbers(self):
        for i in range(2):
            self.session_at(MONDAY - 2 * DAY + i * HOUR, cwd="/srv/work/r%d" % i)
        self.session_at(MONDAY - 3 * DAY, kind=quiet_session)
        found = [ticket(MONDAY - 4 * DAY, "a" * 40, "1", "1000"),
                 ticket(MONDAY - DAY, "b" * 40, "2", "3000")]

        board = self.scoreboard(self.body(found=found))

        self.assertIn("| 2026-03-02 | 0.67 | 1.50 | 2000 |", board)
        self.assertNotIn("Slip)", board)
        self.assertEqual(self.history_file()["2026-03-02"],
                         {"week_start": "2026-03-02", "real_candidates": 2, "sessions_read": 3,
                          "tickets_landed": 2, "fix_rounds": 3, "ticket_tokens": 4000,
                          "estimated": False})

    def test_a_ticket_counts_in_the_week_it_landed_and_only_once(self):
        self.session_at(MONDAY - 2 * DAY)
        found = [ticket(MONDAY - 8 * DAY, "a" * 40, "4", "800"),
                 ticket(MONDAY - DAY, "b" * 40, "1", "500")]
        self.body(found=found)
        self.session_at(MONDAY + DAY + 3 * HOUR)
        self.body(now=NOW + 7 * DAY, found=found + [ticket(MONDAY + DAY, "c" * 40, "0", "200")])

        weeks = self.history_file()
        self.assertEqual([weeks[w]["tickets_landed"] for w in sorted(weeks)], [1, 1, 1])
        self.assertEqual(weeks["2026-03-02"]["fix_rounds"], 1)

    def test_a_pass_run_mid_week_adds_to_the_counts_and_shows_no_part_week(self):
        self.session_at(MONDAY + DAY)
        body = self.body(now=MONDAY + 2 * DAY)
        self.assertNotIn("2026-03-09", self.scoreboard(body))
        self.assertEqual(self.history_file()["2026-03-09"]["sessions_read"], 1)

        self.session_at(MONDAY + 4 * DAY, kind=quiet_session, cwd="/srv/work/beta")
        body = self.body(now=MONDAY + 7 * DAY + HOUR)

        self.assertEqual(self.history_file()["2026-03-09"]["sessions_read"], 2)
        self.assertIn("| 2026-03-09 | 0.50 | n/a | n/a |", self.scoreboard(body))

    def test_a_number_higher_than_the_week_before_is_a_slip(self):
        self.session_at(MONDAY - 2 * DAY)
        self.session_at(MONDAY - 2 * DAY + HOUR, kind=quiet_session, cwd="/srv/work/beta")
        self.session_at(MONDAY + 2 * DAY, cwd="/srv/work/gamma")
        found = [ticket(MONDAY - DAY, "a" * 40, "1", "5000"),
                 ticket(MONDAY + DAY, "b" * 40, "2", "4000")]

        board = self.scoreboard(self.body(now=NOW + 7 * DAY, found=found))

        self.assertIn("| 2026-03-02 | 0.50 | 1.00 | 5000 |", board)
        self.assertIn("| 2026-03-09 | 1.00 (Slip) | 2.00 (Slip) | 4000 |", board)

    def test_a_week_with_nothing_or_a_blank_number_shows_na_and_cannot_slip(self):
        # Week of 23 Feb: sessions and tickets. Week of 2 Mar: no sessions, a
        # ticket with no tokens line. Week of 9 Mar: higher than 23 Feb on
        # every number, but the week before it is n/a.
        self.session_at(MONDAY - 14 * DAY, kind=quiet_session)
        self.session_at(MONDAY + 2 * DAY)
        found = [ticket(MONDAY - 13 * DAY, "a" * 40, "0", "100"),
                 ticket(MONDAY - 6 * DAY, "b" * 40, "x", None),
                 ticket(MONDAY + DAY, "c" * 40, "3", "900")]

        board = self.scoreboard(self.body(now=NOW + 7 * DAY, found=found))

        self.assertIn("| 2026-02-23 | 0.00 | 0.00 | 100 |", board)
        self.assertIn("| 2026-03-02 | n/a | n/a | n/a |", board)
        self.assertIn("| 2026-03-09 | 1.00 | 3.00 | 900 |", board)
        self.assertNotIn("Slip)", board)

    def test_the_history_persists_across_passes_in_the_private_store(self):
        self.session_at(MONDAY - 2 * DAY)
        self.body(found=[ticket(MONDAY - DAY, "a" * 40, "1", "700")])
        self.assertTrue(os.path.exists(os.path.join(self.store, "scoreboard.json")))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "scoreboard.json")))

        board = self.scoreboard(self.body(now=NOW + 7 * DAY))

        self.assertIn("| 2026-03-02 | 1.00 | 1.00 | 700 |", board)
        self.assertIn("| 2026-03-09 | n/a | n/a | n/a |", board)

    def test_before_any_week_has_ended_the_scoreboard_says_so(self):
        self.session_at(MONDAY + DAY)
        board = self.scoreboard(self.body(now=MONDAY + 2 * DAY))
        self.assertIn("No week has ended since the Scoreboard began.", board)

    def test_the_week_boundary_is_monday_midnight_utc(self):
        # Sunday 1 March 23:59 UTC counts in the week of 23 Feb; Monday 2 March
        # 01:00 at +03:00 is Sunday 22:00 UTC, so it counts there too. Monday
        # 2 March 00:00 UTC begins the next week.
        self.session_at(MONDAY - 7 * DAY - datetime.timedelta(minutes=1))
        local = quiet_session(cwd="/srv/work/beta")
        for record in local:
            record["timestamp"] = "2026-03-02T01:00:00.000+03:00"
        self.write_session(local)
        self.session_at(MONDAY - 7 * DAY, kind=quiet_session, cwd="/srv/work/gamma")

        board = self.scoreboard(self.body())

        weeks = self.history_file()
        self.assertEqual(weeks["2026-02-23"]["sessions_read"], 2)
        self.assertEqual(weeks["2026-03-02"]["sessions_read"], 1)
        self.assertIn("| 2026-02-23 | 0.50 | n/a | n/a |", board)
        self.assertIn("| 2026-03-02 | 0.00 | n/a | n/a |", board)

    def test_a_week_already_shown_takes_no_later_counts(self):
        self.session_at(MONDAY - 2 * DAY)
        self.body()
        self.body(now=NOW + 7 * DAY, found=[ticket(MONDAY - DAY, "a" * 40, "5", "900")])
        self.assertEqual(self.history_file()["2026-03-02"]["tickets_landed"], 0)


BACKFILL_START = MONDAY - 56 * DAY  # Monday 12 January 2026, eight full weeks before NOW


def ticket_message(at, sha, text):
    return commits.Message(sha, at, "Invented ticket\n\n%s\n" % text)


class BackfillTests(PassTestCase):
    """The first Pass, with no Pass record, reads the eight full weeks before
    its own as a baseline. NOW is Monday 9 March 2026, so it reads from
    Monday 12 January."""

    def scoreboard(self, body):
        return ProposalTests.section(self, body, "Scoreboard")

    def history_file(self):
        return ScoreboardTests.history_file(self)

    def session_at(self, when, kind=blocked_session, cwd="/srv/work/alpha"):
        self.write_session(kind(cwd=cwd, start=minute_of(when)))

    def test_the_first_pass_reads_eight_ended_weeks_and_nothing_before(self):
        self.session_at(BACKFILL_START - datetime.timedelta(minutes=1), cwd="/srv/work/old")
        self.session_at(BACKFILL_START)
        self.session_at(MONDAY - 35 * DAY, kind=quiet_session, cwd="/srv/work/beta")
        self.session_at(MONDAY + HOUR, cwd="/srv/work/gamma")

        report = self.run_pass()

        self.assertEqual(report.coverage["read"], {"vps": 3})
        weeks = self.history_file()
        self.assertEqual(sorted(weeks)[0], "2026-01-12")
        self.assertEqual(weeks["2026-01-12"]["sessions_read"], 1)
        self.assertEqual(weeks["2026-02-02"]["sessions_read"], 1)
        self.assertEqual([weeks[w]["estimated"] for w in sorted(weeks)], [True] * 8 + [False])
        board = self.scoreboard(self.tracker.posts[0][1])
        self.assertIn("| 2026-01-12 | 1.00 | n/a | n/a |", board)
        self.assertIn("| 2026-02-02 | 0.00 | n/a | n/a |", board)
        self.assertEqual(board.count("\n| 2026-"), 8)

    def test_backfilled_fix_rounds_are_estimated_and_tokens_show_na(self):
        self.session_at(MONDAY - 3 * DAY)
        messages = [
            ticket_message(MONDAY - 4 * DAY, "a" * 40,
                           "Standards review: FAIL, sent back; sent back again; then PASS."),
            ticket_message(MONDAY - 2 * DAY, "b" * 40, "Reviewers: Standards PASS first time."),
            commits.Message("c" * 40, MONDAY - DAY, "Update the notes\n"),
            ticket_message(BACKFILL_START - DAY, "d" * 40, "Standards review: FAIL, sent back."),
            ticket_message(MONDAY + HOUR, "e" * 40, "Standards review: FAIL, sent back.")]
        found = [ticket(MONDAY + HOUR, "e" * 40, "1", "900")]

        self.run_pass(history=StandInHistory(found, messages=messages))

        self.assertEqual(self.history.periods, [(BACKFILL_START, MONDAY)])
        self.assertEqual(len(self.judge.counted), 2)
        board = self.scoreboard(self.tracker.posts[0][1])
        self.assertIn("| 2026-03-02 | 1.00 | 1.00 (estimated) | n/a |", board)
        weeks = self.history_file()
        self.assertEqual(weeks["2026-03-02"],
                         {"week_start": "2026-03-02", "real_candidates": 1, "sessions_read": 1,
                          "tickets_landed": 2, "fix_rounds": 2, "ticket_tokens": None,
                          "estimated": True})
        self.assertEqual((weeks["2026-03-09"]["tickets_landed"],
                          weeks["2026-03-09"]["ticket_tokens"],
                          weeks["2026-03-09"]["estimated"]), (1, 900, False))
        self.assertNotIn("2026-01-05", weeks)

    def test_the_cap_applies_to_each_backfilled_week(self):
        self.write_session(many_blocks(151, WAIT_BLOCK, "/srv/work/alpha",
                                       start=minute_of(MONDAY - 35 * DAY)))
        self.write_session(many_blocks(151, WAIT_BLOCK, "/srv/work/beta",
                                       start=minute_of(MONDAY - 21 * DAY)))

        report = self.run_pass()

        self.assertEqual(len(self.judge.judged), 300)
        self.assertEqual(report.coverage["not_judged"], 2)
        over = [line for line in self.evidence() if "not_judged" in line["judge"]]
        self.assertEqual(len(over), 2)
        self.assertEqual({line["folder"] for line in over}, {"/srv/work/alpha",
                                                             "/srv/work/beta"})

    def test_backfilled_sessions_can_form_lessons(self):
        self.session_at(MONDAY - 49 * DAY, cwd="/srv/work/alpha")
        self.session_at(MONDAY - 14 * DAY, cwd="/srv/work/beta")

        report = self.run_pass()

        self.assertEqual(report.proposals, ["L-0001"])
        [(_, body)] = self.tracker.posts
        self.assertIn("### L-0001", body)
        self.assertIn("Sessions: 2", body)

    def test_a_second_pass_does_not_backfill_again(self):
        self.session_at(MONDAY - 14 * DAY)
        history = StandInHistory(messages=[ticket_message(MONDAY - 13 * DAY, "a" * 40,
                                                          "Reviewers: Standards PASS.")])
        self.run_pass(history=history)
        self.assertEqual(len(self.judge.counted), 1)
        self.session_at(MONDAY - 20 * DAY, cwd="/srv/work/beta")  # began before the last Pass
        self.session_at(MONDAY + 2 * DAY, cwd="/srv/work/gamma")

        report = self.run_pass(now=NOW + 7 * DAY, history=history)

        self.assertEqual(len(history.periods), 1)
        self.assertEqual(self.judge.counted, [])
        self.assertEqual(report.coverage["read"], {"vps": 1})
        self.assertIsNone(report.coverage["backfill"])
        self.assertNotIn("## Baseline", self.tracker.posts[0][1])
        self.assertEqual(self.history_file()["2026-03-09"]["estimated"], False)

    def test_the_first_pass_issue_states_the_backfills_cost(self):
        self.session_at(MONDAY - 14 * DAY)
        self.write_session(corrected_session(cwd="/srv/work/beta",
                                             start=minute_of(MONDAY - 7 * DAY)))
        self.session_at(MONDAY + HOUR, cwd="/srv/work/gamma")
        messages = [ticket_message(MONDAY - 13 * DAY, "a" * 40,
                                   "Reviewers: Standards PASS; Spec PASS.")]

        report = self.run_pass(history=StandInHistory(messages=messages))

        body = self.tracker.posts[0][1]
        self.assertTrue(body.endswith(
            "\n## Cost\n\n- This Pass: 6000 tokens across its Judge calls, cache reads and writes included.\n"
            "- Baseline, paid once by this first Pass: the 8 weeks from "
            "2026-01-12, 2 Judge calls on their Candidates and 1 count rounds calls, one per "
            "ticket commit, 3 Judge calls in all.\n"), body[-400:])
        self.assertLess(body.index("## Coverage"), body.index("## Cost"))
        self.assertNotIn("## Baseline", body)
        self.assertEqual(report.coverage["backfill"],
                         {"from": "2026-01-12", "judge_calls": 2, "count_rounds_calls": 1})

    def test_only_commits_naming_a_review_and_its_verdict_are_tickets(self):
        tickets = ["Reviewers: Standards (model, effort) PASS; Spec PASS.",
                   "Reviews (diff only):\n- Standards: PASS",
                   "Standards review: fail, two blocking, fixed in one round.",
                   "Spec reviewer: no blocking findings.",
                   "Reviewed-by: standards / pass"]
        others = ["Workflow: lean ticket reviews\n\nReviewers read the diff only.",
                  "Plan: review the wave plan next week.",
                  "Checks: no vacuous pass outside a repository.",
                  "Reviews:\n\nnone yet, PASS pending"]
        messages = [ticket_message(MONDAY - (13 - i) * DAY, "%040d" % i, text)
                    for i, text in enumerate(tickets + others)]

        self.run_pass(history=StandInHistory(messages=messages))

        self.assertEqual([m.split("\n\n", 1)[1].strip() for m in self.judge.counted],
                         tickets)

    def test_a_failed_count_or_unreadable_history_fails_the_pass_and_saves_nothing(self):
        class FailingCount(ScriptedJudge):
            def __init__(self, answer):
                super().__init__()
                self.answer = answer

            def count_rounds(self, message):
                if isinstance(self.answer, Exception):
                    raise self.answer
                return self.answer

        message = [ticket_message(MONDAY - 13 * DAY, "a" * 40, "Reviewers: Standards PASS.")]
        cases = {"a failed call": (FailingCount(judges.JudgeError("scripted")),
                                   StandInHistory(messages=message)),
                 "not a count": (FailingCount("2"), StandInHistory(messages=message)),
                 "a negative count": (FailingCount(-1), StandInHistory(messages=message)),
                 "unreadable": (ScriptedJudge(), StandInHistory(fail_messages=True))}
        self.session_at(MONDAY - 14 * DAY)
        for name, (judge, history) in cases.items():
            with self.subTest(name):
                with self.assertRaises(passes.PassFailed) as caught:
                    self.run_pass(judge=judge, history=history)
                self.assertNotIn("\n", str(caught.exception))
                self.assertEqual(self.tracker.posts, [])
                for saved in ("ledger.json", "passes.json", "scoreboard.json"):
                    self.assertFalse(os.path.exists(os.path.join(self.store, saved)))

    def test_a_hostile_count_reply_never_reaches_the_failure_reason(self):
        class EchoingJudge(ScriptedJudge):
            count_rounds = judges.ClaudeJudge(
                ask=lambda prompt: '{"rounds": "zz-hidden-client /home/someone/x"}').count_rounds

        self.session_at(MONDAY - 14 * DAY)
        with self.assertRaises(passes.PassFailed) as caught:
            self.run_pass(judge=EchoingJudge(), history=StandInHistory(messages=[
                ticket_message(MONDAY - 13 * DAY, "a" * 40, "Reviewers: Standards PASS.")]))
        self.assertIn("count rounds", str(caught.exception))
        for word in ("zz-hidden", "/home/"):
            self.assertNotIn(word, str(caught.exception))

    def test_commit_messages_never_reach_the_issue(self):
        self.session_at(MONDAY - 14 * DAY)
        secret = ("Standards review for zz-hidden-client in /home/someone/zz-hidden-repo: "
                  "PASS after the reviewer sent back the parser change")
        self.run_pass(history=StandInHistory(messages=[
            ticket_message(MONDAY - 13 * DAY, "a" * 40, secret)]))
        body = self.tracker.posts[0][1]
        for word in ("zz-hidden", "/home/", "parser", "Invented ticket"):
            self.assertNotIn(word, body)


class TrustGateTests(PassTestCase):
    """A Pass begins with the trust gate: with no Judge result, one from
    another model, effort, Judge prompt or Filter, or a score under either
    Bar, it fails with the reason, never calls the Judge, and posts and saves
    nothing."""

    def assertRefused(self, *needles):
        self.write_session(blocked_session())
        judge, tracker = ScriptedJudge(), StandInTracker()
        with self.assertRaises(passes.PassFailed) as caught:
            self.run_pass(judge=judge, tracker=tracker)
        reason = str(caught.exception)
        self.assertIn("trust gate", reason)
        for needle in needles:
            self.assertIn(needle, reason)
        self.assertEqual((judge.judged, tracker.posts), ([], []))
        self.assertEqual(sorted(os.listdir(self.store)), [trust.RESULT_FILE])

    def test_a_result_that_clears_both_bars_lets_the_pass_run(self):
        self.write_session(blocked_session())
        self.assertEqual(len(self.run_pass().proposals), 0)
        self.assertEqual(len(self.tracker.posts), 1)

    def test_no_result_is_refused(self):
        os.remove(os.path.join(self.store, trust.RESULT_FILE))
        self.write_session(blocked_session())
        judge, tracker = ScriptedJudge(), StandInTracker()
        with self.assertRaises(passes.PassFailed) as caught:
            self.run_pass(judge=judge, tracker=tracker)
        self.assertIn("no Judge result", str(caught.exception))
        self.assertEqual((judge.judged, tracker.posts), ([], []))
        self.assertEqual(os.listdir(self.store), [])

    def test_a_result_from_another_model_is_refused(self):
        trust_the_judge(self.store, model="another-model")
        self.assertRefused("another-model", judges.JUDGE_MODEL)

    def test_a_result_from_another_effort_is_refused(self):
        trust_the_judge(self.store, effort="low")
        self.assertRefused("effort low", "effort %s" % judges.JUDGE_EFFORT)

    def test_a_result_from_before_a_judge_prompt_change_is_refused(self):
        with mock.patch.object(judges, "JUDGE_PROMPT", judges.JUDGE_PROMPT + "\nBe strict."):
            self.assertRefused("Judge prompt has changed", "enhancer/measure.py")

    def test_real_verdicts_under_their_bar_are_refused(self):
        trust_the_judge(self.store, real_precision=0.59)
        self.assertRefused("59% of its real verdicts", "Bar of 60%")

    def test_marked_mistakes_found_under_their_bar_are_refused(self):
        trust_the_judge(self.store, mistakes_found=0.49)
        self.assertRefused("49% of the marked mistakes", "Bar of 50%")

    def test_an_unreadable_result_is_refused(self):
        with open(os.path.join(self.store, trust.RESULT_FILE), "w") as f:
            f.write("{")
        self.assertRefused("could not be read")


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
        for name in ("ledger.json", "passes.json", "scoreboard.json"):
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

    def test_failed_match_fails_the_pass(self):
        judge = ScriptedJudge()

        def broken(*args):
            raise judges.JudgeError("scripted failure\nsecond line")
        judge.match = broken
        message = self.assert_failed_cleanly(judge=judge, reason="match for L-0001 failed")
        self.assertNotIn("\n", message)

    def test_failed_second_draft_fails_the_pass(self):
        first = judges.Proposal("note", "Add a bullet.", "A routing eval case.", "", 80)
        judge = ScriptedJudge(draft=[first])
        self.assert_failed_cleanly(judge=judge, reason="draft for L-0001 failed")

    def test_a_draft_not_above_the_covering_rule_fails_the_pass(self):
        judge = ScriptedJudge(covering=COVERED, draft=judges.Proposal("note", "c.", "p.", ""))
        self.assert_failed_cleanly(judge=judge, reason="Rung note is not above note")

    def test_a_malformed_scoreboard_history_fails_the_pass_cleanly(self):
        path = os.path.join(self.store, "scoreboard.json")
        for weeks in (5, [5], [None], [{"week_start": "2026-03-02"}],
                      [dict(week_start="2026-03-03", real_candidates=0, sessions_read=1,
                            tickets_landed=0, fix_rounds=0, ticket_tokens=0,
                            estimated=False)],
                      [dict(week_start="2026-03-02", real_candidates="1", sessions_read=1,
                            tickets_landed=0, fix_rounds=None, ticket_tokens=0,
                            estimated=False)]):
            with self.subTest(weeks=weeks):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({"weeks": weeks}, f)
                self.before = self.store_files()
                message = self.assert_failed_cleanly(
                    reason="the private store could not be read: the Scoreboard history "
                           "is malformed")
                self.assertNotIn("\n", message)

    def test_rules_that_cannot_be_read_fail_the_pass(self):
        os.remove(os.path.join(self.repo, repo_rules.BUDGET_FILE))
        self.assert_failed_cleanly(reason="the workflow's rules could not be read")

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
            "request": ("Teach agents to build the thing and tell me when it is done.",
                        "consecutive words from a transcript excerpt"),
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

    def test_every_judge_written_part_of_a_proposal_passes_the_privacy_check(self):
        # Hostile invented names and paths in each field the Judge writes.
        hostile = {"home path": ("/home/zorblax/secret-plans/notes.md",
                                 "path under a home directory"),
                   "tilde path": ("~/.config/zorblax/token.txt", "path under a home directory"),
                   "folder": ("the Beta repository's build", "names a project folder"),
                   "key": ("ghp_" + "Zq9" * 12, "shaped like a key or token")}
        plain = judges.Proposal("check or lint rule", "Add a check.", "Its own test.", "", 0)
        for field in ("change", "proof", "removal", "rule"):
            for name, (text, reason) in hostile.items():
                with self.subTest(field=field, name=name):
                    if field == "rule":
                        judge = ScriptedJudge(covering=judges.Covering(text, "note"),
                                              draft=plain)
                    else:
                        judge = ScriptedJudge(draft=plain._replace(**{field: text}))
                    message = self.assert_failed_cleanly(judge=judge, reason=reason)
                    self.assertNotIn(text, message)


def tree(root, leave_out=()):
    """{path: (size, mtime)} of every file and folder under root, outside the
    paths in leave_out."""
    found = {}
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if os.path.join(folder, d) not in leave_out]
        for name in dirs + files:
            path = os.path.join(folder, name)
            if path not in leave_out:
                info = os.lstat(path)
                found[path] = (info.st_size, info.st_mtime_ns)
    return found


class CostTests(PassTestCase):
    """The issue states what this Pass's Judge calls cost in tokens."""

    def cost(self, body):
        return body.split("\n## Cost\n\n")[1]

    def test_the_issue_states_the_tokens_its_judge_calls_used(self):
        earlier_pass(self.store, NOW - 7 * DAY)
        self.write_session(blocked_session(cwd="/srv/work/alpha", start=minute_of(NOW - DAY)))
        self.write_session(blocked_session(cwd="/srv/work/beta",
                                           start=minute_of(NOW - DAY) + 30))

        report = self.run_pass()

        # Two judge calls, then one match and one draft for the new Lesson.
        self.assertEqual(self.cost(self.tracker.posts[0][1]),
                         "- This Pass: 4000 tokens across its Judge calls, cache reads and writes included.\n")
        self.assertEqual(report.coverage["tokens"], 4000)

    def test_only_this_passs_calls_count(self):
        earlier_pass(self.store, NOW - 7 * DAY)
        judge = ScriptedJudge()
        judge.tokens = 123456  # what the same Judge used before this Pass

        self.run_pass(judge=judge)

        self.assertEqual(self.cost(self.tracker.posts[0][1]),
                         "- This Pass: 0 tokens across its Judge calls, cache reads and writes included.\n")

    def test_a_judge_that_reports_no_usage_is_named_as_such(self):
        earlier_pass(self.store, NOW - 7 * DAY)
        judge = ScriptedJudge()
        del judge.tokens

        report = self.run_pass(judge=judge)

        self.assertEqual(self.cost(self.tracker.posts[0][1]),
                         "- This Pass: the Judge did not report its token use.\n")
        self.assertIsNone(report.coverage["tokens"])


def evidence_file(store, run_at, text='{"invented": true}\n'):
    folder = os.path.join(store, "evidence")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, run_at.strftime("P-%Y%m%dT%H%M%SZ") + ".jsonl")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


class RetentionTests(PassTestCase):
    """A Pass deletes Evidence older than 90 days by its own clock, once it has
    posted; the ledger, Pass record and Scoreboard history stay."""

    LATER = NOW + 7 * DAY

    def setUp(self):
        super().setUp()
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.run_pass()  # the first Pass: ledger, Pass record, Scoreboard history
        self.old = evidence_file(self.store, self.LATER - 90 * DAY - HOUR)
        self.edge = evidence_file(self.store, self.LATER - 90 * DAY)
        self.young = evidence_file(self.store, self.LATER - 89 * DAY)
        self.other = os.path.join(self.store, "evidence", "notes.txt")
        with open(self.other, "w") as f:
            f.write("not a Pass's Evidence\n")

    def test_evidence_older_than_90_days_goes_and_the_rest_stays(self):
        self.run_pass(now=self.LATER)

        self.assertFalse(os.path.exists(self.old))
        for path in (self.edge, self.young, self.other):
            self.assertTrue(os.path.exists(path), path)
        for name in ("ledger.json", "passes.json", "scoreboard.json", trust.RESULT_FILE):
            self.assertTrue(os.path.exists(os.path.join(self.store, name)), name)
        with open(os.path.join(self.store, "passes.json")) as f:
            self.assertEqual(len(json.load(f)["passes"]), 2)

    def test_a_later_pass_deletes_what_has_aged_since(self):
        self.run_pass(now=self.LATER)
        self.run_pass(now=self.LATER + 2 * DAY)

        kept = sorted(os.listdir(os.path.join(self.store, "evidence")))
        # Passes that found no Candidate wrote no Evidence.
        self.assertEqual(kept, ["P-20260309T120000Z.jsonl", "notes.txt"])

    def test_a_failed_pass_deletes_no_evidence(self):
        with self.assertRaises(passes.PassFailed):
            self.run_pass(tracker=StandInTracker(fail=True), now=self.LATER)

        for path in (self.old, self.edge, self.young):
            self.assertTrue(os.path.exists(path), path)


class WriteScopeTests(PassTestCase):
    """A Pass writes only inside the private store: not the sessions it reads,
    not the repository whose rules it reads."""

    def test_a_pass_changes_nothing_outside_the_store(self):
        self.write_session(blocked_session(cwd="/srv/work/alpha"))
        self.write_session(corrected_session(cwd="/srv/work/beta", start=30))
        before = tree(self.root, {self.store})
        repo_before = tree(REPO, {os.path.join(REPO, ".claude")})

        self.run_pass()
        self.run_pass(now=NOW + 7 * DAY)

        self.assertEqual(tree(self.root, {self.store}), before)
        self.assertEqual(tree(REPO, {os.path.join(REPO, ".claude")}), repo_before)


if __name__ == "__main__":
    unittest.main()
