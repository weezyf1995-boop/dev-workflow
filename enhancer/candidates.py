"""The Filter: a pure function from sessions to Candidates, with no model call.

This ticket keeps one signal, a hook block. A Candidate carries its signal, its
session reference and position, a grouping key (the block's reason with its
arguments stripped) and the context the Judge needs: the assistant turn before
the block, the block itself and the next turn a person wrote, where there is
one. Excerpts are capped so one long turn cannot swamp the Judge.
"""
import json
import re
from collections import namedtuple

HOOK_BLOCK = "hook block"
EXCERPT_CHARS = 1500
KEY_WORDS = 5  # enough to name the kind of block

Candidate = namedtuple("Candidate", "signal session position grouping_key before block after")

# Words a grouping key may keep: the generic vocabulary of hook and harness
# messages. Anything else in a reason (a name, a command, an argument) is
# dropped, so a key never carries private text into the issue.
KEY_VOCABULARY = frozenset("""
a an and any are as at be before block blocked blocking by can cannot command core
denied deny did directory edit error file followed for force frozen hook hooks in is
its loop mode monitor must not of on only out outside path permission permissions
policy poll posttooluse pretooluse read respond rule rules sandbox sleep stop the this
timed timeout to tool until use wait was with without write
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


def grouping_key(block):
    """The tool and the first vocabulary words of the reason, numbers as N:
    the block with its command and arguments stripped, so blocks of one kind
    group together whatever they hit."""
    kept = []
    for token in block["reason"].split():
        token = token.strip(EDGE)
        if not token or PATH_LIKE.search(token):
            continue
        if token.isdigit():
            kept.append("N")
        elif token.lower() in KEY_VOCABULARY:
            kept.append(token)
        if len(kept) == KEY_WORDS:
            break
    return "%s: %s" % (key_tool(block["tool"]), " ".join(kept) or "unrecognised reason")


def describe(turn):
    """An assistant turn as the Judge reads it: its text and its tool calls."""
    parts = [turn.text.strip()] if turn.text.strip() else []
    for call in turn.tool_calls:
        parts.append("[%s %s]" % (call.get("name"), json.dumps(call.get("input"))[:600]))
    return "\n".join(parts)


def find_candidates(sessions):
    found = []
    for session in sessions:
        turns = session.turns
        for i, turn in enumerate(turns):
            for block in turn.hook_blocks:
                before = next((describe(t) for t in reversed(turns[:i]) if t.speaker == "assistant"), "")
                after = next((t.text for t in turns[i + 1:] if t.speaker == "user"), "")
                found.append(Candidate(HOOK_BLOCK, session.ref, turn.position, grouping_key(block),
                                       clip(before), clip(block["reason"]), clip(after)))
    return found
