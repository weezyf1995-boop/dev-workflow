"""Tests for the Enhancer's adapters and edges, beside the Pass seam tests.

The VPS Session source's contract from raw transcript records to normalised
turns; the privacy check's boundaries; the real Judge's prompts, reply parsing
and CLI route, with a stand-in `claude` on PATH so no model is called; and the
command line, including a dry run that writes the issue to a file.

Every session, command and message here is invented.
"""
import datetime
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

from enhancer import candidates  # noqa: E402
from enhancer import judge as judges  # noqa: E402
from enhancer import privacy  # noqa: E402
from enhancer import run as cli  # noqa: E402
from enhancer import sessions  # noqa: E402
from test_enhancer_pass import (NOW, WAIT_BLOCK, blocked_session, denial,  # noqa: E402
                                subagent_records, trust_the_judge)

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as log:
    log.write(json.dumps({"args": args, "cwd": os.getcwd()}) + "\n")
if '"rung"' in prompt:
    reply = {"rung": "check or lint rule", "change": "Add a check for shell waits.",
             "proof": "The check's own test.", "removal": "", "no_proof": False}
else:
    reply = {"verdict": "real", "description": "Waited in the shell.",
             "signature": "waited in the shell", "scope": "cross-repo", "costly": False}
print(json.dumps({"result": "```json\n" + json.dumps(reply) + "\n```", "is_error": False}))
'''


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

    def fake_claude(self):
        bin_dir = os.path.join(self.root, "bin")
        os.makedirs(bin_dir)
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

    def test_hook_block_becomes_a_candidate_with_its_context(self):
        self.write_transcript(blocked_session(follow_up="fine, carry on"))
        found = candidates.find_candidates(
            sessions.VpsSessions(os.path.join(self.root, "projects")).read(None).sessions)
        [c] = found
        self.assertEqual((c.signal, c.position), ("hook block", 3))
        self.assertEqual(c.grouping_key, "Bash: Blocked sleep N followed by")
        self.assertIn("Starting the build", c.before)
        self.assertIn("make all", c.before)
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
                                    "after text")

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
                                               '"removal": ""}'),
                         judges.Proposal("note", "c", "p", ""))
        self.assertIsNone(judges.parse_proposal('{"no_proof": true}'))
        with self.assertRaises(judges.JudgeError):
            judges.parse_proposal('{"rung": "a wiki page", "change": "c", "proof": "p"}')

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

    def quiet_main(self, argv, now=None):
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            return cli.main(argv, now=now)


if __name__ == "__main__":
    unittest.main()
