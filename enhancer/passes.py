"""The Pass: one run of the Enhancer, the one deep module.

run_pass(sources, judge, tracker, history, store, now, repo=REPO) is handed
its collaborators (a list of Session sources, a Judge, a Tracker and a Commit
history), a clock reading, the path of the private store and the repository whose rules it
reads (enhancer/rules.py), and runs the whole pipeline:

  confirm the trust gate (the Judge's result in the private store, made on
  the pinned model and effort, clears both Bars); read the sessions that
  began since the last Pass (the first Pass, with no Pass record, backfills
  instead: see _backfill_start); filter them to Candidates;
  put them in the Judge's order behind the Candidates the last Pass did not
  judge; judge at most JUDGE_CAP of them (in the first Pass, at most
  JUDGE_CAP for each week; writing Evidence for every one,
  judged or not, as it goes; a verdict that would bring words the privacy
  check refuses into the ledger counts as not judged); record the real ones
  in the Lesson ledger
  under their signatures, counting each session once per signature across
  Passes (a carried Candidate's session may already be counted); read the
  rulings on every earlier Pass issue that still has a Proposal (a ticket
  naming the Lesson approves it, a closed issue with none rejects it); read
  the commits on main that carry a Lesson line (an approved Lesson lands);
  count the sessions that began after each landed fix (two make it did not
  hold, HELD_AFTER quiet Passes make it held); for each cross-repo Lesson that
  has no Proposal or whose fix did not hold, ask the Judge for the rule that
  already covers it and then for a Proposal (_draft_all says how a Lesson
  becomes Debt instead); in the first Pass only, ask the Judge to count the
  fix rounds of each ticket commit landed in the backfilled weeks; add this
  Pass's counts to the Scoreboard history
  (enhancer/scoreboard.py); write the issue, Scoreboard first; run
  the privacy check (which also refuses the names of the repositories on the
  Commit history's private list); post; and only after a successful post,
  save the Lesson ledger, the Scoreboard history and the Pass record, and
  delete the Evidence of Passes run more than RETENTION before this one.

The issue states this Pass's token cost: what the Judge's calls used, read
from the Judge's running `tokens` count before and after (a Judge without one
is named in the issue as not reporting it).

It returns a Report, or raises PassFailed with the reason. A failed Pass posts
nothing, saves nothing except Evidence already written and deletes nothing, so
it can simply be run again. A Pass writes nothing outside the private store.

The private store holds evidence/<pass id>.jsonl, ledger.json, passes.json,
scoreboard.json and
the Judge's result (enhancer/trust.py).
It lives outside the repository.
"""
import collections
import datetime
import json
import os
import re

from enhancer import candidates as filters
from enhancer import ledger as ledgers
from enhancer import privacy
from enhancer import rules as repo_rules
from enhancer import scoreboard as scoreboards
from enhancer import sessions
from enhancer import trust
from enhancer.judge import JUDGE_EFFORT, JUDGE_MODEL, PROOF_FOR_RUNG, RUNGS, JudgeError, higher
from enhancer.tracker import TrackerError

JUDGE_CAP = 150
RETENTION = datetime.timedelta(days=90)  # Evidence older than this, by the Pass clock, goes
PASS_ID = "P-%Y%m%dT%H%M%SZ"
# A ticket commit names each reviewer and its verdict (the workflow's
# one-commit-per-ticket rule), so in the backfill a commit is a ticket when its
# message names a review ("Standards review", "Spec reviewer", "Reviewers",
# "Reviews", "Reviewed-by", ...) with a verdict on the same or the next line.
TICKET_COMMIT = re.compile(
    r"\b(?:(?:standards|spec|fix)[ \t]+review(?:er)?s?|review(?:s|ers)|reviewed[ -]by)\b"
    r"[^\n]*(?:\n[^\n]*)?\b(?:pass(?:ed)?|fail(?:ed)?|approved?|blocking)\b", re.I)
CORRECTION_KEY = "correction"  # how a Harness fault found by a correction is grouped
ROUTING_PROOF = "a full routing eval run with no Regression, as every Proposal needs"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

Report = collections.namedtuple("Report", "pass_id issue coverage proposals")


class PassFailed(Exception):
    pass


def _store_paths(store):
    return (os.path.join(store, "ledger.json"), os.path.join(store, "passes.json"),
            os.path.join(store, "evidence"))


def _load_record(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)["passes"]


def _last_run(record):
    times = [datetime.datetime.fromisoformat(p["run_at"]) for p in record]
    return max(times) if times else None


class _Evidence:
    """This Pass's Evidence file: one line per Candidate, judged or not, with
    the working folder of its session (private, like the excerpts) so a later
    Pass that carries the Candidate can still keep that folder's name out of
    its issue, and its session's start, so a carried session can still count
    against a landed fix. Writing and reading the line format both live here."""

    def __init__(self, folder, pass_id, now, folders, starts):
        self.path = os.path.join(folder, pass_id + ".jsonl")
        self.written_at = now.isoformat()
        self.folders = folders  # session ref -> working folder
        self.starts = starts  # session ref -> start time, where known
        os.makedirs(folder, exist_ok=True)

    @staticmethod
    def _lines(folder, pass_id):
        path = os.path.join(folder, pass_id + ".jsonl")
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    @staticmethod
    def not_judged(folder, pass_id):
        """(The Candidates a Pass did not judge, in its order, each with its
        session's working folder and start (None on a line from before
        Evidence recorded it); how many it did not judge but cannot be
        carried). None when that Pass's Evidence is gone. A line from before
        Evidence recorded the folder cannot be carried, since its folder's
        name could not be kept out of the issue; it counts as lost."""
        if not os.path.exists(os.path.join(folder, pass_id + ".jsonl")):
            return None
        found, lost = [], 0
        for data in _Evidence._lines(folder, pass_id):
            if "verdict" in data["judge"]:
                continue
            if not data.get("folder"):
                lost += 1
                continue
            excerpt = data["excerpt"]
            found.append((filters.Candidate(
                data["signal"], sessions.SessionRef(*data["session"]), data["position"],
                data["grouping_key"], excerpt["before"], excerpt["event"], excerpt["after"],
                excerpt.get("asked", "")),
                data["folder"], data.get("started")))
        return found, lost

    @staticmethod
    def counted(folder, refs, pass_ids):
        """{session ref: signatures} for the given sessions: the real verdicts
        in the Evidence of the given Passes, so a Candidate carried from a
        session already counted under a signature does not count it twice.
        Only Passes in the Pass record count: a failed Pass saved no ledger
        counts, so its verdicts must not hide a session."""
        refs, found = set(refs), collections.defaultdict(set)
        if not refs or not os.path.isdir(folder):
            return found
        for name in sorted(os.listdir(folder)):
            pass_id, ext = os.path.splitext(name)
            if ext != ".jsonl" or pass_id not in pass_ids:
                continue
            for data in _Evidence._lines(folder, pass_id):
                ref = sessions.SessionRef(*data["session"])
                if ref in refs and data["judge"].get("verdict") == "real":
                    found[ref].add(data["judge"]["signature"])
        return found

    def write(self, candidate, verdict=None, error=None, not_judged=None):
        if verdict:
            outcome = verdict._asdict()
        else:
            outcome = {"error": error} if error else {"not_judged": not_judged}
        start = self.starts.get(candidate.session)
        line = {"written_at": self.written_at, "signal": candidate.signal,
                "session": list(candidate.session), "folder": self.folders[candidate.session],
                "started": start.isoformat() if start else None,
                "position": candidate.position,
                "grouping_key": candidate.grouping_key,
                "excerpt": {"before": candidate.before, "event": candidate.event,
                            "after": candidate.after, "asked": candidate.asked},
                "judge": outcome}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")


def _delete_old_evidence(folder, now):
    """Delete each Pass's Evidence file whose Pass ran more than RETENTION
    before now, read from its name. Anything else in the folder stays. A file
    that cannot be deleted now is left for the next Pass: the post has
    happened, so it does not fail this one."""
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        stem, ext = os.path.splitext(name)
        try:
            ran = datetime.datetime.strptime(stem, PASS_ID).replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
        if ext == ".jsonl" and now - ran > RETENTION:
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass


def _carried(evidence_folder, record):
    """(Candidates the last Pass did not judge, their sessions' folders, their
    sessions' starts where known, how many of them were lost because the last
    Pass's Evidence is gone)."""
    if not record:
        return [], {}, {}, 0
    found = _Evidence.not_judged(evidence_folder, record[-1]["id"])
    if found is None:
        return [], {}, {}, record[-1]["coverage"].get("not_judged", 0)
    triples, lost = found
    starts = {c.session: datetime.datetime.fromisoformat(started)
              for c, _, started in triples if started}
    return [c for c, _, _ in triples], {c.session: f for c, f, _ in triples}, starts, lost


def _judge_order(carried, fresh):
    """The order a Pass judges in: Candidates carried from the last Pass;
    then blocks and denials, the largest grouping-key group first; then
    corrections, newest first. `fresh` comes in session order, oldest first."""
    events = [c for c in fresh if c.signal != filters.CORRECTION_SIGNAL]
    sizes = collections.Counter(c.grouping_key for c in events)
    events.sort(key=lambda c: (-sizes[c.grouping_key], c.grouping_key))
    corrections = [c for c in fresh if c.signal == filters.CORRECTION_SIGNAL]
    return carried + events + corrections[::-1]


def _backfill_start(now):
    """Where the first Pass begins reading: the start (Monday 00:00 UTC) of
    the BACKFILL_WEEKS-th full week before the week it runs in."""
    week = scoreboards.week_of(now) - scoreboards.BACKFILL_WEEKS * scoreboards.WEEK
    return datetime.datetime.combine(week, datetime.time(), datetime.timezone.utc)


def _split(carried, fresh, starts, weekly):
    """(the Candidates to judge, the rest), each in the Judge's order. A
    Pass judges at most JUDGE_CAP; the first Pass (weekly) at most JUDGE_CAP
    for each week its Candidates' sessions began in, oldest week first."""
    if not weekly:
        found = _judge_order(carried, fresh)
        return found[:JUDGE_CAP], found[JUDGE_CAP:]
    by_week = collections.defaultdict(list)
    for c in fresh:
        by_week[scoreboards.week_of(starts[c.session])].append(c)
    judged, rest = [], []
    for week in sorted(by_week):
        found = _judge_order([], by_week[week])
        judged += found[:JUDGE_CAP]
        rest += found[JUDGE_CAP:]
    return judged, rest


def _count_rounds(judge, history, start, end):
    """The backfill's estimate of fix rounds: {Monday: [rounds of each ticket
    commit landed that week]}, and how many commits were counted. Only the
    Judge's numbers leave here; the messages never reach the issue. An
    unreadable repository or a failed count fails the Pass."""
    try:
        messages = history.all_messages(start, end)
    except Exception as err:
        raise PassFailed("the Commit history could not be read: %s" % _one_line(err))
    rounds, seen = collections.defaultdict(list), set()
    for commit in messages:
        if commit.sha in seen or not TICKET_COMMIT.search(commit.message):
            continue
        seen.add(commit.sha)
        try:
            n = judge.count_rounds(commit.message)
            if type(n) is not int or n < 0:
                raise JudgeError("the count is not a whole number")
        except Exception as err:
            raise PassFailed("the count rounds call failed: %s" % _one_line(err))
        rounds[scoreboards.week_of(commit.at)].append(n)
    return rounds, len(seen)


def _judge_all(found, over, judge, known, evidence, refusals):
    """Judge the Candidates in found; over is the rest, over the cap.
    Returns (findings by signature,
    Harness faults by grouping key, count not judged, the session of each
    Candidate judged real). A Candidate over the
    cap, or whose judge call fails, is not judged; its Evidence says so, and
    the next Pass judges it first. A signature coined by an earlier Candidate
    in this Pass is offered to the later ones.

    A verdict that coins a signature the privacy check refuses, or describes
    it in words the check refuses, is not judged either: its words would enter
    the ledger, and a later Pass, which cannot check them against the sessions
    read now, could post them."""
    findings, harness, not_judged, real = {}, collections.Counter(), 0, []
    known = list(known)
    for candidate in over:
        evidence.write(candidate, not_judged="over the cap")
    not_judged += len(over)
    for candidate in found:
        try:
            verdict = judge.judge(candidate, known)
        except JudgeError as err:
            not_judged += 1
            evidence.write(candidate, error=str(err))
            continue
        except Exception as err:
            raise PassFailed("the Judge failed: %s: %s" % (type(err).__name__, err))
        coined = verdict.verdict == "real" and verdict.signature not in (s for s, _ in known)
        if coined:
            reasons = refusals(verdict.signature + "\n" + verdict.description)
            if reasons:
                not_judged += 1
                evidence.write(candidate, error="the privacy check refused the verdict: %s"
                               % "; ".join(reasons))
                continue
        evidence.write(candidate, verdict)
        if verdict.verdict == "real":
            real.append(candidate.session)
            f = findings.get(verdict.signature)
            if f is None:
                f = findings[verdict.signature] = {"description": verdict.description,
                                                   "scope": verdict.scope, "costly": False,
                                                   "sessions": set()}
                if coined:
                    known.append((verdict.signature, verdict.description))
            if verdict.scope == ledgers.CROSS_REPO:
                f["scope"] = ledgers.CROSS_REPO
            f["costly"] = f["costly"] or verdict.costly
            f["sessions"].add(candidate.session)
        elif verdict.verdict == "harness":
            harness[candidate.grouping_key or CORRECTION_KEY] += 1
    return findings, harness, not_judged, real


def _one_line(err):
    lines = str(err).strip().splitlines()
    return lines[0] if lines else type(err).__name__


def _over_budget(proposal, rules):
    return proposal.adds > 0 and rules.size + proposal.adds > rules.budget


def _draft(judge, entry, covering, need_removal=False):
    """One draft call. A Proposal must sit on a Rung above the covering rule's
    and the earlier fix's; one that does not is a failed draft."""
    try:
        proposal = judge.draft(entry, covering, entry["fix_rung"], need_removal=need_removal)
        below = [r for r in (covering and covering.rung, entry["fix_rung"]) if r]
        if proposal is not None and not all(higher(proposal.rung, r) for r in below):
            raise JudgeError("Rung %s is not above %s" % (proposal.rung, " or ".join(below)))
    except Exception as err:
        raise PassFailed("the draft for %s failed: %s" % (entry["id"], _one_line(err)))
    return proposal


def _read_rulings(ledger, tracker):
    """Each proposed Lesson whose Pass issue has a ticket naming it becomes
    approved; one whose Pass issue is closed with no such ticket becomes
    rejected. While its issue is open, a Proposal with no ticket stays
    proposed. A failed read fails the Pass."""
    by_issue = collections.defaultdict(list)
    for entry in ledger.with_status(ledgers.PROPOSED):
        if entry["pass_issue"]:
            by_issue[entry["pass_issue"]].append(entry)
    for issue, entries in sorted(by_issue.items()):
        try:
            ruling = tracker.rulings(issue)
        except Exception as err:
            raise PassFailed("the rulings could not be read: %s" % _one_line(err))
        for entry in entries:
            if entry["id"] in ruling.tickets:
                entry["status"], entry["ticket"] = ledgers.APPROVED, ruling.tickets[entry["id"]]
            elif ruling.closed:
                entry["status"] = ledgers.REJECTED


def _landed_commits(history):
    """Every commit on main carrying a fixed line. Every main branch is read
    in full: a fast-forward landing keeps the committer date of the build,
    which can fall before the last Pass. An unreadable repository fails the
    Pass."""
    try:
        return history.fixed_line_commits(None)
    except Exception as err:
        raise PassFailed("the Commit history could not be read: %s" % _one_line(err))


def _land(ledger, found):
    """An approved Lesson named by a commit's Lesson line lands, recording
    the Rung of its Proposal and the commit. A commit that landed an earlier
    fix of the same Lesson (fix_commits) does not land it again."""
    for commit in found:
        entry = next((e for e in ledger.with_status(ledgers.APPROVED)
                      if e["id"] == commit.lines.get("Lesson")
                      and commit.sha not in e["fix_commits"]), None)
        if entry is None:
            continue
        entry.update(status=ledgers.LANDED, fix_rung=entry["proposal_rung"],
                     fix_commit=commit.sha, landed_at=commit.at.isoformat(), after_fix=0)
        entry["fix_commits"].append(commit.sha)


def _did_it_hold(ledger, new_sessions, starts, record):
    """Count the new sessions of each landed or held Lesson that began after
    its landing commit; DID_NOT_HOLD_AT of them make it did not hold. A landed
    Lesson that stays under that for HELD_AFTER completed Passes since the
    landing commit (this one included) is held. A session whose start is not
    known is not counted. Returns the Lessons that did not hold this Pass."""
    not_held = []
    for entry in ledger.with_status(ledgers.LANDED, ledgers.HELD):
        landed = datetime.datetime.fromisoformat(entry["landed_at"])
        after = [s for s in new_sessions.get(entry["signature"], ())
                 if s in starts and starts[s] > landed]
        entry["after_fix"] += len(after)
        if entry["after_fix"] >= ledgers.DID_NOT_HOLD_AT:
            entry["status"] = ledgers.DID_NOT_HOLD
            not_held.append(entry)
            continue
        passes_since = 1 + sum(datetime.datetime.fromisoformat(p["run_at"]) > landed
                               for p in record)
        if entry["status"] == ledgers.LANDED and passes_since >= ledgers.HELD_AFTER:
            entry["status"] = ledgers.HELD
    return not_held


def _draft_all(ledger, judge, rules):
    """Ask the Judge which existing rule covers each Lesson to draft, then
    for its Proposal. A Lesson whose fix did not hold and already sits on the
    top Rung, or whose covering rule does, gets no Proposal and stays did not
    hold, for the user to rule on; it is not even matched when its fix is on
    the top Rung. An open Lesson whose covering rule sits on the top Rung
    becomes Debt, as does any Lesson when no proof can be written, or when a
    Proposal that takes the workflow file over its size budget names no
    removal even when asked once more. A failed match or draft fails the Pass."""
    drafted = []
    for entry in ledger.to_draft():
        again = entry["status"] == ledgers.DID_NOT_HOLD
        if again and entry["fix_rung"] == RUNGS[0]:
            continue
        try:
            covering = judge.match(entry, rules)
        except Exception as err:
            raise PassFailed("the match for %s failed: %s" % (entry["id"], _one_line(err)))
        entry["covering_rule"] = covering.rule if covering else None
        if RUNGS[0] in (covering and covering.rung, entry["fix_rung"]):
            if not again:
                ledger.make_debt(entry, ledgers.NO_HIGHER_RUNG)
            continue
        proposal = _draft(judge, entry, covering)
        if proposal is not None and _over_budget(proposal, rules) and not proposal.removal:
            proposal = _draft(judge, entry, covering, need_removal=True)
            if proposal is not None and _over_budget(proposal, rules) and not proposal.removal:
                ledger.make_debt(entry, ledgers.NO_REMOVAL)
                continue
        if proposal is None:
            ledger.make_debt(entry, ledgers.NO_PROOF)
            continue
        entry.update(status=ledgers.PROPOSED, proposal_rung=proposal.rung, ticket=None)
        drafted.append((entry, proposal, covering))
    return drafted


def _fix(entry):
    return "its %s fix in commit %s" % (entry["fix_rung"], (entry["fix_commit"] or "")[:12])


def _no_higher(entry):
    """Why a Lesson that did not hold gets no Proposal, in fixed words."""
    if entry["fix_rung"] == RUNGS[0]:
        return "Its fix was already a %s, so no Rung is higher" % RUNGS[0]
    return "The rule that covers it is already a %s, so no Rung is higher" % RUNGS[0]


def _issue_text(pass_id, now, drafted, harness, ledger, coverage, rules, not_held, cite,
                board):
    def ref(r):
        short = cite(r) if r else ""
        return " (%s)" % short if short else ""

    lines = ["Enhancer Pass %s, run %s." % (pass_id, now.strftime("%Y-%m-%d %H:%M UTC")),
             "",
             "Rule on each Proposal through triage: an approved Proposal becomes its own "
             "ticket naming its Lesson id.", ""]
    lines += board.section(now)
    lines += ["## New Proposals", ""]
    if not drafted:
        lines += ["None this Pass.", ""]
    for entry, proposal, covering in drafted:
        lines += ["### %s: %s" % (entry["id"], entry["description"]), "",
                  "- Sessions: %d" % ledgers.sessions_of(entry),
                  "- Rung: %s" % proposal.rung]
        if covering:
            lines.append("- Moves up from the %s that covers it now: %s"
                         % (covering.rung, covering.rule))
        if entry["fix_commit"]:
            lines.append("- Proposed again: %s did not hold." % _fix(entry))
        lines += ["- Change: %s" % proposal.change,
                  "- Proof: %s (%s)" % (proposal.proof, PROOF_FOR_RUNG[proposal.rung]),
                  "- Also: %s." % ROUTING_PROOF]
        if proposal.adds:
            lines.append("- Workflow file: adds about %d bytes; %d bytes, size budget %d"
                         % (proposal.adds, rules.size, rules.budget))
        if proposal.removal:
            lines.append("- Removes: %s" % proposal.removal)
        lines.append("")
    new = {e["id"] for e, _, _ in drafted}
    waiting = [e for e in ledger.with_status(ledgers.PROPOSED) if e["id"] not in new]
    lines += ["## Proposals waiting on a ruling", ""]
    lines += ["- %s: %s%s" % (e["id"], e["description"], ref(e["pass_issue"]))
              for e in waiting] or ["None."]
    lines += ["", "## Proposals approved and waiting to land", ""]
    lines += ["- %s: %s%s" % (e["id"], e["description"], ref(e["ticket"]))
              for e in ledger.with_status(ledgers.APPROVED)] or ["None."]
    lines += ["", "## Fixes that did not hold", ""]
    for e in not_held:
        if e["id"] in new:
            lines.append("- %s: %s Sessions after %s: %d. Proposed again above."
                         % (e["id"], e["description"], _fix(e), e["after_fix"]))
    for e in ledger.with_status(ledgers.DID_NOT_HOLD):
        lines.append("- %s: %s Sessions after %s: %d. %s and there is no Proposal; rule "
                     "on it." % (e["id"], e["description"], _fix(e), e["after_fix"],
                                 _no_higher(e)))
    if lines[-1] == "":
        lines.append("None.")
    lines += ["", "## Harness faults", ""]
    lines += ["- %s: %d" % (key, n) for key, n in sorted(harness.items())] or ["None."]
    project = [e for e in ledger.lessons if e["scope"] != ledgers.CROSS_REPO
               and e["status"] != ledgers.SEEN]
    debt = [e for e in ledger.lessons if e["status"] == ledgers.DEBT]
    lines += ["", "## Project-specific Lessons", "", "%d" % len(project), "", "## Debt", ""]
    lines += ["- %s: %s%s" % (e["id"], e["description"],
                              " Debt because %s." % e["debt_reason"]
                              if e.get("debt_reason") else "")
              for e in debt] or ["None."]
    lines += ["", "## Coverage", ""]
    lines += ["- Sessions read: %s" % ", ".join("%s %d" % kv for kv in coverage["read"].items()),
              "- Sessions skipped (working folder under the temp directory): %d"
              % coverage["skipped"],
              "- Sessions that could not be read: %d" % coverage["unreadable"],
              "- Candidates by signal: %s"
              % ", ".join("%s %d" % (s, coverage["signals"].get(s, 0)) for s in filters.SIGNALS),
              "- Candidates carried from the last Pass: %d" % coverage["carried"],
              "- Candidates: %d found, %d judged, %d not judged"
              % (coverage["candidates"], coverage["candidates"] - coverage["not_judged"],
                 coverage["not_judged"])]
    if coverage["lost"]:
        lines.append("- Candidates the last Pass did not judge, lost because its Evidence "
                     "is gone: %d" % coverage["lost"])
    if coverage["not_judged"]:
        lines.append("- Candidates not judged go first in the next Pass.")
    lines += ["", "## Cost", "",
              "- This Pass: %d tokens across its Judge calls, cache reads and writes included."
              % coverage["tokens"]
              if coverage.get("tokens") is not None else
              "- This Pass: the Judge did not report its token use."]
    backfill = coverage.get("backfill")
    if backfill:
        lines += ["- Baseline, paid once by this first Pass: the %d weeks from %s, %d Judge "
                  "calls on their Candidates and %d count rounds calls, one per ticket commit, "
                  "%d Judge calls in all."
                  % (scoreboards.BACKFILL_WEEKS, backfill["from"], backfill["judge_calls"],
                     backfill["count_rounds_calls"],
                     backfill["judge_calls"] + backfill["count_rounds_calls"])]
    return "Enhancer Pass %s" % now.strftime("%Y-%m-%d"), "\n".join(lines) + "\n"


def run_pass(sources, judge, tracker, history, store, now, repo=REPO):
    now = now.astimezone(datetime.timezone.utc)
    pass_id = now.strftime(PASS_ID)
    tokens_before = getattr(judge, "tokens", None)
    ledger_path, record_path, evidence_folder = _store_paths(store)
    refused = trust.refusal(store, JUDGE_MODEL, JUDGE_EFFORT)
    if refused:
        raise PassFailed("the trust gate refused: %s" % refused)
    try:
        record = _load_record(record_path)
        ledger = ledgers.Ledger.load(ledger_path)
        board = scoreboards.History.load(store)
    except (OSError, ValueError, KeyError) as err:
        raise PassFailed("the private store could not be read: %s" % err)
    since = _last_run(record)
    first = not record
    start = _backfill_start(now) if first else None
    try:
        rules = repo_rules.load(repo)
    except (OSError, ValueError) as err:
        raise PassFailed("the workflow's rules could not be read: %s" % err)

    try:
        carried, folders, starts, lost = _carried(evidence_folder, record)
        counted = _Evidence.counted(evidence_folder, folders, {p["id"] for p in record})
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise PassFailed("the last Pass's Evidence could not be read: %s" % err)

    # A Session source yields sessions that began after the time it is given.
    readings = [source.read(start - datetime.timedelta(microseconds=1) if first else since)
                for source in sources]
    read_sessions = sorted((s for r in readings for s in r.sessions), key=lambda s: s.start)
    folders.update((s.ref, s.folder) for s in read_sessions)
    starts.update((s.ref, s.start) for s in read_sessions)
    to_judge, over = _split(carried, filters.find_candidates(read_sessions), starts, first)
    found = to_judge + over

    excerpts = [text for c in found for text in (c.asked, c.before, c.event, c.after)]
    # Carried Candidates' folders too: their sessions were read by an earlier Pass.
    try:
        names = sorted(set(privacy.folder_names(folders.values())) | set(history.names()))
    except Exception as err:
        raise PassFailed("the Commit history could not be read: %s" % _one_line(err))

    def refusals(text):
        return privacy.refusals(text, excerpts, names)

    try:
        evidence = _Evidence(evidence_folder, pass_id, now, folders, starts)
        findings, harness, not_judged, real = _judge_all(to_judge, over, judge, ledger.known(),
                                                         evidence, refusals)
    except OSError as err:
        raise PassFailed("Evidence could not be written: %s" % err)
    new_sessions = {}
    for signature, f in findings.items():
        new = new_sessions[signature] = [s for s in f["sessions"]
                                         if signature not in counted.get(s, ())]
        ledger.record(pass_id, signature, f["description"], f["scope"], f["costly"], len(new))
    _read_rulings(ledger, tracker)
    landed = _landed_commits(history)
    _land(ledger, landed)
    not_held = _did_it_hold(ledger, new_sessions, starts, record)
    drafted = _draft_all(ledger, judge, rules)
    backfill = None
    if first:
        this_week = start + scoreboards.BACKFILL_WEEKS * scoreboards.WEEK
        rounds, tickets = _count_rounds(judge, history, start, this_week)
        backfill = {"from": start.date().isoformat(), "count_rounds_calls": tickets,
                    "judge_calls": sum(starts[c.session] < this_week for c in to_judge)}

    tokens_after = getattr(judge, "tokens", None)
    coverage = {"read": {r.kind: len(r.sessions) for r in readings},
                "skipped": sum(r.skipped for r in readings),
                "unreadable": sum(r.unreadable for r in readings),
                "candidates": len(found), "not_judged": not_judged, "carried": len(carried),
                "lost": lost,
                "signals": dict(collections.Counter(c.signal for c in found)),
                "backfill": backfill,
                "tokens": (tokens_after - tokens_before
                           if None not in (tokens_before, tokens_after) else None)}
    # The first Pass counts no ticket from before its baseline began.
    board.add([s.start for s in read_sessions], [starts[r] for r in real if r in starts],
              [c for c in landed if not first or c.at >= start], since)
    if first:
        board.backfill([start.date() + i * scoreboards.WEEK
                        for i in range(scoreboards.BACKFILL_WEEKS)], rounds)
    title, body = _issue_text(pass_id, now, drafted, harness, ledger, coverage, rules, not_held,
                              tracker.short_ref, board)

    reasons = refusals(title + "\n" + body)
    if reasons:
        raise PassFailed("the privacy check refused the issue: %s" % "; ".join(reasons))
    try:
        issue = tracker.post(title, body)
    except TrackerError as err:
        raise PassFailed("the post failed: %s" % err)

    for entry, _, _ in drafted:
        entry["pass_issue"] = issue
    ledger.save(ledger_path)
    board.save(store)
    record.append({"id": pass_id, "run_at": now.isoformat(), "issue": issue,
                   "coverage": coverage})
    ledgers.write_json(record_path, {"passes": record})
    _delete_old_evidence(evidence_folder, now)
    return Report(pass_id, issue, coverage, [e["id"] for e, _, _ in drafted])
