"""The Lesson ledger: one entry per signature, private, holding no transcript text.

An entry: id, signature, description, scope, costly, passes_seen ([{"pass",
"sessions"}], the distinct sessions it appeared in per Pass), covering_rule
(the Judge's words for the existing rule that covers it), pass_issue, ticket,
fix_rung, fix_commit, status and debt_reason (one of DEBT_REASONS, set when
it became Debt; an entry saved before the field existed has none). A Pass
reads each session once and does not count again a session an earlier Pass
counted under the same signature (a Candidate it carried may come from one), so the per-Pass counts
add up to distinct sessions across every Pass. A Pass whose occurrences all
came from sessions already counted still gets a row, with 0 sessions: the row
is where that Pass's costly or cross-repo occurrence updates the entry, and it
shows the signature recurred in that Pass. A ledger saved before passes_seen
had its name stored it as "passes"; load renames it. Entries are grouped by exact
signature; an entry is cross-repo once any occurrence is judged cross-repo, and
a signature is a Lesson once it reaches LESSON_AT sessions or any occurrence
is costly.

Statuses moved between so far: seen (recorded, not yet a Lesson), open (a
Lesson with no Proposal yet), proposed and debt. The rest of the lifecycle in
docs/show-me/48-model.md comes in later tickets.
"""
import json
import os

SEEN, OPEN, PROPOSED, DEBT = "seen", "open", "proposed", "debt"
CROSS_REPO = "cross-repo"
LESSON_AT = 2  # distinct sessions that make a signature a Lesson
# Why a Lesson is Debt, in fixed words.
NO_PROOF = "no proof can be written"
NO_REMOVAL = "it adds to the workflow file past its size budget and names no removal"
NO_HIGHER_RUNG = "the rule that covers it is already a check or lint rule, so no Rung is higher"
DEBT_REASONS = (NO_PROOF, NO_REMOVAL, NO_HIGHER_RUNG)


def sessions_of(entry):
    return sum(p["sessions"] for p in entry["passes_seen"])


class Ledger:
    def __init__(self, lessons=None):
        self.lessons = lessons or []

    @classmethod
    def load(cls, path):
        if not os.path.exists(path):
            return cls()
        with open(path, encoding="utf-8") as f:
            lessons = json.load(f)["lessons"]
        for entry in lessons:
            if "passes" in entry and "passes_seen" not in entry:
                entry["passes_seen"] = entry.pop("passes")
        return cls(lessons)

    def save(self, path):
        write_json(path, {"lessons": self.lessons})

    def known(self):
        return [(e["signature"], e["description"]) for e in self.lessons]

    def entry(self, signature):
        return next((e for e in self.lessons if e["signature"] == signature), None)

    def record(self, pass_id, signature, description, scope, costly, sessions):
        """Add one Pass's real occurrences of a signature, then move a seen
        entry to open when it has become a Lesson."""
        entry = self.entry(signature)
        if entry is None:
            entry = {"id": "L-%04d" % (len(self.lessons) + 1), "signature": signature,
                     "description": description, "scope": scope, "costly": False,
                     "passes_seen": [],
                     "covering_rule": None, "pass_issue": None, "ticket": None,
                     "fix_rung": None, "fix_commit": None, "status": SEEN,
                     "debt_reason": None}
            self.lessons.append(entry)
        if scope == CROSS_REPO:
            entry["scope"] = CROSS_REPO
        entry["costly"] = entry["costly"] or costly
        entry["passes_seen"].append({"pass": pass_id, "sessions": sessions})
        if entry["status"] == SEEN and (sessions_of(entry) >= LESSON_AT or entry["costly"]):
            entry["status"] = OPEN
        return entry

    @staticmethod
    def make_debt(entry, reason):
        entry["status"] = DEBT
        entry["debt_reason"] = reason

    def to_draft(self):
        """Cross-repo Lessons with no Proposal yet."""
        return [e for e in self.lessons if e["status"] == OPEN and e["scope"] == CROSS_REPO]


def write_json(path, data):
    """Write through a temporary file, so a crash never leaves half a store."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
