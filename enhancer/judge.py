"""The Judge: the Enhancer's one model-calling part.

Four operations:
  judge(candidate, known) -> Verdict      known is [(signature, description)]
  match(lesson, rules) -> Covering, or None when no existing rule covers the
      Lesson; rules is the workflow file, the skills and the list of checks
      (enhancer/rules.py)
  draft(lesson, covering, earlier_rung, need_removal=False) -> Proposal, or
      None when no proof can be written; covering is match's answer.
      need_removal is set when the Pass asks once more because the change
      would take the workflow file over its size budget and names no removal.
  count_rounds(message) -> int   given the message of a ticket commit, the
      number of review rounds that sent work back to the builder. Used only
      by the first Pass's backfill; only the number leaves the call.
A failed call raises JudgeError. A Pass counts a Candidate whose judge call
fails as not judged; a failed match, draft or count rounds fails the Pass.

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
# The only short names a Judge reply may use for a Rung. Nothing else short
# is accepted: a bare "rule" or "test" could be a confused reply.
SHORT_RUNGS = {"invariant": "changeable-software invariant", "lint rule": "check or lint rule",
               "check": "check or lint rule"}
# The proof each Rung needs, in fixed words. Every Proposal also needs a full
# routing eval run with no Regression.
PROOF_FOR_RUNG = {
    "check or lint rule": "a check or lint rule needs its own test",
    "eval case or test": "an eval case or test is its own proof",
    "changeable-software invariant": "an invariant needs a new routing eval case that fails "
                                     "before the change and passes after",
    "note": "a note or skill edit needs a new routing eval case that fails before the change "
            "and passes after",
}

Verdict = namedtuple("Verdict", "verdict description signature scope costly")
# adds: the bytes the change adds to the workflow file, 0 when it adds none.
Proposal = namedtuple("Proposal", "rung change proof removal adds", defaults=(0,))
# An existing rule that covers a Lesson: the rule in fresh words, and its Rung.
Covering = namedtuple("Covering", "rule rung")


def higher(rung, than):
    """Whether rung sits above than (None is below every Rung)."""
    return than is None or RUNGS.index(rung) < RUNGS.index(than)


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

What the agent was last asked to do:
<<<
{asked}
>>>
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

MATCH_PROMPT = """You check whether a shared development workflow already has a rule for a \
recurring mistake made by AI coding agents. The workflow is a workflow file every agent \
reads, skills, and checks run by the repository's check command.

The Lesson: {signature}. {description}

A rule covers the Lesson when it already tells agents not to make this mistake, or a \
check already catches it. Name the one rule that covers it most directly, in a few words \
of your own (where it sits and what it says), and the Rung it sits on, \
written exactly as one of these names, verbatim: {rungs}. \
A passage in the workflow file is a note; a passage in a skill is a note unless the skill \
calls it an invariant; a check script is a check or lint rule. {privacy}

The workflow file:
<<<
{workflow}
>>>
{skills}
The checks: {checks}

Reply with one JSON object and nothing else:
{{"covered": true, "rule": "the rule in a few words", "rung": "one Rung name, verbatim"}} \
or {{"covered": false}}"""

DRAFT_PROMPT = """You draft a Proposal for a recurring mistake made by AI coding agents that \
work to a shared development workflow (a workflow file every agent reads, skills, and \
checks run by the repository's check command).

The Lesson: {signature}. {description} It appeared in {sessions} sessions.
Existing rule that covers it: {covering}.
Rung of an earlier fix: {earlier}.

A fix can live on one of four Rungs, highest first: {rungs}. Give the Rung as one of \
these names, verbatim. Choose the highest Rung \
that can hold the lesson. A deterministic check is best when the mistake can be detected \
mechanically. If the Lesson is covered by a rule or had an earlier fix, choose a Rung \
higher than that one.

Name the proof the change must pass: a check or lint rule needs its own test; an eval \
case or test is its own proof; an invariant or a note needs a new routing eval case that \
fails before the change and passes after. If no proof can be written, say so.
The workflow file has a size budget in bytes and stands close to it. Say how many bytes \
the change adds to the workflow file (0 if it adds none). If it adds any, name what it \
removes or shortens there. {again}{privacy}

Reply with one JSON object and nothing else:
{{"rung": "one Rung name, verbatim", "change": "the change in one or two sentences", \
"proof": "the proof in one sentence", "removal": "what it removes, or empty", \
"adds": 0, "no_proof": false}}"""

COUNT_ROUNDS_PROMPT = """You read the message of one commit that landed a ticket built by an \
AI coding agent. Each ticket is built by a builder, then reviewed; a review round that finds \
problems sends the work back to the builder for a fix, and the ticket is reviewed again. \
Count the review rounds that sent work back to the builder. A ticket that passed review \
first time has 0. If the message has a line "Fix-rounds: <n>", that is the count. \
Otherwise judge from what the message says about its reviewers, their verdicts and any \
fixes made after review; if it says nothing about either, the count is 0.

The commit message:
<<<
{message}
>>>

Reply with one JSON object and nothing else:
{{"rounds": 0}}"""

AGAIN = ("Your last draft added to the workflow file and named no removal, which would take \
it over its size budget. Name what the change removes or shortens in the workflow file, \
or add nothing to it. ")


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
                               asked=candidate.asked or "(none)",
                               before=candidate.before or "(none)", event=candidate.event,
                               after=candidate.after or "(none)")


def rung_names():
    return "; ".join('"%s"' % rung for rung in RUNGS)


def match_prompt(lesson, rules):
    skills = "".join("The skill %s:\n<<<\n%s\n>>>\n" % (name, text)
                     for name, text in sorted(rules.skills.items()))
    return MATCH_PROMPT.format(signature=lesson["signature"], description=lesson["description"],
                               rungs=rung_names(), privacy=PRIVACY, workflow=rules.workflow,
                               skills=skills, checks=", ".join(rules.checks) or "(none)")


def draft_prompt(lesson, covering, earlier_rung, need_removal=False):
    rule = "%s (Rung: %s)" % covering if covering else "none"
    return DRAFT_PROMPT.format(signature=lesson["signature"], description=lesson["description"],
                               sessions=sessions_of(lesson), covering=rule,
                               earlier=earlier_rung or "none", rungs=rung_names(),
                               again=AGAIN if need_removal else "", privacy=PRIVACY)


def count_rounds_prompt(message):
    return COUNT_ROUNDS_PROMPT.format(message=message.strip())


def reply_object(reply):
    """The one JSON object in a reply, fenced or not. Raises JudgeError."""
    match = re.search(r"\{.*\}", reply or "", re.S)
    if not match:
        raise JudgeError("reply holds no JSON object")
    try:
        data = json.loads(match.group(0))
    except ValueError:
        # Fixed words only: the parser's message can quote the reply.
        raise JudgeError("reply JSON does not parse")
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
        raise JudgeError("the verdict in the reply is not one of %s" % ", ".join(VERDICTS))
    scope = data.get("scope")
    if scope not in SCOPES:
        raise JudgeError("the scope in the reply is not one of %s" % ", ".join(SCOPES))
    signature = text_field(data, "signature", required=verdict == "real")
    return Verdict(verdict, text_field(data, "description"), signature, scope,
                   data.get("costly") is True)


def rung_field(data):
    """The canonical Rung a reply names: a full Rung name or one of the
    SHORT_RUNGS, in any case and spacing. Raises JudgeError, in fixed words,
    for anything else."""
    said = data.get("rung")
    said = " ".join(said.lower().split()) if isinstance(said, str) else ""
    for rung in RUNGS:
        if said == rung:
            return rung
    if said in SHORT_RUNGS:
        return SHORT_RUNGS[said]
    # Fixed words only: the reply may echo private transcript text.
    raise JudgeError("the rung in the reply is not one of the four Rungs")


def parse_match(reply):
    data = reply_object(reply)
    covered = data.get("covered")
    if covered is False:
        return None
    if covered is not True:
        raise JudgeError("reply has no covered true or false")
    return Covering(text_field(data, "rule"), rung_field(data))


def parse_proposal(reply):
    data = reply_object(reply)
    if data.get("no_proof") is True:
        return None
    rung = rung_field(data)
    adds = data.get("adds")
    if type(adds) is not int or adds < 0:
        raise JudgeError("the adds in the reply is not a count of bytes")
    return Proposal(rung, text_field(data, "change"), text_field(data, "proof"),
                    text_field(data, "removal", required=False), adds)


def parse_rounds(reply):
    rounds = reply_object(reply).get("rounds")
    if type(rounds) is not int or rounds < 0:
        # Fixed words only: the reply may echo a private commit message.
        raise JudgeError("the rounds in the reply are not a count")
    return rounds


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


USAGE_FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                "output_tokens")


class Reply(str):
    """A reply's text, carrying the tokens its call used (every usage field
    the CLI reports, cache reads and writes included)."""

    def __new__(cls, text, tokens=0):
        reply = super().__new__(cls, text)
        reply.tokens = tokens
        return reply


def tokens_used(data):
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return 0
    return sum(n for n in (usage.get(k) for k in USAGE_FIELDS)
               if type(n) is int and n > 0)


def ask(prompt, model=JUDGE_MODEL, effort=JUDGE_EFFORT, timeout=TIMEOUT):
    """The reply text of one headless CLI run, as a Reply carrying the tokens
    it used. Raises JudgeError."""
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
    return Reply(data.get("result") or "", tokens_used(data))


class ClaudeJudge:
    """The Judge through the CLI. tokens is the running count of tokens its
    calls used, for the Pass's token cost; a reply that carries no count adds
    nothing."""

    def __init__(self, ask=ask):
        self.ask = ask
        self.tokens = 0

    def _ask(self, prompt):
        reply = self.ask(prompt)
        self.tokens += getattr(reply, "tokens", 0)
        return reply

    def judge(self, candidate, known):
        return parse_verdict(self._ask(judge_prompt(candidate, known)))

    def match(self, lesson, rules):
        return parse_match(self._ask(match_prompt(lesson, rules)))

    def draft(self, lesson, covering, earlier_rung, need_removal=False):
        return parse_proposal(self._ask(draft_prompt(lesson, covering, earlier_rung,
                                                     need_removal)))

    def count_rounds(self, message):
        return parse_rounds(self._ask(count_rounds_prompt(message)))
