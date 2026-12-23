"""Tests for the Enhancer's adapters and edges, beside the Pass seam tests.

The VPS Session source's contract from raw transcript records to normalised
turns; the privacy check's boundaries; the real Judge's prompts, reply parsing
and CLI route, with a stand-in `claude` on PATH so no model is called; the
rules read from the repository and checks/27-size-budget.sh, run on a small
root; the Tracker's rulings through a stand-in `gh`; the Commit history over
invented local repositories; and the command line, including a dry run that writes the issue to a
file.

Every session, command and message here is invented.
"""
import datetime
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

from enhancer import candidates  # noqa: E402
from enhancer import commits  # noqa: E402
from enhancer import judge as judges  # noqa: E402
from enhancer import privacy  # noqa: E402
from enhancer import rules as repo_rules  # noqa: E402
from enhancer import run as cli  # noqa: E402
from enhancer import sessions  # noqa: E402
from enhancer import tracker as trackers  # noqa: E402
from test_enhancer_pass import (NOW, WAIT_BLOCK, WORKFLOW_TEXT, assistant,  # noqa: E402
                                blocked_session, denial, human, invented_repo,
                                subagent_records, tree, trust_the_judge)

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as log:
    log.write(json.dumps({"args": args, "cwd": os.getcwd()}) + "\n")
if '"covered"' in prompt:
    reply = {"covered": False}
elif '"rung"' in prompt:
    reply = {"rung": "check or lint rule", "change": "Add a check for shell waits.",
             "proof": "The check's own test.", "removal": "", "adds": 0, "no_proof": False}
else:
    reply = {"verdict": "real", "description": "Waited in the shell.",
             "signature": "waited in the shell", "scope": "cross-repo", "costly": False}
usage = {"input_tokens": 100, "cache_creation_input_tokens": 20,
         "cache_read_input_tokens": 300, "output_tokens": 50}  # 470 invented tokens a call
print(json.dumps({"result": "```json\n" + json.dumps(reply) + "\n```", "is_error": False,
                  "usage": usage}))
'''
CALL_TOKENS = 470


class TempTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="enhancer-test-")
        self.addCleanup(shutil.rmtree, self.root)

    def write_transcript(self, records, name="0001.jsonl"):
        path = os.path.join(self.root, "projects", "proj", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(r) + "\n" for r in records))
        return path

    def fake_gh(self, state="OPEN"):
        bin_dir = os.path.join(self.root, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        path = os.path.join(bin_dir, "gh")
        with open(path, "w") as f:
            f.write(FAKE_GH)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        self.log = os.path.join(self.root, "gh.log")
        env = {"PATH": bin_dir + os.pathsep + os.environ["PATH"], "FAKE_GH_LOG": self.log,
               "FAKE_GH_STATE": state}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_claude(self):
        bin_dir = os.path.join(self.root, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        path = os.path.join(bin_dir, "claude")
        with open(path, "w") as f:
            f.write(FAKE_CLAUDE)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        log = os.path.join(self.root, "claude.log")
        env = {"PATH": bin_dir + os.pathsep + os.environ["PATH"], "FAKE_CLAUDE_LOG": log}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        return log



class VpsSessionsContractTests(TempTestCase):
    def test_raw_records_become_normalised_turns(self):
        records = blocked_session(cwd="/srv/work/alpha")
        records.insert(1, {"type": "attachment", "timestamp": records[0]["timestamp"]})
        records.insert(1, {"type": "user", "isMeta": True, "cwd": "/srv/work/alpha",
                           "message": {"role": "user", "content": "meta"}})
        self.write_transcript(records)

        reading = sessions.VpsSessions(os.path.join(self.root, "projects")).read(None)

        [session] = reading.sessions
        self.assertEqual((reading.kind, reading.skipped, reading.unreadable), ("vps", 0, 0))
        self.assertEqual(session.ref, sessions.SessionRef("vps", "0001"))
        self.assertEqual(session.folder, "/srv/work/alpha")
        self.assertEqual(session.start, NOW - datetime.timedelta(days=2))
        self.assertEqual([t.speaker for t in session.turns],
                         ["user", "assistant", "tool", "assistant", "user"])
        call = session.turns[1].tool_calls[0]
        self.assertEqual((call["name"], call["input"]["command"]),
                         ("Bash", "make all & sleep 45 && cat build.log"))
        result = session.turns[2].tool_results[0]
        self.assertTrue(result["is_error"])
        [block] = session.turns[2].hook_blocks
        self.assertEqual(block["tool"], "Bash")
        self.assertEqual(block["command"], "make all & sleep 45 && cat build.log")
        self.assertTrue(block["reason"].startswith("Blocked: sleep 45"))
        self.assertNotIn("tool_use_error", block["reason"])

    def test_plain_tool_error_is_not_a_hook_block(self):
        records = blocked_session(reason="Exit code 1\nmake: *** No rule to make target")
        self.write_transcript(records)
        [session] = sessions.VpsSessions(os.path.join(self.root, "projects")).read(None).sessions
        self.assertEqual([t.hook_blocks for t in session.turns if t.hook_blocks], [])
        self.assertEqual(candidates.find_candidates([session]), [])

    def asked(self, *said):
        """What the Filter says the agent was asked, when a person wrote these
        messages in turn and then corrected the agent."""
        cwd = "/srv/work/alpha"
        records = [human(text, i, cwd) for i, text in enumerate(said)]
        records += [assistant("Done, notes rewritten.", 20, cwd),
                    human("no, that is wrong", 21, cwd)]
        path = self.write_transcript(records)
        turns = sessions.read_transcript(path)[2]
        [c] = candidates.thread_candidates(sessions.SessionRef("vps", "s1"), turns)
        return c.asked

    def test_a_correction_carries_the_request_before_the_agents_turn(self):
        self.assertEqual(self.asked("start here", "tidy the notes"), "tidy the notes")
        self.assertEqual(self.asked(), "")

    def test_a_command_with_words_of_its_own_is_a_request(self):
        command = ("<command-message>build</command-message>\n<command-name>/build</command-name>"
                   "\n<command-args>the release notes</command-args>")
        self.assertEqual(self.asked("start here", command), "/build the release notes")

    def test_text_the_cli_wrote_is_not_a_request(self):
        for noise in ("<command-name>/clear</command-name><command-args></command-args>",
                      "<local-command-stdout>ok</local-command-stdout>",
                      "<system-reminder>Be brief.</system-reminder>",
                      "<system-reminder>Be brief.</system-reminder>\n"
                      "<cross-session-message from=\"b\">Done.</cross-session-message>",
                      "<side-sessions-event>A session ended.</side-sessions-event>",
                      "This session is being continued from a previous conversation."):
            with self.subTest(noise=noise):
                self.assertEqual(self.asked("tidy the notes", noise), "tidy the notes")

    def test_a_persons_words_after_a_wrapper_are_still_a_request(self):
        for said, kept in (
                ("<!-- reply -->\n> The old line.\n\nuse the short one",) * 2,
                ("<pasted_content id=\"1\">\na log\n</pasted_content>\nfix this",) * 2,
                ("why does it log <command-name>/x</command-name><command-args>y"
                 "</command-args>?", "why does it log ?"),
                ("<system-reminder>\nBe brief.\n</system-reminder>\ntidy the index",
                 "tidy the index")):
            with self.subTest(said=said):
                self.assertEqual(self.asked("tidy the notes", said), kept)

    def test_a_long_request_is_capped_like_the_other_excerpts(self):
        self.assertEqual(self.asked("word " * 2000), candidates.clip("word " * 2000))

    def test_hook_block_becomes_a_candidate_with_its_context(self):
        self.write_transcript(blocked_session(follow_up="fine, carry on"))
        found = candidates.find_candidates(
            sessions.VpsSessions(os.path.join(self.root, "projects")).read(None).sessions)
        [c] = found
        self.assertEqual((c.signal, c.position), ("hook block", 3))
        self.assertEqual(c.grouping_key, "Bash: Blocked sleep N followed by")
        self.assertIn("Starting the build", c.before)
        self.assertIn("make all", c.before)
        self.assertEqual(c.asked, "please build the thing and tell me when it is done")
        self.assertEqual(c.after, "fine, carry on")

    def test_unreadable_and_temp_sessions_are_counted_not_read(self):
        self.write_transcript(blocked_session(), "good.jsonl")
        self.write_transcript(blocked_session(cwd=os.path.join(self.root, "x")), "temp.jsonl")
        with open(os.path.join(self.root, "projects", "proj", "bad.jsonl"), "w") as f:
            f.write("{not json\n")
        reading = sessions.VpsSessions(os.path.join(self.root, "projects"),
                                       temp_dir=self.root).read(None)
        self.assertEqual(([s.ref.id for s in reading.sessions], reading.skipped,
                          reading.unreadable), (["good"], 1, 1))


    def test_unreadable_files_count_only_when_changed_since_the_last_pass(self):
        folder = os.path.join(self.root, "projects", "proj")
        os.makedirs(folder)
        since = NOW - datetime.timedelta(days=1)
        for name, when in (("old.jsonl", since - datetime.timedelta(days=3)),
                           ("new.jsonl", since + datetime.timedelta(hours=1))):
            path = os.path.join(folder, name)
            with open(path, "w") as f:
                f.write("{not json\n")
            os.utime(path, (when.timestamp(), when.timestamp()))
        reading = sessions.VpsSessions(os.path.join(self.root, "projects")).read(since)
        self.assertEqual(reading.unreadable, 1)


class SignalContractTests(TempTestCase):
    def read(self):
        return sessions.VpsSessions(os.path.join(self.root, "projects")).read(None).sessions

    def test_denials_come_from_the_cli_mark_or_its_refusal_text(self):
        records = blocked_session(cwd="/srv/work/alpha")
        records[2] = denial("call-1", "This command requires approval", 2, "/srv/work/alpha")
        self.write_transcript(records, "marked.jsonl")
        records = blocked_session(cwd="/srv/work/alpha")
        records[2] = denial("call-1", "Permission to use Bash has been denied.", 2,
                            "/srv/work/alpha", kind=None)
        self.write_transcript(records, "unmarked.jsonl")
        records = blocked_session(cwd="/srv/work/alpha")
        records[2] = denial("call-1", "[Tool call interrupted]", 2, "/srv/work/alpha",
                            kind="interrupted")
        self.write_transcript(records, "interrupted.jsonl")

        found = {s.ref.id: [d for t in s.turns for d in t.denials] for s in self.read()}

        self.assertEqual(found["marked"], [{"tool": "Bash",
                                            "command": "make all & sleep 45 && cat build.log",
                                            "reason": "This command requires approval"}])
        self.assertEqual(found["unmarked"][0]["reason"], "Permission to use Bash has been denied.")
        self.assertEqual(found["interrupted"], [])

    def test_subagent_transcripts_are_read_into_their_parent_with_briefs(self):
        parent = self.write_transcript(blocked_session(), "parent.jsonl")
        folder = os.path.join(os.path.splitext(parent)[0], "subagents")
        os.makedirs(folder)
        with open(os.path.join(folder, "agent-a0001.jsonl"), "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in subagent_records(blocked_session())))
        with open(os.path.join(folder, "agent-a0002.jsonl"), "w") as f:
            f.write("{not json\n")

        [session] = self.read()

        [turns] = session.subagents
        self.assertEqual([t.speaker for t in turns],
                         ["brief", "assistant", "tool", "assistant", "brief"])
        self.assertEqual(turns[2].position, "agent-a0001:3")
        self.assertEqual(len(turns[2].hook_blocks), 1)

    def test_denial_grouping_key_keeps_only_vocabulary_and_built_in_tools(self):
        for tool, reason, key in (
                ("Bash", "A variable in this command can't be checked: $ACME_TOKEN",
                 "Bash: denied A variable in this command"),
                ("Bash", "cp in '/srv/acme/x.md' needs approval. The path is outside",
                 "Bash: denied in needs approval The path"),
                ("mcp__acme__lookup", "Permission to use mcp__acme__lookup has been denied.",
                 "mcp tool: denied"),
                ("Bash", "Permission for this action was denied by the auto mode classifier. "
                 "Reason: acme", "Bash: denied by the auto mode classifier"),
                ("AcmeTool", "AcmeCorp says no", "tool: denied no")):
            with self.subTest(reason):
                self.assertEqual(candidates.grouping_key({"tool": tool, "reason": reason},
                                                         denial=True), key)


class PrivacyTests(unittest.TestCase):
    EXCERPT = "one two three four five six seven eight nine ten"

    def test_seven_shared_words_pass_and_eight_refuse(self):
        self.assertEqual(privacy.refusals("one two three four five six seven", [self.EXCERPT],
                                          [], home="/nowhere"), [])
        self.assertEqual(len(privacy.refusals("x One, two three four five six seven eight",
                                              [self.EXCERPT], [], home="/nowhere")), 1)

    def test_folder_names_come_from_working_folders(self):
        names = privacy.folder_names(["/srv/work/alpha", "/home/someone",
                                      "/srv/work/beta/.claude/worktrees/agent-1", "/"],
                                     home="/home/someone")
        self.assertEqual(names, ["alpha", "beta"])
        self.assertEqual(privacy.refusals("alphabet soup", [], names, home="/nowhere"), [])
        self.assertEqual(len(privacy.refusals("in Alpha today", [], names, home="/nowhere")), 1)

    def test_home_paths_and_keys_refuse(self):
        for text in ("see ~/notes", "see /home/someone/x", "see /Users/someone/x",
                     "see /root/x", "in /root.", "see /nowhere/x", "path=/nowhere",
                     "see /var/home/someone/x", "see C:\\Users\\someone\\x",
                     "see c:\\users\\someone", "see $HOME/notes", "see ${HOME}/notes",
                     "see file:///home/someone/x", "see file:///nowhere/x",
                     "ghp_" + "a1" * 12, "token " + "Ab3" * 12):
            with self.subTest(text=text):
                self.assertEqual(len(privacy.refusals(text, [], [], home="/nowhere")), 1)

    def test_words_like_root_are_not_home_paths(self):
        for home in ("/nowhere", "/root"):
            for text in ("rooted in habit", "the root cause", "a /rooted path", "x/root/y",
                         "the /rootfs image", "a /nowhere-else path", "x/nowhere/y",
                         "the $HOMEPAGE setting"):
                with self.subTest(home=home, text=text):
                    self.assertEqual(privacy.refusals(text, [], [], home=home), [])

    def test_plain_issue_text_passes(self):
        text = "### L-0001: Slept in the shell.\n- Rung: check or lint rule\n- Sessions: 6"
        self.assertEqual(privacy.refusals(text, [WAIT_BLOCK], ["alpha"], home="/nowhere"), [])


class RealJudgeTests(TempTestCase):
    def candidate(self):
        return candidates.Candidate("hook block", sessions.SessionRef("vps", "s1"), 3,
                                    "Bash: Blocked sleep", "before text", "block text",
                                    "after text", "")

    def test_judge_prompt_says_what_the_agent_was_asked(self):
        prompt = judges.judge_prompt(self.candidate()._replace(asked="tidy the notes"), [])
        self.assertIn("last asked to do:\n<<<\ntidy the notes\n>>>", prompt)
        prompt = judges.judge_prompt(self.candidate(), [])
        self.assertIn("last asked to do:\n<<<\n(none)\n>>>", prompt)

    def test_judge_prompt_carries_context_and_known_signatures(self):
        prompt = judges.judge_prompt(self.candidate(), [("waited in the shell", "Waited.")])
        for part in ("before text", "block text", "after text", "- waited in the shell: Waited."):
            self.assertIn(part, prompt)

    def test_every_signal_has_its_event_line(self):
        self.assertEqual(set(judges.EVENTS), set(candidates.SIGNALS))

    def test_judge_prompt_names_what_happened_for_each_signal(self):
        for signal, words in (("hook block", "A hook refused"),
                              ("permission denial", "denied one of the agent's tool calls"),
                              ("correction", "may be correcting the agent")):
            with self.subTest(signal):
                prompt = judges.judge_prompt(self.candidate()._replace(signal=signal), [])
                self.assertIn(words, prompt)

    def test_verdict_replies_parse_and_bad_ones_raise(self):
        verdict = judges.parse_verdict('Here:\n```json\n{"verdict": "real", "description": "d", '
                                       '"signature": "s", "scope": "cross-repo", '
                                       '"costly": true}\n```')
        self.assertEqual(verdict, judges.Verdict("real", "d", "s", "cross-repo", True))
        for bad in ("no json", '{"verdict": "maybe", "description": "d", "signature": "s", '
                    '"scope": "cross-repo"}', '{"verdict": "real", "description": "d", '
                    '"signature": "", "scope": "cross-repo"}'):
            with self.subTest(bad=bad), self.assertRaises(judges.JudgeError):
                judges.parse_verdict(bad)

    def test_proposal_replies_parse_and_no_proof_is_none(self):
        self.assertEqual(judges.parse_proposal('{"rung": "note", "change": "c", "proof": "p", '
                                               '"removal": "r", "adds": 40}'),
                         judges.Proposal("note", "c", "p", "r", 40))
        self.assertIsNone(judges.parse_proposal('{"no_proof": true}'))
        for bad in ('{"rung": "a wiki page", "change": "c", "proof": "p", "adds": 0}',
                    '{"rung": "note", "change": "c", "proof": "p", "removal": ""}',
                    '{"rung": "note", "change": "c", "proof": "p", "adds": -3}',
                    '{"rung": "note", "change": "c", "proof": "p", "adds": "40"}',
                    '{"rung": "note", "change": "c", "proof": "p", "adds": true}'):
            with self.subTest(bad=bad), self.assertRaises(judges.JudgeError):
                judges.parse_proposal(bad)

    def test_match_replies_parse_and_bad_ones_raise(self):
        self.assertIsNone(judges.parse_match('{"covered": false}'))
        self.assertEqual(judges.parse_match('{"covered": true, "rule": "the waiting bullet", '
                                            '"rung": "note"}'),
                         judges.Covering("the waiting bullet", "note"))
        for bad in ('{"rule": "r", "rung": "note"}', '{"covered": true, "rung": "note"}',
                    '{"covered": true, "rule": "r", "rung": "a wiki page"}'):
            with self.subTest(bad=bad), self.assertRaises(judges.JudgeError):
                judges.parse_match(bad)

    def test_match_prompt_carries_the_workflow_the_skills_and_the_checks(self):
        rules = repo_rules.load(invented_repo(os.path.join(self.root, "repo")))
        prompt = judges.match_prompt(self.lesson(), rules)
        for part in (WORKFLOW_TEXT, "The skill sample-skill:", "Write the test first.",
                     "The checks: 10-sample.sh", "waited in the shell", '"covered"'):
            self.assertIn(part, prompt)

    def test_count_rounds_prompt_carries_the_message_and_replies_parse(self):
        prompt = judges.count_rounds_prompt("  Invented ticket\n\nReviewed twice.\n")
        self.assertIn("<<<\nInvented ticket\n\nReviewed twice.\n>>>", prompt)
        self.assertIn('{"rounds": 0}', prompt)
        self.assertEqual(judges.parse_rounds('```json\n{"rounds": 2}\n```'), 2)
        for bad in ("none", '{"rounds": -1}', '{"rounds": "2"}', '{"rounds": 1.5}',
                    '{"rounds": true}', '{}', '{"rounds": "zz-hidden-client"}'):
            with self.subTest(bad=bad), self.assertRaises(judges.JudgeError) as caught:
                judges.parse_rounds(bad)
            self.assertNotIn("zz-hidden", str(caught.exception))
        asked = []
        judge = judges.ClaudeJudge(ask=lambda prompt: asked.append(prompt) or '{"rounds": 3}')
        self.assertEqual(judge.count_rounds("Invented ticket"), 3)
        self.assertIn("Invented ticket", asked[0])

    def test_a_short_or_differently_cased_rung_name_becomes_the_canonical_one(self):
        for said, canonical in (("invariant", "changeable-software invariant"),
                                ("  Changeable-Software Invariant ", "changeable-software invariant"),
                                ("NOTE", "note"), ("Lint  Rule", "check or lint rule"),
                                ("check", "check or lint rule"),
                                ("eval case or test", "eval case or test")):
            with self.subTest(said=said):
                reply = json.dumps({"rung": said, "change": "c", "proof": "p", "removal": "",
                                    "adds": 0})
                self.assertEqual(judges.parse_proposal(reply).rung, canonical)
                reply = json.dumps({"covered": True, "rule": "r", "rung": said})
                self.assertEqual(judges.parse_match(reply).rung, canonical)

    def test_an_unknown_or_partial_rung_still_fails(self):
        for said in ("a wiki page", "rule", "test", "or test", "case or test", "or lint rule",
                     "or", "case", "software", "", 3, None, "invariant note"):
            with self.subTest(said=said), self.assertRaises(judges.JudgeError):
                judges.parse_proposal(json.dumps({"rung": said, "change": "c", "proof": "p",
                                                  "removal": "", "adds": 0}))

    def test_draft_and_match_prompts_list_the_exact_rung_names_to_reply_verbatim(self):
        rules = repo_rules.load(invented_repo(os.path.join(self.root, "repo")))
        for prompt in (judges.match_prompt(self.lesson(), rules),
                       judges.draft_prompt(self.lesson(), None, None)):
            for rung in judges.RUNGS:
                self.assertIn('"%s"' % rung, prompt)
            self.assertIn("verbatim", prompt)

    def test_judge_errors_never_carry_a_reply_value(self):
        hostile = "zz-hidden-client /home/zz-secret/path"
        good_verdict = {"verdict": "real", "description": "d", "signature": "s",
                        "scope": "cross-repo"}
        good_draft = {"rung": "note", "change": "c", "proof": "p", "removal": "", "adds": 0}
        cases = [(judges.parse_verdict, dict(good_verdict, verdict=hostile)),
                 (judges.parse_verdict, dict(good_verdict, scope=hostile)),
                 (judges.parse_proposal, dict(good_draft, rung=hostile)),
                 (judges.parse_proposal, dict(good_draft, adds=hostile)),
                 (judges.parse_match, {"covered": True, "rule": "r", "rung": hostile}),
                 (judges.parse_match, {"covered": hostile, "rule": "r", "rung": "note"}),
                 (judges.parse_rounds, {"rounds": hostile})]
        for parse, data in cases:
            with self.subTest(parse=parse.__name__, data=data), \
                    self.assertRaises(judges.JudgeError) as caught:
                parse(json.dumps(data))
            self.assertNotIn("zz-", str(caught.exception))
        with self.assertRaises(judges.JudgeError) as caught:
            judges.parse_verdict('{"verdict": "%s" %s}' % (hostile, hostile))
        self.assertNotIn("zz-", str(caught.exception))

    def test_draft_prompt_names_the_covering_rule_and_asks_again_for_a_removal(self):
        covering = judges.Covering("the waiting bullet", "note")
        first = judges.draft_prompt(self.lesson(), covering, None)
        self.assertIn("the waiting bullet (Rung: note)", first)
        self.assertIn('"adds"', first)
        self.assertNotIn(judges.AGAIN, first)
        self.assertIn(judges.AGAIN, judges.draft_prompt(self.lesson(), None, None, True))

    def lesson(self):
        return {"id": "L-0001", "signature": "waited in the shell",
                "description": "Waited in the shell.", "passes_seen": [{"pass": "P", "sessions": 2}]}

    def test_the_cli_judge_counts_the_tokens_its_calls_used(self):
        self.fake_claude()
        judge = judges.ClaudeJudge()
        self.assertEqual(judge.tokens, 0)
        judge.judge(self.candidate(), [])
        judge.judge(self.candidate(), [])
        self.assertEqual(judge.tokens, 2 * CALL_TOKENS)

    def test_an_ask_that_reports_no_usage_counts_nothing(self):
        judge = judges.ClaudeJudge(ask=lambda prompt: '{"rounds": 3}')
        judge.count_rounds("Invented ticket")
        self.assertEqual(judge.tokens, 0)

    def test_cli_route_uses_the_pinned_model_and_no_tools_from_the_temp_dir(self):
        log = self.fake_claude()
        verdict = judges.ClaudeJudge().judge(self.candidate(), [])
        self.assertEqual(verdict.signature, "waited in the shell")
        with open(log) as f:
            [call] = [json.loads(line) for line in f]
        args = call["args"]
        self.assertEqual(args[args.index("--model") + 1], judges.JUDGE_MODEL)
        self.assertEqual(args[args.index("--effort") + 1], judges.JUDGE_EFFORT)
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", args)
        self.assertTrue(sessions.under(call["cwd"], tempfile.gettempdir()))


class RulesTests(TempTestCase):
    def test_load_reads_the_workflow_its_size_the_budget_skills_and_checks(self):
        repo = invented_repo(os.path.join(self.root, "repo"), budget=500)
        rules = repo_rules.load(repo)
        self.assertEqual(rules, repo_rules.Rules(
            WORKFLOW_TEXT, len(WORKFLOW_TEXT.encode()), 500,
            {"sample-skill": "# Sample skill\n\nWrite the test first.\n"}, ["10-sample.sh"]))

    def test_a_budget_that_is_not_a_number_is_refused(self):
        repo = invented_repo(os.path.join(self.root, "repo"))
        for text in ("", "about 40 KB", "-5", "3.5"):
            with self.subTest(text=text):
                with open(os.path.join(repo, repo_rules.BUDGET_FILE), "w") as f:
                    f.write(text)
                with self.assertRaises(ValueError):
                    repo_rules.load(repo)


class SizeBudgetCheckTests(TempTestCase):
    """checks/27-size-budget.sh, run on a small root through its process boundary."""

    def run_check(self, size, budget):
        root = os.path.join(self.root, "root")
        os.makedirs(os.path.join(root, "workflow"), exist_ok=True)
        with open(os.path.join(root, repo_rules.WORKFLOW_FILE), "w") as f:
            f.write("x" * size)
        if budget is not None:
            with open(os.path.join(root, repo_rules.BUDGET_FILE), "w") as f:
                f.write("%s\n" % budget)
        env = dict(os.environ, REPO_ROOT=root)
        return subprocess.run(["bash", os.path.join(REPO, "checks", "27-size-budget.sh")],
                              env=env, capture_output=True, text=True)

    def test_a_workflow_file_at_the_number_passes(self):
        result = self.run_check(1000, 1000)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_workflow_file_one_byte_over_the_number_fails(self):
        result = self.run_check(1001, 1000)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("over its size budget of 1000 by 1", result.stdout)

    def test_a_number_with_leading_zeros_is_decimal_here_and_in_the_pass(self):
        for size, ok in ((8, True), (9, False)):
            with self.subTest(size=size):
                result = self.run_check(size, "08")
                self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertIn("over its size budget of 8 by 1", result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(repo_rules.load(invented_repo(os.path.join(self.root, "repo"),
                                                       budget="08")).budget, 8)

    def test_a_missing_number_fails_with_one_line_and_no_shell_error(self):
        result = self.run_check(10, None)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "%s: missing\n" % repo_rules.BUDGET_FILE)
        self.assertEqual(result.stderr, "")

    def test_a_missing_or_garbled_number_fails(self):
        for budget in (None, "", "forty", "1000 bytes"):
            with self.subTest(budget=budget):
                if budget is None and os.path.exists(os.path.join(self.root, "root")):
                    shutil.rmtree(os.path.join(self.root, "root"))
                self.assertNotEqual(self.run_check(10, budget).returncode, 0)


FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if args[:2] == ["issue", "view"]:
    print(json.dumps({"state": os.environ.get("FAKE_GH_STATE", "OPEN"),
                      "createdAt": "2026-03-09T12:00:00Z",
                      "url": "https://github.com/acme/tool/issues/5"}))
elif args[:2] == ["issue", "create"]:
    print("https://github.com/acme/tool/issues/9")
elif args[:2] == ["issue", "list"]:
    print(json.dumps([
        {"number": 4, "title": "Older idea L-0002", "body": "", "createdAt": "2026-03-01T00:00:00Z",
         "url": "https://github.com/acme/tool/issues/4"},
        {"number": 5, "title": "Enhancer Pass 2026-03-09", "body": "L-0001 L-0003",
         "createdAt": "2026-03-09T12:00:00Z", "url": "https://github.com/acme/tool/issues/5"},
        {"number": 6, "title": "Poll, never sleep", "body": "Lands L-0001.",
         "createdAt": "2026-03-10T09:00:00Z", "url": "https://github.com/acme/tool/issues/6"},
        {"number": 7, "title": "Enhancer Pass 2026-03-16", "body": "waiting: L-0003",
         "createdAt": "2026-03-16T12:00:00Z", "url": "https://github.com/acme/tool/issues/7"},
        {"number": 8, "title": "Again", "body": "Also L-0001; not XL-0004 or L-0005x",
         "createdAt": "2026-03-17T09:00:00Z", "url": "https://github.com/acme/tool/issues/8"}]))
else:
    sys.exit(3)
'''


class TrackerRulingsTests(TempTestCase):
    def test_a_dry_run_file_reference_is_open_with_no_tickets_and_calls_no_gh(self):
        self.fake_gh()
        self.assertEqual(trackers.GitHubTracker().rulings("file:/tmp/issue.md"),
                         trackers.Ruling(False, {}))
        self.assertFalse(os.path.exists(self.log))

    def test_a_list_that_hits_the_limit_fails_rather_than_miss_a_ticket(self):
        self.fake_gh()
        with mock.patch.object(trackers, "ISSUE_LIMIT", 5):
            with self.assertRaises(trackers.TrackerError):
                trackers.GitHubTracker().rulings("https://github.com/acme/tool/issues/5")

    def test_issues_are_cited_by_number_and_files_not_at_all(self):
        self.assertEqual(trackers.GitHubTracker.short_ref(
            "https://github.com/acme/tool/issues/61"), "#61")
        self.assertEqual(trackers.FileTracker("x").short_ref("file:/tmp/issue.md"), "")

    def calls(self):
        with open(self.log) as f:
            return [json.loads(line) for line in f]

    def test_tickets_are_later_issues_naming_a_lesson_id_but_not_pass_issues(self):
        self.fake_gh()
        ruling = trackers.GitHubTracker().rulings("https://github.com/acme/tool/issues/5")
        self.assertEqual(ruling, trackers.Ruling(False, {
            "L-0001": "https://github.com/acme/tool/issues/6"}))
        calls = self.calls()
        self.assertEqual([c[:2] for c in calls], [["issue", "view"], ["issue", "list"]])
        for call in calls:
            self.assertEqual(call[-2:], ["--repo", "acme/tool"])

    def test_a_closed_issue_reads_closed(self):
        self.fake_gh(state="CLOSED")
        self.assertTrue(trackers.GitHubTracker().rulings(
            "https://github.com/acme/tool/issues/5").closed)

    def test_a_failed_gh_call_is_a_tracker_error(self):
        self.fake_gh()
        with mock.patch.dict(os.environ, {"PATH": os.path.join(self.root, "bin")}):
            os.remove(os.path.join(self.root, "bin", "gh"))
            with self.assertRaises(trackers.TrackerError):
                trackers.GitHubTracker().rulings("https://github.com/acme/tool/issues/5")

    def test_the_dry_run_reads_real_rulings_and_none_for_its_own_files(self):
        class Reader:
            def rulings(self, issue):
                return trackers.Ruling(True, {"L-0001": issue})
        tracker = trackers.FileTracker(os.path.join(self.root, "issue.md"), reader=Reader())
        self.assertEqual(tracker.rulings("file:/tmp/x.md"), trackers.Ruling(False, {}))
        self.assertEqual(tracker.rulings("https://github.com/acme/tool/issues/5").tickets,
                         {"L-0001": "https://github.com/acme/tool/issues/5"})


class GitHistoryTests(TempTestCase):
    """Invented local repositories, read through git."""

    def git(self, repo, *args, when="2026-03-10T09:00:00+00:00"):
        env = dict(os.environ, GIT_AUTHOR_NAME="Tester", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="Tester", GIT_COMMITTER_EMAIL="t@example.invalid",
                   GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when, GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run(["git", "-C", repo] + list(args), env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def make_repo(self, name, branch="main", remote=None):
        repo = os.path.join(self.root, name)
        os.makedirs(repo)
        self.git(repo, "init", "-q", "-b", branch)
        if remote:
            self.git(repo, "remote", "add", "origin", remote)
        return repo

    def commit(self, repo, message, when):
        self.git(repo, "commit", "-q", "--allow-empty", "-m", message, when=when)
        return self.git(repo, "rev-parse", "HEAD")

    def write_list(self, store, lines):
        os.makedirs(store, exist_ok=True)
        with open(os.path.join(store, commits.LIST_FILE), "w") as f:
            f.write("\n".join(lines) + "\n")

    def test_commits_on_main_with_fixed_lines_since_a_time(self):
        repo = self.make_repo("tool-one")
        self.commit(repo, "Old fix\n\nLesson: L-0001", "2026-03-01T09:00:00+00:00")
        sha = self.commit(repo, "Poll instead\n\nFix-rounds: 1\nTicket-tokens: 5000\n"
                          "Lesson: L-0002\n", "2026-03-10T09:00:00+00:00")
        self.commit(repo, "Plain commit", "2026-03-11T09:00:00+00:00")
        self.git(repo, "checkout", "-q", "-b", "side")
        self.commit(repo, "Side\n\nLesson: L-0003", "2026-03-12T09:00:00+00:00")
        other = self.make_repo("tool-two", branch="master")
        self.commit(other, "Mention Lesson: L-0004 inline", "2026-03-10T10:00:00+00:00")

        found = commits.GitHistory([repo, other]).fixed_line_commits(NOW)
        self.assertEqual(found, [commits.Commit(
            sha, datetime.datetime(2026, 3, 10, 9, tzinfo=datetime.timezone.utc),
            {"Fix-rounds": "1", "Ticket-tokens": "5000", "Lesson": "L-0002"})])
        self.assertEqual(len(commits.GitHistory([repo]).fixed_line_commits(None)), 2)

    def test_all_messages_on_main_in_a_period(self):
        repo = self.make_repo("tool-one")
        self.commit(repo, "Before the period", "2026-03-01T09:00:00+00:00")
        first = self.commit(repo, "Plain change\n\nReviewed: approved.",
                            "2026-03-02T00:00:00+00:00")
        self.commit(repo, "At the end, so outside", "2026-03-09T00:00:00+00:00")
        self.git(repo, "checkout", "-q", "-b", "side")
        self.commit(repo, "Side branch", "2026-03-05T09:00:00+00:00")
        other = self.make_repo("tool-two", branch="master")
        second = self.commit(other, "Other\n\nFix-rounds: 1", "2026-03-04T09:00:00+00:00")

        found = commits.GitHistory([repo, other]).all_messages(
            datetime.datetime(2026, 3, 2, tzinfo=datetime.timezone.utc),
            datetime.datetime(2026, 3, 9, tzinfo=datetime.timezone.utc))
        self.assertEqual([(m.sha, m.message.strip()) for m in found],
                         [(first, "Plain change\n\nReviewed: approved."),
                          (second, "Other\n\nFix-rounds: 1")])
        self.assertEqual(found[0].at, datetime.datetime(2026, 3, 2, tzinfo=datetime.timezone.utc))

    def test_all_messages_fails_on_an_unreadable_repository_without_naming_it(self):
        good = self.make_repo("tool-one")
        self.commit(good, "x", "2026-03-10T09:00:00+00:00")
        bad = os.path.join(self.root, "secret-client-gone")
        history = commits.GitHistory([good, bad], private=[good, bad])
        with self.assertRaises(commits.CommitHistoryError) as caught:
            history.all_messages(NOW - datetime.timedelta(days=7), NOW)
        self.assertIn("repository 2 on the list", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))

    def test_a_message_holding_control_characters_parses(self):
        repo = self.make_repo("tool-one")
        self.commit(repo, "Odd \x1e\x1f bytes\n\nLesson: L-0001", "2026-03-10T09:00:00+00:00")
        [found] = commits.GitHistory([repo]).fixed_line_commits(None)
        self.assertEqual(found.lines, {"Lesson": "L-0001"})

    def test_an_unreadable_repository_fails_without_naming_it(self):
        good = self.make_repo("tool-one")
        self.commit(good, "x", "2026-03-10T09:00:00+00:00")
        empty = self.make_repo("secret-client-work")
        for bad in (os.path.join(self.root, "secret-client-gone"), empty, self.root):
            with self.subTest(bad=os.path.basename(bad)):
                history = commits.GitHistory([good, bad], private=[good, bad])
                with self.assertRaises(commits.CommitHistoryError) as caught:
                    history.fixed_line_commits(NOW)
                self.assertIn("repository 2 on the list", str(caught.exception))
                self.assertNotIn("secret", str(caught.exception))
                self.assertNotIn(self.root, str(caught.exception))

    def test_the_list_lives_in_the_store_and_this_repository_is_always_read(self):
        repo = self.make_repo("acme-ledger", remote="git@example.invalid:acme/Client-Portal.git")
        store = os.path.join(self.root, "store")
        self.write_list(store, ["# private repositories", "", repo])
        history = commits.GitHistory.from_store(store, REPO)
        self.assertEqual(history.repos, [repo, REPO])
        self.assertEqual(history.names(), ["Client-Portal", "acme-ledger"])
        self.assertEqual(commits.GitHistory.from_store(self.root, REPO).repos, [REPO])
        self.assertEqual(commits.GitHistory.from_store(self.root, REPO).names(), [])

    def test_a_relative_path_on_the_list_fails(self):
        store = os.path.join(self.root, "store")
        self.write_list(store, ["work/tool"])
        with self.assertRaises(commits.CommitHistoryError):
            commits.GitHistory.from_store(store, REPO)

    def test_names_from_the_list_are_refused_by_the_privacy_check(self):
        repo = self.make_repo("zeta.Works", remote="https://example.invalid/o/omega_app")
        names = commits.GitHistory([repo], private=[repo]).names()
        for text in ("Fixed in ZETA.works today.", "see omega_app", "(Omega_App)"):
            with self.subTest(text=text):
                self.assertTrue(privacy.refusals(text, [], names))
        self.assertEqual(privacy.refusals("zeta works and omega apps", [], names), [])


class CommandLineTests(TempTestCase):
    def test_no_store_is_a_usage_error(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(cli.STORE_ENV, None)
            self.assertEqual(self.quiet_main([]), 2)
        self.assertEqual(self.quiet_main(["--store", os.path.join(REPO, "private")]), 2)
        self.assertFalse(os.path.exists(os.path.join(REPO, "private")))

    def test_dry_run_writes_the_issue_to_a_file_with_the_real_judge_route(self):
        self.fake_claude()
        transcripts = os.path.join(self.root, "projects")
        for name, cwd in (("a.jsonl", "/srv/work/alpha"), ("b.jsonl", "/srv/work/beta")):
            self.write_transcript(blocked_session(cwd=cwd), name)
        out = os.path.join(self.root, "issue.md")
        store = os.path.join(self.root, "store")
        trust_the_judge(store)
        with mock.patch.dict(os.environ, {cli.STORE_ENV: store}):
            status = self.quiet_main(["--transcripts", transcripts, "--dry-run", out], now=NOW)
        self.assertEqual(status, 0)
        with open(out) as f:
            text = f.read()
        self.assertTrue(text.startswith("title: Enhancer Pass 2026-03-09\nlabel: needs-triage\n"))
        self.assertIn("### L-0001: Waited in the shell.", text)
        self.assertIn("- Sessions: 2", text)
        self.assertTrue(os.path.exists(os.path.join(store, "ledger.json")))

    def test_a_pass_with_no_judge_result_exits_one_and_writes_no_issue(self):
        self.fake_claude()
        transcripts = os.path.join(self.root, "projects")
        self.write_transcript(blocked_session(), "a.jsonl")
        out = os.path.join(self.root, "issue.md")
        argv = ["--store", os.path.join(self.root, "store"), "--transcripts", transcripts,
                "--dry-run", out]
        self.assertEqual(self.quiet_main(argv, now=NOW), 1)
        self.assertFalse(os.path.exists(out))

    def test_a_real_pass_after_a_dry_run_still_reads_rulings(self):
        self.fake_claude()
        self.fake_gh()
        transcripts = os.path.join(self.root, "projects")
        for name, cwd in (("a.jsonl", "/srv/work/alpha"), ("b.jsonl", "/srv/work/beta")):
            self.write_transcript(blocked_session(cwd=cwd), name)
        store = os.path.join(self.root, "store")
        trust_the_judge(store)
        argv = ["--store", store, "--transcripts", transcripts]
        out = os.path.join(self.root, "issue.md")
        self.assertEqual(self.quiet_main(argv + ["--dry-run", out], now=NOW), 0)
        self.assertEqual(self.quiet_main(argv, now=NOW + datetime.timedelta(days=7)), 0)
        with open(self.log) as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual([c[:2] for c in calls], [["issue", "create"]])
        with open(os.path.join(store, "ledger.json")) as f:
            [entry] = json.load(f)["lessons"]
        self.assertEqual((entry["status"], entry["pass_issue"]), ("proposed", "file:" + out))

    def test_an_unreadable_repository_on_the_list_exits_one_and_writes_no_issue(self):
        self.fake_claude()
        transcripts = os.path.join(self.root, "projects")
        self.write_transcript(blocked_session(), "a.jsonl")
        store = os.path.join(self.root, "store")
        trust_the_judge(store)
        with open(os.path.join(store, commits.LIST_FILE), "w") as f:
            f.write(os.path.join(self.root, "no-such-repo") + "\n")
        out = os.path.join(self.root, "issue.md")
        argv = ["--store", store, "--transcripts", transcripts, "--dry-run", out]
        self.assertEqual(self.quiet_main(argv, now=NOW), 1)
        self.assertFalse(os.path.exists(out))
        self.assertFalse(os.path.exists(os.path.join(store, "ledger.json")))

    def test_a_dry_run_states_its_token_cost_and_writes_only_the_store_and_the_file(self):
        self.fake_claude()
        transcripts = os.path.join(self.root, "projects")
        for name, cwd in (("a.jsonl", "/srv/work/alpha"), ("b.jsonl", "/srv/work/beta")):
            self.write_transcript(blocked_session(cwd=cwd), name)
        store = os.path.join(self.root, "store")
        out = os.path.join(self.root, "issue.md")
        trust_the_judge(store)
        log = os.path.join(self.root, "claude.log")
        leave_out = {store, out, log}
        before = tree(self.root, leave_out)
        repo_before = tree(REPO, {os.path.join(REPO, ".claude")})
        argv = ["--store", store, "--transcripts", transcripts, "--dry-run", out]

        self.assertEqual(self.quiet_main(argv, now=NOW), 0)

        with open(out) as f:
            text = f.read()
        # Two judge calls, one match and one draft.
        self.assertIn("\n## Cost\n\n- This Pass: %d tokens across its Judge calls, cache reads and writes included.\n"
                      % (4 * CALL_TOKENS), text)
        self.assertEqual(tree(self.root, leave_out), before)
        self.assertEqual(tree(REPO, {os.path.join(REPO, ".claude")}), repo_before)

    def test_it_runs_unattended_from_any_folder(self):
        self.fake_claude()
        transcripts = os.path.join(self.root, "projects")
        self.write_transcript(blocked_session(), "a.jsonl")
        store = os.path.join(self.root, "store")
        out = os.path.join(self.root, "issue.md")
        trust_the_judge(store)
        elsewhere = os.path.join(self.root, "elsewhere")
        os.makedirs(elsewhere)
        here = os.getcwd()
        os.chdir(elsewhere)
        self.addCleanup(os.chdir, here)
        with mock.patch("sys.stdin", io.StringIO("")):
            status = self.quiet_main(["--store", store, "--transcripts", transcripts,
                                      "--dry-run", out], now=NOW)
        self.assertEqual(status, 0)
        self.assertEqual(os.listdir(elsewhere), [])

    def test_the_tracker_runs_gh_from_this_repository_whatever_the_cwd(self):
        tracker = trackers.GitHubTracker(cwd=REPO)
        done = mock.Mock(returncode=0, stdout="https://github.com/acme/tool/issues/9\n")
        with mock.patch("subprocess.run", return_value=done) as run:
            tracker.post("Invented", "Invented body")
        self.assertEqual(run.call_args.kwargs["cwd"], REPO)
        self.assertEqual(cli.make_tracker(None, None).cwd, REPO)

    def test_an_unexpected_failure_exits_one_with_one_line(self):
        store = os.path.join(self.root, "store")
        trust_the_judge(store)
        err = io.StringIO()
        with mock.patch.object(cli.passes, "run_pass",
                               side_effect=RuntimeError("first line\nsecond line")), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr", err):
            status = cli.main(["--store", store], now=NOW, history=object())
        self.assertEqual(status, 1)
        self.assertEqual(err.getvalue(),
                         "enhancer: Pass failed: unexpected RuntimeError\n")

    def test_a_commit_history_failure_is_one_line(self):
        store = os.path.join(self.root, "store")
        trust_the_judge(store)
        err = io.StringIO()
        failure = commits.CommitHistoryError("repository 1 could not be read\nzz-detail")
        with mock.patch.object(cli.passes, "run_pass", side_effect=failure), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr", err):
            status = cli.main(["--store", store], now=NOW, history=object())
        self.assertEqual(status, 1)
        self.assertEqual(err.getvalue(), "enhancer: Pass failed: the Commit history could not "
                         "be read: repository 1 could not be read\n")

    def quiet_main(self, argv, now=None):
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            return cli.main(argv, now=now)


if __name__ == "__main__":
    unittest.main()
