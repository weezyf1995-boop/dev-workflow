"""Trackers: where a Pass posts its issue.

One operation in this ticket: post(title, body) -> a reference to the issue.
A failed post raises TrackerError, which fails the Pass. Reading rulings back
comes in a later ticket.

GitHubTracker opens an issue with the needs-triage label through the gh CLI.
FileTracker is the dry run: it writes the issue to a file and posts nothing.
"""
import os
import subprocess

LABEL = "needs-triage"


class TrackerError(Exception):
    pass


class GitHubTracker:
    def __init__(self, repo=None):
        self.repo = repo  # owner/name; None means the repository gh finds from the cwd

    def post(self, title, body):
        cmd = ["gh", "issue", "create", "--title", title, "--body-file", "-", "--label", LABEL]
        if self.repo:
            cmd += ["--repo", self.repo]
        try:
            out = subprocess.run(cmd, input=body, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as err:
            raise TrackerError("gh issue create failed: %s" % err)
        if out.returncode != 0:
            raise TrackerError("gh issue create exit %s" % out.returncode)
        lines = out.stdout.strip().splitlines()
        return lines[-1] if lines else ""


class FileTracker:
    def __init__(self, path):
        self.path = path

    def post(self, title, body):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                f.write("title: %s\nlabel: %s\n\n%s" % (title, LABEL, body))
        except OSError as err:
            raise TrackerError("could not write %s: %s" % (self.path, err))
        return "file:" + self.path
