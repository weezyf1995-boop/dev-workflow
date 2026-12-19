"""Trackers: where a Pass posts its issue.

Two operations:
  post(title, body) -> a reference to the issue.
  rulings(issue) -> Ruling: whether that earlier Pass issue is closed, and
      {Lesson id: ticket reference} for the Lesson ids a ticket names. An
      issue a dry run wrote to a file ("file:" reference) is open with no
      tickets, so a real Pass after a dry run still runs.
  short_ref(ref) -> how an issue or ticket is cited in a Pass issue ("#n"),
      or "" when it is not one of the Tracker's issues.
A failed post or a failed read of rulings raises TrackerError, which fails
the Pass.

GitHubTracker opens an issue with the needs-triage label through the gh CLI,
and reads rulings with gh, read-only. A ticket is any issue created at or
after the Pass issue that names a Lesson id, other than a Pass issue (a later
Pass issue lists waiting Lesson ids too, and is not a ticket).
FileTracker is the dry run: it writes the issue to a file and posts nothing.
It reads rulings on a real issue through the reader it is given (read-only);
an issue it wrote to a file is never ruled on. A ruling read that hits
ISSUE_LIMIT fails rather than miss a ticket.
"""
import json
import os
import re
import subprocess
from collections import namedtuple

LABEL = "needs-triage"
TITLE_PREFIX = "Enhancer Pass"
LESSON_ID = re.compile(r"(?<![\w-])(L-\d{4,})(?![\w-])")
ISSUE_URL = re.compile(r"^https://github\.com/([^/\s]+/[^/\s]+)/issues/\d+$")
ISSUE_LIMIT = 1000

Ruling = namedtuple("Ruling", "closed tickets")
NO_RULING = Ruling(False, {})
FILE_REF = "file:"


def _short(ref):
    return "#" + ref.rsplit("/", 1)[1] if ref and ISSUE_URL.match(ref) else ""


class TrackerError(Exception):
    pass


def tickets_in(issues, pass_issue, since):
    """{Lesson id: ticket url} from gh's issue list: issues created at or
    after `since` that are not Pass issues; the earliest ticket wins."""
    found = {}
    for issue in sorted(issues, key=lambda i: i["createdAt"]):
        if issue["url"] == pass_issue or issue["title"].startswith(TITLE_PREFIX):
            continue
        if issue["createdAt"] < since:
            continue
        for lesson in LESSON_ID.findall(issue["title"] + "\n" + (issue.get("body") or "")):
            found.setdefault(lesson, issue["url"])
    return found


class GitHubTracker:
    def __init__(self, repo=None, cwd=None):
        self.repo = repo  # owner/name; None means the repository gh finds from cwd
        self.cwd = cwd  # the folder gh runs in; None means the current one

    def _gh(self, args, repo):
        cmd = ["gh"] + args + (["--repo", repo] if repo else [])
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=120,
                                 cwd=self.cwd, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as err:
            raise TrackerError("gh %s failed: %s" % (args[1], err))
        if out.returncode != 0:
            raise TrackerError("gh %s exit %s" % (" ".join(args[:2]), out.returncode))
        try:
            return json.loads(out.stdout)
        except ValueError:
            raise TrackerError("gh %s gave no JSON" % " ".join(args[:2]))

    short_ref = staticmethod(_short)

    def rulings(self, issue):
        if issue.startswith(FILE_REF):
            return NO_RULING
        url = ISSUE_URL.match(issue or "")
        repo = url.group(1) if url else self.repo
        view = self._gh(["issue", "view", issue, "--json", "state,createdAt,url"], repo)
        try:
            closed, since = view["state"].upper() == "CLOSED", view["createdAt"]
            listed = self._gh(["issue", "list", "--state", "all", "--limit", str(ISSUE_LIMIT),
                               "--search", "created:>=%s" % since[:10],
                               "--json", "number,title,body,createdAt,url"], repo)
            if len(listed) >= ISSUE_LIMIT:
                raise TrackerError("more than %d issues since the Pass issue; tickets could "
                                   "be missed" % (ISSUE_LIMIT - 1))
            return Ruling(closed, tickets_in(listed, view["url"], since))
        except (KeyError, TypeError, AttributeError) as err:
            raise TrackerError("gh gave an unexpected shape: %s" % type(err).__name__)

    def post(self, title, body):
        cmd = ["gh", "issue", "create", "--title", title, "--body-file", "-", "--label", LABEL]
        if self.repo:
            cmd += ["--repo", self.repo]
        try:
            out = subprocess.run(cmd, input=body, capture_output=True, text=True, timeout=120,
                                 cwd=self.cwd)
        except (OSError, subprocess.TimeoutExpired) as err:
            raise TrackerError("gh issue create failed: %s" % err)
        if out.returncode != 0:
            raise TrackerError("gh issue create exit %s" % out.returncode)
        lines = out.stdout.strip().splitlines()
        return lines[-1] if lines else ""


class FileTracker:
    def __init__(self, path, reader=None):
        self.path = path
        self.reader = reader  # reads rulings on real issues; None reads none

    short_ref = staticmethod(_short)

    def rulings(self, issue):
        if issue.startswith(FILE_REF) or self.reader is None:
            return NO_RULING
        return self.reader.rulings(issue)

    def post(self, title, body):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                f.write("title: %s\nlabel: %s\n\n%s" % (title, LABEL, body))
        except OSError as err:
            raise TrackerError("could not write %s: %s" % (self.path, err))
        return FILE_REF + self.path
