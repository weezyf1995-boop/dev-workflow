"""Session sources: where a Pass gets its sessions, in one normalised shape.

A Session source has one operation, read(since): the sessions that began after
`since` (a timezone-aware datetime, or None for every session), as a Reading.
Each source is one adapter; this file holds the VPS adapter, which reads the
Claude Code transcript files on this machine. Adding a source is a new adapter
with the same read().

A session whose working folder is under the system temp directory is skipped:
that is how synthetic eval fixtures stay out. A session that cannot be read is
skipped and counted.

A subagent's transcript belongs to its parent session: the VPS adapter reads
every transcript under the parent's own folder (<session>/.../subagents/) into
Session.subagents. Their hook blocks and permission denials count as the
parent's; their "user" turns are briefs from a coordinator, so they carry the
speaker "brief" and are never read as a person's words.
"""
import datetime
import glob
import json
import os
import re
import tempfile
from collections import namedtuple

# One turn of a session. speaker is "user" (a person), "assistant", "brief" (a
# coordinator's message to a subagent) or "tool" (a turn that carries only tool
# results, an interrupt marker, or other text no person typed). tool_calls are
# {"id", "name", "input"}; tool_results are {"tool_use_id", "text",
# "is_error"}; hook_blocks and denials are {"tool", "command", "reason"}.
# position is the turn's line in its transcript; in a subagent transcript it
# is "<transcript name>:<line>", so it stays unique within the parent.
Turn = namedtuple("Turn", "speaker text tool_calls tool_results denials hook_blocks position")
# kind is the source kind ("vps"); id is opaque.
SessionRef = namedtuple("SessionRef", "kind id")
# folder is the session's working folder; it never leaves the private store.
# subagents holds one list of turns per subagent transcript of the session.
Session = namedtuple("Session", "ref start folder turns subagents", defaults=((),))
# skipped counts sessions left out on purpose (under the temp directory);
# unreadable counts sessions that could not be read, among the files changed
# since `since`: an older unreadable file was counted by an earlier Pass.
Reading = namedtuple("Reading", "kind sessions skipped unreadable")

# Tool results that mean a hook or a harness check refused the call.
HOOK_BLOCK_TEXT = re.compile(r"^\s*(<tool_use_error>\s*)?Blocked:"
                        r"|\bhook (blocking )?error\b"
                        r"|\bhook did not respond before its timeout\b", re.I)
TOOL_ERROR_TAG = re.compile(r"</?tool_use_error>")
# A permission denial: the CLI marks the record with toolDenialKind. Older
# transcripts lack the mark, so these refusal texts count as one too. A denial
# kind of "interrupted" is an interrupt, which is not a signal.
DENIAL_TEXT = re.compile(r"^\s*(<tool_use_error>\s*)?(Permission to use \S+ has been denied"
                         r"|Permission for this (action|command) was denied"
                         r"|The user doesn't want to proceed with this tool use)", re.I)
NOT_A_DENIAL = ("interrupted",)
# Markers the CLI writes in the user's place; no person typed them.
INTERRUPT_TEXT = re.compile(r"^\s*\[Request interrupted by user")


def default_transcripts():
    """Where the CLI keeps transcripts on this machine: the projects folder of
    its config directory, which CLAUDE_CONFIG_DIR moves."""
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(config, "projects")


def parse_time(value):
    try:
        when = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)


def flat_text(content):
    """The text of a message or tool result, whatever its block shape."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return "" if content is None else json.dumps(content)


def under(path, folder):
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def is_human(record, content):
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("kind"):
        return origin.get("kind") == "human"
    return isinstance(content, str)


def command_of(call):
    if not call:
        return ""
    tool_input = call.get("input") or {}
    if isinstance(tool_input, dict):
        for key in ("command", "file_path", "path", "url", "pattern"):
            if isinstance(tool_input.get(key), str):
                return tool_input[key]
    return ""


def is_denial(record, text):
    kind = record.get("toolDenialKind")
    if kind:
        return kind not in NOT_A_DENIAL
    return bool(DENIAL_TEXT.search(text[:400]))


def turn_of(record, position, calls, subagent=False):
    """A raw transcript record as a Turn, or None when it is not a turn. In a
    subagent transcript every record is a sidechain and a person's turn is a
    brief."""
    kind = record.get("type")
    message = record.get("message")
    if kind not in ("user", "assistant") or not isinstance(message, dict):
        return None
    if record.get("isMeta") or (record.get("isSidechain") and not subagent):
        return None
    content = message.get("content")
    if kind == "assistant":
        tool_calls = []
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                call = {"id": block.get("id"), "name": block.get("name"),
                        "input": block.get("input")}
                calls[call["id"]] = call
                tool_calls.append(call)
        return Turn("assistant", flat_text(content), tool_calls, [], [], [], position)
    results, blocks, denials = [], [], []
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            text = flat_text(block.get("content"))
            result = {"tool_use_id": block.get("tool_use_id"), "text": text,
                      "is_error": bool(block.get("is_error"))}
            results.append(result)
            if not result["is_error"]:
                continue
            if HOOK_BLOCK_TEXT.search(text[:400]):
                found = blocks
            elif is_denial(record, text):
                found = denials
            else:
                continue
            call = calls.get(result["tool_use_id"]) or {}
            found.append({"tool": call.get("name") or "", "command": command_of(call),
                          "reason": TOOL_ERROR_TAG.sub("", text).strip()})
    if results:
        return Turn("tool", "", [], results, denials, blocks, position)
    text = flat_text(content)
    if not is_human(record, content) or INTERRUPT_TEXT.search(text):
        speaker = "tool"
    else:
        speaker = "brief" if subagent else "user"
    return Turn(speaker, text, [], [], [], [], position)


def read_transcript(path, subagent=False):
    """(start, working folder, turns) of one transcript. Raises ValueError when
    nothing in it can be read as a session."""
    start, folder, turns, calls = None, None, [], {}
    name = os.path.splitext(os.path.basename(path))[0]
    with open(path, encoding="utf-8", errors="replace") as f:
        for position, line in enumerate(f, 1):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            if start is None:
                start = parse_time(record.get("timestamp"))
            if folder is None and isinstance(record.get("cwd"), str):
                folder = record["cwd"]
            if subagent:
                position = "%s:%d" % (name, position)
            turn = turn_of(record, position, calls, subagent)
            if turn is not None:
                turns.append(turn)
    if start is None or folder is None:
        raise ValueError("no start time or working folder")
    return start, folder, turns


def changed_since(path, since):
    try:
        changed = os.path.getmtime(path)
    except OSError:
        return True
    return changed >= since.timestamp()


def subagent_turns(path):
    """One list of turns per readable subagent transcript under the folder
    that shares the session transcript's name. A subagent transcript that
    cannot be read is left out; it is part of a session, not a session."""
    folder = os.path.splitext(path)[0]
    found = []
    for sub in sorted(glob.glob(os.path.join(folder, "**", "subagents", "*.jsonl"),
                                recursive=True)):
        try:
            found.append(read_transcript(sub, subagent=True)[2])
        except (OSError, ValueError):
            continue
    return tuple(found)


class VpsSessions:
    """The VPS adapter: top-level transcript files under `root`, one session
    each, with the subagent transcripts in the session's own folder."""

    kind = "vps"

    def __init__(self, root=None, temp_dir=None):
        self.root = root or default_transcripts()
        self.temp_dir = temp_dir or tempfile.gettempdir()

    def read(self, since):
        found, skipped, unreadable = [], 0, 0
        for path in sorted(glob.glob(os.path.join(self.root, "*", "*.jsonl"))):
            try:
                start, folder, turns = read_transcript(path)
            except (OSError, ValueError):
                if since is None or changed_since(path, since):
                    unreadable += 1
                continue
            if since is not None and start <= since:
                continue
            if under(folder, self.temp_dir):
                skipped += 1
                continue
            ref = SessionRef(self.kind, os.path.splitext(os.path.basename(path))[0])
            found.append(Session(ref, start, folder, turns, subagent_turns(path)))
        found.sort(key=lambda s: s.start)
        return Reading(self.kind, found, skipped, unreadable)
