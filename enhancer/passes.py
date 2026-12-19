"""The Pass: one run of the Enhancer, the one deep module.

run_pass(sources, judge, tracker, store, now) is handed its collaborators (a
list of Session sources, a Judge and a Tracker), a clock reading and the path
of the private store, and runs the whole pipeline:

  read the sessions that began since the last Pass; filter them to Candidates;
  judge each (writing its Evidence as it goes); record the real ones in the
  Lesson ledger; draft a Proposal for each cross-repo Lesson that has none;
  write the issue; run the privacy check; post; and only after a successful
  post, save the Lesson ledger and the Pass record.

It returns a Report, or raises PassFailed with the reason. A failed Pass posts
nothing and saves nothing except Evidence already written, so it can simply be
run again.

The private store holds evidence/<pass id>.jsonl, ledger.json and passes.json.
It lives outside the repository.
"""
import collections
import datetime
import json
import os

from enhancer import candidates as filters
from enhancer import ledger as ledgers
from enhancer import privacy
from enhancer.judge import JudgeError
from enhancer.tracker import TrackerError

ROUTING_PROOF = "Every Proposal also needs a full routing eval run with no Regression."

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
    """Appends one line per judged Candidate to this Pass's Evidence file."""

    def __init__(self, folder, pass_id, now):
        self.path = os.path.join(folder, pass_id + ".jsonl")
        self.written_at = now.isoformat()
        os.makedirs(folder, exist_ok=True)

    def write(self, candidate, verdict=None, error=None):
        line = {"written_at": self.written_at, "signal": candidate.signal,
                "session": list(candidate.session), "position": candidate.position,
                "grouping_key": candidate.grouping_key,
                "excerpt": {"before": candidate.before, "block": candidate.block,
                            "after": candidate.after},
                "judge": verdict._asdict() if verdict else {"error": error}}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")


def _judge_all(found, judge, known, evidence):
    """Judge each Candidate. Returns (findings by signature, Harness faults by
    grouping key, count not judged). A signature coined by an earlier
    Candidate in this Pass is offered to the later ones."""
    findings, harness, not_judged = {}, collections.Counter(), 0
    known = list(known)
    for candidate in found:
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
            harness[candidate.grouping_key] += 1
    return findings, harness, not_judged


def _draft_all(ledger, judge):
    drafted = []
    for entry in ledger.to_draft():
        try:
            proposal = judge.draft(entry, entry["covering_rule"], entry["fix_rung"])
        except Exception as err:
            raise PassFailed("the draft for %s failed: %s" % (entry["id"], err))
        if proposal is None:
            entry["status"] = ledgers.DEBT
        else:
            entry["status"] = ledgers.PROPOSED
            drafted.append((entry, proposal))
    return drafted


def _issue_text(pass_id, now, drafted, harness, ledger, coverage):
    lines = ["Enhancer Pass %s, run %s." % (pass_id, now.strftime("%Y-%m-%d %H:%M UTC")),
             "",
             "Rule on each Proposal through triage: an approved Proposal becomes its own "
             "ticket naming its Lesson id.",
             "", "## New Proposals", ""]
    if not drafted:
        lines += ["None this Pass.", ""]
    for entry, proposal in drafted:
        lines += ["### %s: %s" % (entry["id"], entry["description"]), "",
                  "- Sessions: %d" % ledgers.sessions_of(entry),
                  "- Rung: %s" % proposal.rung,
                  "- Change: %s" % proposal.change,
                  "- Proof: %s %s" % (proposal.proof, ROUTING_PROOF)]
        if proposal.removal:
            lines.append("- Removes: %s" % proposal.removal)
        lines.append("")
    lines += ["## Harness faults", ""]
    lines += ["- %s: %d" % (key, n) for key, n in sorted(harness.items())] or ["None."]
    project = [e for e in ledger.lessons if e["scope"] != ledgers.CROSS_REPO
               and e["status"] != ledgers.SEEN]
    debt = [e for e in ledger.lessons if e["status"] == ledgers.DEBT]
    lines += ["", "## Project-specific Lessons", "", "%d" % len(project), "", "## Debt", ""]
    lines += ["- %s: %s" % (e["id"], e["description"]) for e in debt] or ["None."]
    lines += ["", "## Coverage", ""]
    lines += ["- Sessions read: %s" % ", ".join("%s %d" % kv for kv in coverage["read"].items()),
              "- Sessions skipped (working folder under the temp directory): %d"
              % coverage["skipped"],
              "- Sessions that could not be read: %d" % coverage["unreadable"],
              "- Candidates: %d found, %d judged, %d not judged"
              % (coverage["candidates"], coverage["candidates"] - coverage["not_judged"],
                 coverage["not_judged"])]
    return "Enhancer Pass %s" % now.strftime("%Y-%m-%d"), "\n".join(lines) + "\n"


def run_pass(sources, judge, tracker, store, now):
    now = now.astimezone(datetime.timezone.utc)
    pass_id = now.strftime("P-%Y%m%dT%H%M%SZ")
    ledger_path, record_path, evidence_folder = _store_paths(store)
    try:
        record = _load_record(record_path)
        ledger = ledgers.Ledger.load(ledger_path)
    except (OSError, ValueError, KeyError) as err:
        raise PassFailed("the private store could not be read: %s" % err)
    since = _last_run(record)

    readings = [source.read(since) for source in sources]
    sessions = [s for r in readings for s in r.sessions]
    found = filters.find_candidates(sessions)

    try:
        evidence = _Evidence(evidence_folder, pass_id, now)
        findings, harness, not_judged = _judge_all(found, judge, ledger.known(), evidence)
    except OSError as err:
        raise PassFailed("Evidence could not be written: %s" % err)
    for signature, f in findings.items():
        ledger.record(pass_id, signature, f["description"], f["scope"], f["costly"],
                      len(f["sessions"]))
    drafted = _draft_all(ledger, judge)

    coverage = {"read": {r.kind: len(r.sessions) for r in readings},
                "skipped": sum(r.skipped for r in readings),
                "unreadable": sum(r.unreadable for r in readings),
                "candidates": len(found), "not_judged": not_judged}
    title, body = _issue_text(pass_id, now, drafted, harness, ledger, coverage)

    excerpts = [text for c in found for text in (c.before, c.block, c.after)]
    names = privacy.folder_names(s.folder for s in sessions)
    reasons = privacy.refusals(title + "\n" + body, excerpts, names)
    if reasons:
        raise PassFailed("the privacy check refused the issue: %s" % "; ".join(reasons))
    try:
        issue = tracker.post(title, body)
    except TrackerError as err:
        raise PassFailed("the post failed: %s" % err)

    for entry, _ in drafted:
        entry["pass_issue"] = issue
    ledger.save(ledger_path)
    record.append({"id": pass_id, "run_at": now.isoformat(), "issue": issue,
                   "coverage": coverage})
    ledgers.write_json(record_path, {"passes": record})
    return Report(pass_id, issue, coverage, [e["id"] for e, _ in drafted])
