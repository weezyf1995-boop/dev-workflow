"""The Lesson ledger: one entry per signature, private, holding no transcript text.

An entry: id, signature, description, scope, costly, passes ([{"pass",
"sessions"}], the distinct sessions it appeared in per Pass), covering_rule,
pass_issue, ticket, fix_rung, fix_commit and status. A Pass reads each session
once, so the per-Pass counts add up to distinct sessions across every Pass.

Statuses this ticket moves between: seen (recorded, not yet a Lesson), open (a
Lesson with no Proposal yet), proposed and debt. The rest of the lifecycle in
docs/show-me/48-model.md comes in later tickets.
"""
import json
import os

SEEN, OPEN, PROPOSED, DEBT = "seen", "open", "proposed", "debt"
CROSS_REPO = "cross-repo"
LESSON_AT = 2  # distinct sessions that make a signature a Lesson


def sessions_of(entry):
    return sum(p["sessions"] for p in entry["passes"])


class Ledger:
    def __init__(self, lessons=None):
        self.lessons = lessons or []

    @classmethod
    def load(cls, path):
        if not os.path.exists(path):
            return cls()
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f)["lessons"])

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
                     "description": description, "scope": scope, "costly": False, "passes": [],
                     "covering_rule": None, "pass_issue": None, "ticket": None,
                     "fix_rung": None, "fix_commit": None, "status": SEEN}
            self.lessons.append(entry)
        if scope == CROSS_REPO:
            entry["scope"] = CROSS_REPO
        entry["costly"] = entry["costly"] or costly
        entry["passes"].append({"pass": pass_id, "sessions": sessions})
        if entry["status"] == SEEN and (sessions_of(entry) >= LESSON_AT or entry["costly"]):
            entry["status"] = OPEN
        return entry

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
