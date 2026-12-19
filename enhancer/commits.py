"""Commit history: commits on the main branch of each local repository on a
private list, read with git and never written.

Two operations:
  fixed_line_commits(since) -> [Commit]   the commits on each main branch
      since that time (all of them when since is None) whose message carries
      any of the fixed commit lines (FIXED_LINES), oldest first. The time is
      the committer date, which a fast-forward landing keeps from the build,
      so a Pass looking for landed fixes passes None.
  all_messages(start, end) -> [Message]   for the first Pass's backfill: every
      commit on each main branch whose committer date falls in [start, end),
      with its whole message, oldest first.
  names() -> the names of the repositories on the private list (folder names
      and origin repository names), which the privacy check refuses.
An unreadable repository, or a list that cannot be read, raises
CommitHistoryError, which fails the Pass. Its reason never names a repository.

The list lives in the private store, outside this repository: LIST_FILE, one
absolute path per line, with # comments and blank lines ignored. A missing
list means no private repositories. This repository is always read as well;
its name is public, so it is not among names() unless the list names it.
"""
import datetime
import os
import re
import subprocess
from collections import namedtuple

LIST_FILE = "repositories.txt"
FIXED_LINES = ("Fix-rounds", "Ticket-tokens", "Lesson")
FIXED_LINE = re.compile(r"^(%s): (\S+)\s*$" % "|".join(FIXED_LINES), re.M)
# Where a repository's main branch is found, in order.
MAIN_REFS = ("refs/heads/main", "refs/heads/master",
             "refs/remotes/origin/main", "refs/remotes/origin/master")
TIMEOUT = 120

# at is the committer time (when the commit landed on main), timezone-aware;
# lines is {fixed line name: value}.
Commit = namedtuple("Commit", "sha at lines")
# message is the commit's whole message. It is private when its repository is.
Message = namedtuple("Message", "sha at message")


class CommitHistoryError(Exception):
    pass


def fixed_lines(message):
    return {name: value for name, value in FIXED_LINE.findall(message)}


def read_list(path):
    """The absolute paths on the private list; [] when there is no list."""
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            lines = [line.strip() for line in f]
    except (OSError, UnicodeDecodeError):
        raise CommitHistoryError("the repository list could not be read")
    repos = [line for line in lines if line and not line.startswith("#")]
    for i, repo in enumerate(repos, 1):
        if not os.path.isabs(repo):
            raise CommitHistoryError("entry %d on the repository list is not an absolute path"
                                     % i)
    return repos


def _git(repo, *args):
    return subprocess.run(["git", "-C", repo] + list(args), capture_output=True, text=True,
                          timeout=TIMEOUT)


def _remote_name(url):
    name = re.split(r"[/:]", url.strip().rstrip("/"))[-1]
    return name[:-4] if name.endswith(".git") else name


class GitHistory:
    def __init__(self, repos, private=()):
        self.repos = list(repos)      # every repository read
        self.private = list(private)  # the ones whose names are private

    @classmethod
    def from_store(cls, store, this_repo):
        private = read_list(os.path.join(store, LIST_FILE))
        repos = private + [this_repo] if this_repo not in private else private
        return cls(repos, private)

    def _what(self, repo):
        if repo in self.private:
            return "repository %d on the list" % (self.private.index(repo) + 1)
        return "this repository"

    def names(self):
        found = set()
        for repo in self.private:
            found.add(os.path.basename(os.path.normpath(repo)))
            try:
                out = _git(repo, "remote", "get-url", "origin")
            except (OSError, subprocess.TimeoutExpired):
                continue
            if out.returncode == 0 and out.stdout.strip():
                found.add(_remote_name(out.stdout))
        return sorted(n for n in found if n)

    def _main(self, repo):
        for ref in MAIN_REFS:
            out = _git(repo, "rev-parse", "--verify", "--quiet", ref)
            if out.returncode == 0:
                return ref
        raise CommitHistoryError("%s has no main branch" % self._what(repo))

    def _log(self, repo, since=None):
        """Every commit on the main branch of one repository, as Messages,
        newest first. Raises CommitHistoryError naming it only by number."""
        try:
            if not os.path.isdir(repo):
                raise CommitHistoryError("%s could not be read" % self._what(repo))
            args = ["log", "-z", self._main(repo), "--format=%H %cI%n%B"]
            if since is not None:
                args.append("--since=%s" % since.isoformat())
            out = _git(repo, *args)
        except (OSError, subprocess.TimeoutExpired):
            raise CommitHistoryError("%s could not be read" % self._what(repo))
        if out.returncode != 0:
            raise CommitHistoryError("%s could not be read" % self._what(repo))
        found = []
        try:
            for record in out.stdout.split("\0"):
                if not record.strip():
                    continue
                head, _, message = record.partition("\n")
                sha, at = head.split(" ")
                found.append(Message(sha, datetime.datetime.fromisoformat(at), message))
        except ValueError:
            raise CommitHistoryError("%s gave a log that could not be parsed"
                                     % self._what(repo))
        return found

    def fixed_line_commits(self, since):
        found = []
        for repo in self.repos:
            for commit in self._log(repo, since):
                lines = fixed_lines(commit.message)
                if lines:
                    found.append(Commit(commit.sha, commit.at, lines))
        return sorted(found, key=lambda c: c.at)

    def all_messages(self, start, end):
        found = []
        for repo in self.repos:
            found += [m for m in self._log(repo, start) if start <= m.at < end]
        return sorted(found, key=lambda m: m.at)
