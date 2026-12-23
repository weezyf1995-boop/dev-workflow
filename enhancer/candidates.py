"""The Filter: a pure function from sessions to Candidates, with no model call.

It keeps three signals:
  - a hook block;
  - a permission denial;
  - a correction: a message a person wrote directly after an assistant turn
    that matches CORRECTION, a fixed and deliberately broad list of
    phrasings. It over-collects on purpose; the Judge decides what is real.
Plain tool errors, interrupts and repeated calls are not signals.

Blocks and denials in a subagent's transcript count as the parent session's.
A subagent's "user" turns are briefs, so they are never corrections.

A Candidate carries its signal, its session reference and position, a grouping
key (for a block or denial, the tool and the reason with its arguments
stripped; None for a correction) and the context the Judge needs: what the
agent was last asked before the event, the assistant turn before, the event
itself and the next turn a person wrote, where there is one. Excerpts are
capped so one long turn cannot swamp the Judge. Candidates come out in session
order, and within a session in the order of its turns, the parent's before its
subagents'.
"""
import json
import re
from collections import namedtuple

from enhancer import sessions

HOOK_BLOCK = "hook block"
DENIAL = "permission denial"
CORRECTION_SIGNAL = "correction"
SIGNALS = (HOOK_BLOCK, DENIAL, CORRECTION_SIGNAL)
EXCERPT_CHARS = 1500
KEY_WORDS = 5  # enough to name the kind of block

# event is the block's or denial's reason, or the person's message. asked is
# what the agent was last asked before it, empty when nothing was found.
Candidate = namedtuple("Candidate", "signal session position grouping_key before event after "
                                    "asked")

# Correction phrasings, written from generic English: a person saying no,
# saying it was wrong, repeating an instruction, asking why, or asking to undo.
CORRECTION = re.compile(r"""(?ix)
    (^|[^\w'])(
      no\b(?!\s+(problem|worries|rush|need)) | nope | wrong | incorrect | not\s+right
    | that'?s\s+not | this\s+is\s+not | not\s+what\s+i | i\s+(said|told\s+you|asked|meant)
    | i\s+didn'?t\s+(ask|say|want|mean) | i\s+did\s+not\s+(ask|say|want|mean)
    | why\s+(did|are|would|is|do)\s+you | you\s+(forgot|missed|broke|ignored|skipped|keep)
    | you\s+(should|shouldn'?t|should\s+not)(\s+have)? | you\s+were\s+supposed
    | (don'?t|do\s+not|never|stop)\b | again\b | revert | undo | roll\s+(it\s+)?back
    | put\s+it\s+back | still\s+(broken|failing|wrong|not) | (that|it|this)\s+broke
    | (doesn'?t|does\s+not|didn'?t|did\s+not)\s+work | not\s+working | instead\b
    | actually\b | (please\s+)?read\s+(it|the|my)\s+ | as\s+i\s+(said|asked)
    | (that|it|this)\s+(is|was)\s+(a\s+)?(mistake|bad|broken)
    )""")
# A person's turn that is not their own words: a resumed session's summary or
# a command's output the CLI wraps in tags.
RESUMED = "This session is being continued"
NOT_TYPED = re.compile(r"^\s*(<|%s)" % RESUMED)
# A passage the person replies to, which the app quotes above their own words.
QUOTED_REPLY = re.compile(r"<!-- reply(?: \d+)? -->[ \t]*(?:\n>.*)*")
# What the CLI adds to a person's turn. Their own words can follow it.
CLI_ADDED = re.compile(r"<(system-reminder|(?:local-)?command-[\w-]+|cross-session-message"
                       r"|side-sessions-event)\b[^>]*>.*?</\1>", re.S)
# A command as the CLI records it. One given words of its own is a request.
COMMAND = re.compile(r"\s*(?=<command-).*?<command-name>\s*(\S+)\s*</command-name>.*?"
                     r"<command-args>\s*(\S.*?)\s*</command-args>", re.S)

# Words a grouping key may keep: the generic vocabulary of hook, harness and
# permission messages. Anything else in a reason (a name, a command, an argument) is
# dropped, so a key never carries private text into the issue.
KEY_VOCABULARY = frozenset("""
a an and any are as at be before block blocked blocking by can cannot command core
denied deny did directory edit error file followed for force frozen hook hooks in is
its loop mode monitor must not of on only out outside path permission permissions
policy poll posttooluse pretooluse read respond rule rules sandbox sleep stop the this
timed timeout to tool until use wait was with without write
action approval auto been can't classifier contains doesn't don't gave has multiple
needs no operations operators proceed request requested require requires server-side
shell user variable want
""".split())
EDGE = "\"'`()[]{}<>,;!?.:"
# A token with any of these left after trimming its edges is a path or argument.
PATH_LIKE = re.compile(r"[/\\.~:()=@$*|&]")
# Tool names a grouping key may keep: the harness's own built-in tools. Every
# other name is chosen outside the harness (an MCP server and its tools, a
# plugin, a custom tool) and can carry a private name, so none of it is kept.
BUILT_IN_TOOLS = frozenset("""
Agent AskUserQuestion Bash BashOutput Edit EnterPlanMode EnterWorktree ExitPlanMode
ExitWorktree Glob Grep KillBash KillShell LS Monitor MultiEdit NotebookEdit NotebookRead
Read SendMessage Skill SlashCommand Task TaskCreate TaskGet TaskList TaskOutput TaskStop
TaskUpdate TodoWrite ToolSearch WebFetch WebSearch Write
""".split())
MCP_PREFIX = "mcp__"


def clip(text):
    text = text.strip()
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS] + " [cut]"


def key_tool(tool):
    """A built-in tool's own name; a fixed placeholder for any other tool, so
    no part of a name chosen outside the harness reaches a grouping key."""
    if not isinstance(tool, str):
        return "tool"
    if tool in BUILT_IN_TOOLS:
        return tool
    return "mcp tool" if tool.startswith(MCP_PREFIX) else "tool"


def grouping_key(event, denial=False):
    """The tool and the first vocabulary words of a block's or denial's
    reason, numbers as N: the event with its command and arguments stripped,
    so events of one kind group together whatever they hit. A denial's key
    starts "denied" and skips the CLI's fixed refusal wording, which would
    otherwise use up the words, so different denial reasons group apart."""
    reason = event["reason"]
    kept = []
    if denial:
        refusal = sessions.DENIAL_TEXT.search(reason)
        reason = reason[refusal.end():] if refusal else reason
        kept.append("denied")
    for token in reason.split():
        token = token.strip(EDGE)
        if not token or PATH_LIKE.search(token):
            continue
        if token.isdigit():
            kept.append("N")
        elif token.lower() in KEY_VOCABULARY:
            kept.append(token)
        if len(kept) == KEY_WORDS + denial:
            break
    return "%s: %s" % (key_tool(event["tool"]), " ".join(kept) or "unrecognised reason")


def describe(turn):
    """An assistant turn as the Judge reads it: its text and its tool calls."""
    parts = [turn.text.strip()] if turn.text.strip() else []
    for call in turn.tool_calls:
        parts.append("[%s %s]" % (call.get("name"), json.dumps(call.get("input"))[:600]))
    return "\n".join(parts)


def last_asked(turns, i):
    """What the agent was last asked before turn i: a person's own words, a
    command given with words of its own, or a subagent's brief."""
    for turn in reversed(turns[:i]):
        if turn.speaker not in ("user", "brief"):
            continue
        command = COMMAND.match(turn.text)
        if command:
            return "%s %s" % command.groups()
        words = CLI_ADDED.sub("", turn.text).strip()
        if words and not words.startswith(RESUMED):
            return words
    return ""


def is_correction(turns, i):
    """A person's message directly after an assistant turn that matches a
    correction phrasing in their own words, not in a passage they quote. Tool
    results and interrupt markers in between are not turns anyone spoke, so
    they do not break "directly after"."""
    turn = turns[i]
    words = QUOTED_REPLY.sub("", turn.text)
    if turn.speaker != "user" or NOT_TYPED.search(words) or not CORRECTION.search(words):
        return False
    spoken = [t for t in turns[:i] if t.speaker in ("user", "assistant", "brief")]
    return bool(spoken) and spoken[-1].speaker == "assistant"


def thread_candidates(ref, turns):
    """The Candidates in one transcript's turns. A subagent's briefs carry the
    speaker "brief", so they are never corrections."""
    found = []
    for i, turn in enumerate(turns):
        before = None
        for signal, events in ((HOOK_BLOCK, turn.hook_blocks), (DENIAL, turn.denials)):
            for event in events:
                if before is None:
                    before = next((describe(t) for t in reversed(turns[:i])
                                   if t.speaker == "assistant"), "")
                after = next((t.text for t in turns[i + 1:] if t.speaker == "user"), "")
                found.append(Candidate(signal, ref, turn.position,
                                       grouping_key(event, denial=signal == DENIAL),
                                       clip(before), clip(event["reason"]), clip(after),
                                       clip(last_asked(turns, i))))
        if is_correction(turns, i):
            before = next(describe(t) for t in reversed(turns[:i]) if t.speaker == "assistant")
            after = next((t.text for t in turns[i + 1:] if t.speaker == "user"), "")
            found.append(Candidate(CORRECTION_SIGNAL, ref, turn.position, None,
                                   clip(before), clip(turn.text), clip(after),
                                   clip(last_asked(turns, i))))
    return found


def find_candidates(sessions):
    found = []
    for session in sessions:
        for turns in (session.turns,) + tuple(session.subagents):
            found += thread_candidates(session.ref, turns)
    return found
