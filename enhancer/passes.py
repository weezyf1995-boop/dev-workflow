"""The Pass: one run of the Enhancer, the one deep module.

run_pass(sources, judge, tracker, store, now, repo=REPO) is handed its
collaborators (a list of Session sources, a Judge and a Tracker), a clock
reading, the path of the private store and the repository whose rules it
reads (enhancer/rules.py), and runs the whole pipeline:

  confirm the trust gate (the Judge's result in the private store, made on
  the pinned model and effort, clears both Bars); read the sessions that
  began since the last Pass; filter them to Candidates;
  put them in the Judge's order behind the Candidates the last Pass did not
  judge; judge at most JUDGE_CAP of them (writing Evidence for every one,
  judged or not, as it goes); record the real ones in the Lesson ledger
  under their signatures, counting each session once per signature across
  Passes (a carried Candidate's session may already be counted); for each
  cross-repo Lesson that has no Proposal, ask the Judge for the rule that
  already covers it and then for a Proposal (_draft_all says how a Lesson
  becomes Debt instead); write the issue; run
  the privacy check; post; and only after a successful post,
  save the Lesson ledger and the Pass record.

It returns a Report, or raises PassFailed with the reason. A failed Pass posts
nothing and saves nothing except Evidence already written, so it can simply be
run again.

The private store holds evidence/<pass id>.jsonl, ledger.json, passes.json and
the Judge's result (enhancer/trust.py).
It lives outside the repository.
"""
import collections
import datetime
import json
import os

from enhancer import candidates as filters
from enhancer import ledger as ledgers
from enhancer import privacy
from enhancer import rules as repo_rules
from enhancer import sessions
from enhancer import trust
from enhancer.judge import JUDGE_EFFORT, JUDGE_MODEL, PROOF_FOR_RUNG, RUNGS, JudgeError, higher
from enhancer.tracker import TrackerError

JUDGE_CAP = 150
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
    its issue. Writing and reading the line format both live here."""

    def __init__(self, folder, pass_id, now, folders):
        self.path = os.path.join(folder, pass_id + ".jsonl")
        self.written_at = now.isoformat()
        self.folders = folders  # session ref -> working folder
        os.makedirs(folder, exist_ok=True)

    @staticmethod
    def _lines(folder, pass_id):
        path = os.path.join(folder, pass_id + ".jsonl")
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    @staticmethod
    def not_judged(folder, pass_id):
        """(The Candidates a Pass did not judge, in its order, each with its
        session's working folder; how many it did not judge but cannot be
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
                data["grouping_key"], excerpt["before"], excerpt["event"], excerpt["after"]),
                data["folder"]))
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
        line = {"written_at": self.written_at, "signal": candidate.signal,
                "session": list(candidate.session), "folder": self.folders[candidate.session],
                "position": candidate.position,
                "grouping_key": candidate.grouping_key,
                "excerpt": {"before": candidate.before, "event": candidate.event,
                            "after": candidate.after},
                "judge": outcome}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")


def _carried(evidence_folder, record):
    """(Candidates the last Pass did not judge, their sessions' folders, how
    many of them were lost because the last Pass's Evidence is gone)."""
    if not record:
        return [], {}, 0
    found = _Evidence.not_judged(evidence_folder, record[-1]["id"])
    if found is None:
        return [], {}, record[-1]["coverage"].get("not_judged", 0)
    pairs, lost = found
    return [c for c, _ in pairs], {c.session: folder for c, folder in pairs}, lost


def _judge_order(carried, fresh):
    """The order a Pass judges in: Candidates carried from the last Pass;
    then blocks and denials, the largest grouping-key group first; then
    corrections, newest first. `fresh` comes in session order, oldest first."""
    events = [c for c in fresh if c.signal != filters.CORRECTION_SIGNAL]
    sizes = collections.Counter(c.grouping_key for c in events)
    events.sort(key=lambda c: (-sizes[c.grouping_key], c.grouping_key))
    corrections = [c for c in fresh if c.signal == filters.CORRECTION_SIGNAL]
    return carried + events + corrections[::-1]


def _judge_all(found, judge, known, evidence):
    """Judge the first JUDGE_CAP Candidates. Returns (findings by signature,
    Harness faults by grouping key, count not judged). A Candidate over the
    cap, or whose judge call fails, is not judged; its Evidence says so, and
    the next Pass judges it first. A signature coined by an earlier Candidate
    in this Pass is offered to the later ones."""
    findings, harness, not_judged = {}, collections.Counter(), 0
    known = list(known)
    for candidate in found[JUDGE_CAP:]:
        evidence.write(candidate, not_judged="over the cap")
    not_judged += len(found[JUDGE_CAP:])
    for candidate in found[:JUDGE_CAP]:
        try:
            verdict = judge.judge(candidate, known)
        except JudgeError as err:
            not_judged += 1
            evidence.write(candidate, error=str(err))
            continue
        except Exception as err:
            raise PassFailed("the Judge failed: %s: %s" % (type(err).__name__, err))
        evidence.write(candidate, verdict)
        if verdict.verdict == "real":
            f = findings.get(verdict.signature)
            if f is None:
                f = findings[verdict.signature] = {"description": verdict.description,
                                                   "scope": verdict.scope, "costly": False,
                                                   "sessions": set()}
                if verdict.signature not in (s for s, _ in known):
                    known.append((verdict.signature, verdict.description))
            if verdict.scope == ledgers.CROSS_REPO:
                f["scope"] = ledgers.CROSS_REPO
            f["costly"] = f["costly"] or verdict.costly
            f["sessions"].add(candidate.session)
        elif verdict.verdict == "harness":
            harness[candidate.grouping_key or CORRECTION_KEY] += 1
    return findings, harness, not_judged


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


def _draft_all(ledger, judge, rules):
    """Ask the Judge which existing rule covers each Lesson to draft, then
    for its Proposal. A Lesson becomes Debt, with its reason, when the rule
    or earlier fix already sits on the top Rung, when no proof can be written,
    or when a Proposal that takes the workflow file over its size budget
    names no removal even when asked once more. A failed match or draft fails
    the Pass."""
    drafted = []
    for entry in ledger.to_draft():
        try:
            covering = judge.match(entry, rules)
        except Exception as err:
            raise PassFailed("the match for %s failed: %s" % (entry["id"], _one_line(err)))
        entry["covering_rule"] = covering.rule if covering else None
        if RUNGS[0] in (covering and covering.rung, entry["fix_rung"]):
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
        entry["status"] = ledgers.PROPOSED
        drafted.append((entry, proposal, covering))
    return drafted


def _issue_text(pass_id, now, drafted, harness, ledger, coverage, rules):
    lines = ["Enhancer Pass %s, run %s." % (pass_id, now.strftime("%Y-%m-%d %H:%M UTC")),
             "",
             "Rule on each Proposal through triage: an approved Proposal becomes its own "
             "ticket naming its Lesson id.",
             "", "## New Proposals", ""]
    if not drafted:
        lines += ["None this Pass.", ""]
    for entry, proposal, covering in drafted:
        lines += ["### %s: %s" % (entry["id"], entry["description"]), "",
                  "- Sessions: %d" % ledgers.sessions_of(entry),
                  "- Rung: %s" % proposal.rung]
        if covering:
            lines.append("- Moves up from the %s that covers it now: %s"
                         % (covering.rung, covering.rule))
        lines += ["- Change: %s" % proposal.change,
                  "- Proof: %s (%s)" % (proposal.proof, PROOF_FOR_RUNG[proposal.rung]),
                  "- Also: %s." % ROUTING_PROOF]
        if proposal.adds:
            lines.append("- Workflow file: adds about %d bytes; %d bytes, size budget %d"
                         % (proposal.adds, rules.size, rules.budget))
        if proposal.removal:
            lines.append("- Removes: %s" % proposal.removal)
        lines.append("")
    lines += ["## Harness faults", ""]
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
    return "Enhancer Pass %s" % now.strftime("%Y-%m-%d"), "\n".join(lines) + "\n"


def run_pass(sources, judge, tracker, store, now, repo=REPO):
    now = now.astimezone(datetime.timezone.utc)
    pass_id = now.strftime("P-%Y%m%dT%H%M%SZ")
    ledger_path, record_path, evidence_folder = _store_paths(store)
    refused = trust.refusal(store, JUDGE_MODEL, JUDGE_EFFORT)
    if refused:
        raise PassFailed("the trust gate refused: %s" % refused)
    try:
        record = _load_record(record_path)
        ledger = ledgers.Ledger.load(ledger_path)
    except (OSError, ValueError, KeyError) as err:
        raise PassFailed("the private store could not be read: %s" % err)
    since = _last_run(record)
    try:
        rules = repo_rules.load(repo)
    except (OSError, ValueError) as err:
        raise PassFailed("the workflow's rules could not be read: %s" % err)

    try:
        carried, folders, lost = _carried(evidence_folder, record)
        counted = _Evidence.counted(evidence_folder, folders, {p["id"] for p in record})
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise PassFailed("the last Pass's Evidence could not be read: %s" % err)

    readings = [source.read(since) for source in sources]
    read_sessions = sorted((s for r in readings for s in r.sessions), key=lambda s: s.start)
    found = _judge_order(carried, filters.find_candidates(read_sessions))
    folders.update((s.ref, s.folder) for s in read_sessions)

    try:
        evidence = _Evidence(evidence_folder, pass_id, now, folders)
        findings, harness, not_judged = _judge_all(found, judge, ledger.known(), evidence)
    except OSError as err:
        raise PassFailed("Evidence could not be written: %s" % err)
    for signature, f in findings.items():
        new = [s for s in f["sessions"] if signature not in counted.get(s, ())]
        ledger.record(pass_id, signature, f["description"], f["scope"], f["costly"], len(new))
    drafted = _draft_all(ledger, judge, rules)

    coverage = {"read": {r.kind: len(r.sessions) for r in readings},
                "skipped": sum(r.skipped for r in readings),
                "unreadable": sum(r.unreadable for r in readings),
                "candidates": len(found), "not_judged": not_judged, "carried": len(carried),
                "lost": lost,
                "signals": dict(collections.Counter(c.signal for c in found))}
    title, body = _issue_text(pass_id, now, drafted, harness, ledger, coverage, rules)

    excerpts = [text for c in found for text in (c.before, c.event, c.after)]
    # Carried Candidates' folders too: their sessions were read by an earlier Pass.
    names = privacy.folder_names(folders.values())
    reasons = privacy.refusals(title + "\n" + body, excerpts, names)
    if reasons:
        raise PassFailed("the privacy check refused the issue: %s" % "; ".join(reasons))
    try:
        issue = tracker.post(title, body)
    except TrackerError as err:
        raise PassFailed("the post failed: %s" % err)

    for entry, _, _ in drafted:
        entry["pass_issue"] = issue
    ledger.save(ledger_path)
    record.append({"id": pass_id, "run_at": now.isoformat(), "issue": issue,
                   "coverage": coverage})
    ledgers.write_json(record_path, {"passes": record})
    return Report(pass_id, issue, coverage, [e["id"] for e, _, _ in drafted])
