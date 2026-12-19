"""The Scoreboard history: per week, the counts behind the Scoreboard's three
numbers, kept in the private store outside the repository and never deleted.

A week runs Monday to Sunday in UTC and is named by its Monday. A session
counts in the week it began, a Candidate judged real in the week its session
began, and a ticket (a commit on main carrying a Fix-rounds or Ticket-tokens
line) in the week it landed, which is its commit's committer date: a commit
dated in a week that is already final is not counted. A week is final once a Pass has run after it
ended: a later Pass adds nothing to it, and only final weeks are shown, so a
Pass run mid-week adds to the counts and shows no part-week.

The first Pass backfills (enhancer/passes.py): for each of the BACKFILL_WEEKS
weeks before its own, fix rounds are the Judge's estimate from the ticket
commits' messages, the week is marked estimated, and tokens per ticket are
blank, since they cannot be known.

The three numbers: Candidates judged real per session read; fix rounds per
landed ticket; tokens per landed ticket. A week with no sessions, no landed
tickets or a blank count shows n/a for that number. A Slip is a number higher
than the same number the week before; a number that is n/a, or whose week
before is n/a, cannot Slip.

The store holds SCOREBOARD_FILE: {"weeks": [entry, ...]}, oldest first, each
entry holding the fields in FIELDS.
"""
import datetime
import json
import os

from enhancer.ledger import write_json

SCOREBOARD_FILE = "scoreboard.json"
SHOWN_WEEKS = 8
BACKFILL_WEEKS = 8
WEEK = datetime.timedelta(days=7)
NA = "n/a"
FIELDS = ("week_start", "real_candidates", "sessions_read", "tickets_landed", "fix_rounds",
          "ticket_tokens", "estimated")
COUNTS = ("real_candidates", "sessions_read", "tickets_landed")
BLANKABLE = ("fix_rounds", "ticket_tokens")  # None when a ticket's line was missing
TICKET_LINES = ("Fix-rounds", "Ticket-tokens")
HEADINGS = ("Week from", "Corrections and blocks per session", "Fix rounds per landed ticket",
            "Tokens per landed ticket")


def week_of(when):
    """The Monday, in UTC, of the week a time falls in."""
    day = when.astimezone(datetime.timezone.utc).date()
    return day - datetime.timedelta(days=day.weekday())


def _end(week):
    return datetime.datetime.combine(week + WEEK, datetime.time(), datetime.timezone.utc)


def _count(value):
    """A commit line's number, or None when it is not a whole number."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _sum(values):
    return None if any(v is None for v in values) else sum(values)


class History:
    def __init__(self, weeks=None):
        self.weeks = weeks or {}  # Monday (a date) -> entry

    @classmethod
    def load(cls, store):
        path = os.path.join(store, SCOREBOARD_FILE)
        if not os.path.exists(path):
            return cls()
        with open(path, encoding="utf-8") as f:
            text = f.read()
        try:
            weeks = {}
            for entry in json.loads(text)["weeks"]:
                week = datetime.date.fromisoformat(entry["week_start"])
                kept = {name: entry[name] for name in FIELDS}
                if (week.weekday() != 0 or week in weeks
                        or not all(_whole(kept[n]) for n in COUNTS)
                        or not all(kept[n] is None or _whole(kept[n]) for n in BLANKABLE)
                        or not isinstance(kept["estimated"], bool)):
                    raise ValueError
                weeks[week] = kept
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError("the Scoreboard history is malformed")
        return cls(weeks)

    def save(self, store):
        write_json(os.path.join(store, SCOREBOARD_FILE),
                   {"weeks": [self.weeks[w] for w in sorted(self.weeks)]})

    def _entry(self, week):
        entry = self.weeks.get(week)
        if entry is None:
            entry = self.weeks[week] = dict.fromkeys(FIELDS, 0)
            entry.update(week_start=week.isoformat(), estimated=False)
        return entry

    def add(self, session_starts, real_starts, commits, last_pass):
        """Add what this Pass read to every week not yet final: one per
        session by its start, one per Candidate judged real by its session's
        start. Tickets are counted afresh from every landed commit, since the
        Commit history is read in full each Pass, so a commit is never counted
        twice. last_pass is when the last Pass ran (None for the first)."""
        def open_week(when):
            week = week_of(when)
            return None if last_pass is not None and _end(week) <= last_pass else week

        for field, starts in (("sessions_read", session_starts),
                              ("real_candidates", real_starts)):
            for start in starts:
                week = open_week(start)
                if week is not None:
                    self._entry(week)[field] += 1
        tickets, seen = {}, set()
        for commit in commits:
            if commit.sha in seen or not any(n in commit.lines for n in TICKET_LINES):
                continue
            seen.add(commit.sha)
            week = open_week(commit.at)
            if week is not None:
                tickets.setdefault(week, []).append(commit.lines)
        for week, entry in self.weeks.items():
            if open_week(_end(week) - datetime.timedelta(seconds=1)) is not None:
                entry.update(tickets_landed=0, fix_rounds=0, ticket_tokens=0)
        for week, lines in tickets.items():
            self._entry(week).update(
                tickets_landed=len(lines),
                fix_rounds=_sum([_count(line.get("Fix-rounds")) for line in lines]),
                ticket_tokens=_sum([_count(line.get("Ticket-tokens")) for line in lines]))

    def backfill(self, weeks, rounds):
        """Set the tickets of each backfilled week from the Judge's estimates:
        rounds is {Monday: [fix rounds of each ticket landed that week]}.
        Tokens per ticket are blank and the week is marked estimated. This
        replaces what add() counted for those weeks, exact Fix-rounds lines
        included: a backfilled week's numbers are all estimates."""
        for week in weeks:
            found = rounds.get(week, [])
            self._entry(week).update(tickets_landed=len(found), fix_rounds=sum(found),
                                     ticket_tokens=None, estimated=True)

    @staticmethod
    def _numbers(entry):
        """The three numbers of a week, each a display string or NA."""
        if entry is None:
            return [NA] * 3
        sessions, tickets = entry["sessions_read"], entry["tickets_landed"]
        return ["%.2f" % (entry["real_candidates"] / sessions) if sessions else NA,
                "%.2f" % (entry["fix_rounds"] / tickets)
                if tickets and entry["fix_rounds"] is not None else NA,
                "%d" % round(entry["ticket_tokens"] / tickets)
                if tickets and entry["ticket_tokens"] is not None else NA]

    def section(self, now):
        """The Scoreboard section of the issue: the last SHOWN_WEEKS weeks
        that have ended, from the first week in the history, with any Slip
        marked. Fixed words and numbers only."""
        lines = ["## Scoreboard", ""]
        ended = [w for w in sorted(self.weeks) if _end(w) <= now]
        if not ended:
            return lines + ["No week has ended since the Scoreboard began.", ""]
        last = week_of(now) - WEEK
        first = max(min(ended), last - (SHOWN_WEEKS - 1) * WEEK)
        weeks = [first + i * WEEK for i in range((last - first) // WEEK + 1)]
        lines += ["Weeks run Monday to Sunday, UTC. A Slip is a number higher than the "
                  "week before.", "",
                  "| %s |" % " | ".join(HEADINGS), "|" + "---|" * len(HEADINGS)]
        before = self._numbers(self.weeks.get(first - WEEK))
        for week in weeks:
            entry = self.weeks.get(week)
            numbers = self._numbers(entry)
            cells = []
            for i, (now_n, then_n) in enumerate(zip(numbers, before)):
                cell = now_n
                if NA not in (now_n, then_n) and float(now_n) > float(then_n):
                    cell += " (Slip)"
                if i == 1 and entry and entry["estimated"] and now_n != NA:
                    cell += " (estimated)"
                cells.append(cell)
            lines.append("| %s | %s |" % (week.isoformat(), " | ".join(cells)))
            before = numbers
        return lines + [""]
