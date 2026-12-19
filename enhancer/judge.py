"""The Judge: the Enhancer's one model-calling part.

Two operations in this ticket:
  judge(candidate, known) -> Verdict      known is [(signature, description)]
  draft(lesson, covering_rule, earlier_rung) -> Proposal, or None when no
      proof can be written
A failed call raises JudgeError. A Pass counts a Candidate whose judge call
fails as not judged; a failed draft fails the Pass.

ClaudeJudge is the real Judge. It asks the Claude Code CLI in headless print
mode, the same route evals/run.py takes, with no tools and no saved session,
from a folder under the system temp directory so its own runs are never read
back as sessions. Its model and effort are pinned: JUDGE_MODEL and
JUDGE_EFFORT repeat the Helper subagent row of the Models table in
workflow/dev-workflow.md. The prompt builders and reply parsers are pure and
tested without a model call.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import namedtuple

from enhancer import candidates
from enhancer.ledger import sessions_of

# The Helper subagent row of the Models table in workflow/dev-workflow.md.
JUDGE_MODEL = "sonnet"
JUDGE_EFFORT = "high"
TIMEOUT = 300

VERDICTS = ("real", "harness", "none")
SCOPES = ("cross-repo", "project-specific")
# The four Rungs, highest first.
RUNGS = ("check or lint rule", "eval case or test", "changeable-software invariant", "note")

Verdict = namedtuple("Verdict", "verdict description signature scope costly")
Proposal = namedtuple("Proposal", "rung change proof removal")


class JudgeError(Exception):
    pass


PRIVACY = ("Write in fresh words. Never quote the transcript, and never name a project, "
           "repository, client, person, folder or file path.")

JUDGE_PROMPT = """You judge one event from an AI coding agent's session for a tool that finds \
recurring agent mistakes. {what}

Decide which it is:
- "real": the agent made a mistake that this event rightly caught or corrected (it broke \
a rule, ignored what it was asked, or did something it should have known not to).
- "harness": the tooling around the agent is at fault (a hook or permission check timed \
out or crashed, or refused something it should have allowed).
- "none": not a mistake.

Signatures already in the ledger, with their descriptions:
{known}

If this is the same mistake as a listed signature, return that signature exactly, \
unchanged. Otherwise coin a new one: a short fixed phrase of three to eight words naming \
the mistake, with no specifics. {privacy}

scope is "cross-repo" when the mistake could happen in any repository, \
"project-specific" when it only concerns one project. costly is true only when the \
turns show the user had to give a ruling, a commit was reverted, or the user reported a \
bug that had shipped.

Agent turn before the event:
<<<
{before}
>>>
The event:
<<<
{event}
>>>
Next message from the user:
<<<
{after}
>>>

Reply with one JSON object and nothing else:
{{"verdict": "real|harness|none", "description": "one sentence", "signature": "...", \
"scope": "cross-repo|project-specific", "costly": false}}"""

DRAFT_PROMPT = """You draft a Proposal for a recurring mistake made by AI coding agents that \
work to a shared development workflow (a workflow file every agent reads, skills, and \
checks run by the repository's check command).

The Lesson: {signature}. {description} It appeared in {sessions} sessions.
Existing rule that covers it: {covering}.
Rung of an earlier fix: {earlier}.

A fix can live on one of four Rungs, highest first: {rungs}. Choose the highest Rung \
that can hold the lesson. A deterministic check is best when the mistake can be detected \
mechanically. If the Lesson is covered by a rule or had an earlier fix, choose a Rung \
higher than that one.

Name the proof the change must pass: a check or lint rule needs its own test; an eval \
case or test is its own proof; an invariant or a note needs a new routing eval case that \
fails before the change and passes after. If no proof can be written, say so.
If the change adds to the workflow file, name what it removes or shortens there. \
{privacy}

Reply with one JSON object and nothing else:
{{"rung": "one of the four Rungs", "change": "the change in one or two sentences", \
"proof": "the proof in one sentence", "removal": "what it removes, or empty", \
"no_proof": false}}"""


# What happened, by the Candidate's signal.
EVENTS = {
    candidates.HOOK_BLOCK: "A hook refused one of the agent's tool calls.",
    candidates.DENIAL: "A permission rule, the auto mode classifier or the user denied one "
                       "of the agent's tool calls.",
    candidates.CORRECTION_SIGNAL: "The user wrote the message below straight after the "
                                  "agent's turn; it may be correcting the agent, or it may not.",
}


def judge_prompt(candidate, known):
    listed = "\n".join("- %s: %s" % pair for pair in known) or "(none yet)"
    return JUDGE_PROMPT.format(what=EVENTS[candidate.signal], known=listed, privacy=PRIVACY,
                               before=candidate.before or "(none)", event=candidate.event,
                               after=candidate.after or "(none)")


def draft_prompt(lesson, covering_rule, earlier_rung):
    return DRAFT_PROMPT.format(signature=lesson["signature"], description=lesson["description"],
                               sessions=sessions_of(lesson), covering=covering_rule or "none",
                               earlier=earlier_rung or "none", rungs="; ".join(RUNGS),
                               privacy=PRIVACY)


def reply_object(reply):
    """The one JSON object in a reply, fenced or not. Raises JudgeError."""
    match = re.search(r"\{.*\}", reply or "", re.S)
    if not match:
        raise JudgeError("reply holds no JSON object")
    try:
        data = json.loads(match.group(0))
    except ValueError as err:
        raise JudgeError("reply JSON does not parse: %s" % err)
    if not isinstance(data, dict):
        raise JudgeError("reply JSON is not an object")
    return data


def text_field(data, key, required=True):
    value = data.get(key)
    if not isinstance(value, str) or (required and not value.strip()):
        raise JudgeError("reply has no %s" % key)
    return value.strip()


def parse_verdict(reply):
    data = reply_object(reply)
    verdict = data.get("verdict")
    if verdict not in VERDICTS:
        raise JudgeError("verdict %r is not one of %s" % (verdict, ", ".join(VERDICTS)))
    scope = data.get("scope")
    if scope not in SCOPES:
        raise JudgeError("scope %r is not one of %s" % (scope, ", ".join(SCOPES)))
    signature = text_field(data, "signature", required=verdict == "real")
    return Verdict(verdict, text_field(data, "description"), signature, scope,
                   data.get("costly") is True)


def parse_proposal(reply):
    data = reply_object(reply)
    if data.get("no_proof") is True:
        return None
    rung = data.get("rung")
    if rung not in RUNGS:
        raise JudgeError("rung %r is not one of the four Rungs" % (rung,))
    return Proposal(rung, text_field(data, "change"), text_field(data, "proof"),
                    text_field(data, "removal", required=False))


KEEP_ENV = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_")


def cli_env():
    """The environment minus the variables a running Claude Code session sets
    for its children, as evals/run.py does. Credentials and the config
    directory are kept."""
    return {k: v for k, v in os.environ.items()
            if not (k.startswith("CLAUDE") and not k.startswith(KEEP_ENV))}


def command(prompt, model, effort):
    return ["claude", "-p", prompt, "--output-format", "json", "--model", model,
            "--effort", effort, "--tools", "", "--no-session-persistence"]


def ask(prompt, model=JUDGE_MODEL, effort=JUDGE_EFFORT, timeout=TIMEOUT):
    """The reply text of one headless CLI run. Raises JudgeError."""
    cwd = tempfile.mkdtemp(prefix="enhancer-judge-")
    try:
        out = subprocess.run(command(prompt, model, effort), cwd=cwd, env=cli_env(),
                             capture_output=True, text=True, timeout=timeout,
                             stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise JudgeError("timed out after %ss" % timeout)
    except FileNotFoundError:
        raise JudgeError("claude CLI not found on PATH")
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    try:
        data = json.loads(out.stdout)
    except ValueError:
        raise JudgeError("CLI exit %s, no JSON" % out.returncode)
    if data.get("is_error"):
        raise JudgeError("CLI error: %s" % (data.get("subtype") or "unknown"))
    return data.get("result") or ""


class ClaudeJudge:
    def __init__(self, ask=ask):
        self.ask = ask

    def judge(self, candidate, known):
        return parse_verdict(self.ask(judge_prompt(candidate, known)))

    def draft(self, lesson, covering_rule, earlier_rung):
        return parse_proposal(self.ask(draft_prompt(lesson, covering_rule, earlier_rung)))
