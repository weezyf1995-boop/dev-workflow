#!/usr/bin/env python3
"""Run one Enhancer Pass over this machine's sessions and open one issue.

Usage: python3 -B enhancer/run.py [--store DIR] [--transcripts DIR]
                                  [--dry-run FILE] [--repo OWNER/NAME]

--store is the private folder that holds Evidence, the Lesson ledger and the
Pass record. It must be outside this repository. Without the flag the
ENHANCER_STORE environment variable names it; with neither, nothing runs.
--transcripts overrides where the VPS Session source reads (default: the
projects folder of the Claude Code config directory).
--dry-run writes the issue to FILE instead of posting it; everything else,
the real Judge, the private store and reading rulings (read-only) included,
runs as normal.
The Commit history reads the main branch of this repository and of every
repository on the private list in the store (enhancer/commits.py, LIST_FILE).
--repo names the GitHub repository to post to (default: the one gh finds from
this repository's checkout, whatever the current folder).
A store with no Pass record makes this the first Pass, which backfills the
eight weeks before it as a baseline (enhancer/passes.py) and costs up to 150
Judge calls a week plus one per ticket commit in those weeks.

Prints one line naming the Pass and its issue. Exits 0 on success, 1 when the
Pass failed (one line on stderr with the reason; nothing was posted and only
Evidence was saved), and 2 on a usage error.

It runs unattended, as the weekly timer runs it: it asks nothing, needs no
terminal and does not depend on the current folder. It writes only inside
the private store and the --dry-run file; it makes no commits.
"""
import argparse
import datetime
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from enhancer import commits  # noqa: E402
from enhancer import judge as judges  # noqa: E402
from enhancer import passes  # noqa: E402
from enhancer import sessions  # noqa: E402
from enhancer import tracker as trackers  # noqa: E402
STORE_ENV = "ENHANCER_STORE"


def resolve_store(flag):
    """The private store's absolute path, or (None, why not)."""
    store = flag or os.environ.get(STORE_ENV)
    if not store:
        return None, "no private store: pass --store DIR or set %s" % STORE_ENV
    store = os.path.realpath(store)
    if sessions.under(store, REPO):
        return None, "the private store must be outside this repository"
    return store, None


def make_tracker(repo, dry_run):
    github = trackers.GitHubTracker(repo, cwd=REPO)
    return trackers.FileTracker(dry_run, reader=github) if dry_run else github


def _one_line(err):
    lines = str(err).strip().splitlines()
    return lines[0] if lines else ""


def main(argv=None, now=None, judge=None, history=None):
    parser = argparse.ArgumentParser(description="Run one Enhancer Pass.")
    parser.add_argument("--store")
    parser.add_argument("--transcripts")
    parser.add_argument("--dry-run", metavar="FILE")
    parser.add_argument("--repo")
    args = parser.parse_args(argv)
    store, problem = resolve_store(args.store)
    if problem:
        print("enhancer: %s" % problem, file=sys.stderr)
        return 2
    tracker = make_tracker(args.repo, args.dry_run)
    try:
        history = history or commits.GitHistory.from_store(store, REPO)
        report = passes.run_pass([sessions.VpsSessions(args.transcripts)],
                                 judge or judges.ClaudeJudge(), tracker, history, store,
                                 now or datetime.datetime.now(datetime.timezone.utc))
    except commits.CommitHistoryError as err:
        print("enhancer: Pass failed: the Commit history could not be read: %s"
              % _one_line(err), file=sys.stderr)
        return 1
    except passes.PassFailed as err:
        print("enhancer: Pass failed: %s" % _one_line(err), file=sys.stderr)
        return 1
    except Exception as err:  # unattended: one line, never a traceback
        # Only the type: the message could carry a private path into the journal.
        print("enhancer: Pass failed: unexpected %s" % type(err).__name__, file=sys.stderr)
        return 1
    print("Pass %s: %d Proposals, issue %s" % (report.pass_id, len(report.proposals), report.issue))
    return 0


if __name__ == "__main__":
    sys.exit(main())
