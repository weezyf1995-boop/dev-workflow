"""The privacy check: a deterministic check on everything a Pass is about to post.

refusals(text, excerpts, folder_names) returns the reasons the text may not be
posted; an empty list means it may. It refuses text holding:
  - eight or more consecutive words that appear in any transcript excerpt;
  - the name of any project folder among the sessions read;
  - a path under a home directory: ~/, $HOME/, /home/<name>, /var/home/<name>,
    /Users/<name>, C:\\Users\\<name>, /root, or the runner's own home;
  - anything shaped like a key or token.
Reasons name the rule broken, never the matching text, so a refusal printed to
a terminal leaks nothing either.
"""
import os
import re

RUN = 8  # consecutive words shared with an excerpt that refuse a text
WORD = re.compile(r"[\w'-]+")
# A path under any home directory, not only the runner's own. A home is not
# matched inside a longer path or word, but is after a URL scheme (file://):
# BEFORE and AFTER are the boundary rule, shared with the runner's own home below.
BEFORE = r"(?:(?<![\w/.~-])|(?<=://))"
AFTER = r"(?![\w-]|\.\w)"
HOME_PATH = re.compile(
    BEFORE + r"(~/|\$HOME/|\$\{HOME\}/|%USERPROFILE%|/home/[^/\s]+|/var/home/[^/\s]+"
    r"|/Users/[^/\s]+|[A-Za-z]:\\[Uu]sers\\[^\\\s]+|/root" + AFTER + ")")
KEY = re.compile(
    r"\b(sk-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}|xox[abpr]-[\w-]{10,}"
    r"|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]*|AIza[\w-]{30,})")
# A long run of key alphabet holding both letters and digits.
LONG_TOKEN = re.compile(r"[A-Za-z0-9_+/=-]{32,}")


def words(text):
    return [w.lower() for w in WORD.findall(text)]


def shared_run(text, excerpts):
    runs = set()
    for excerpt in excerpts:
        ws = words(excerpt)
        runs.update(tuple(ws[i:i + RUN]) for i in range(len(ws) - RUN + 1))
    ws = words(text)
    return any(tuple(ws[i:i + RUN]) in runs for i in range(len(ws) - RUN + 1))


def project_folder(path, home):
    """The project folder a working folder belongs to: a worktree's parent
    checkout, else the folder itself. The home directory and the file system
    root are not project folders."""
    path = os.path.normpath(path)
    marker = os.sep + os.path.join(".claude", "worktrees") + os.sep
    if marker in path + os.sep:
        path = path[:(path + os.sep).index(marker)]
    if path in (os.sep, os.path.normpath(home)) or not os.path.basename(path):
        return None
    return os.path.basename(path)


def folder_names(folders, home=None):
    home = home or os.path.expanduser("~")
    return sorted({n for n in (project_folder(f, home) for f in folders) if n})


def refusals(text, excerpts, names, home=None):
    home = home or os.path.expanduser("~")
    reasons = []
    if shared_run(text, excerpts):
        reasons.append("it holds %d or more consecutive words from a transcript excerpt" % RUN)
    lowered = text.lower()
    if any(re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(n.lower()), lowered) for n in names):
        reasons.append("it names a project folder from the sessions read")
    own_home = home not in ("", os.sep) and re.search(BEFORE + re.escape(home) + AFTER, text)
    if HOME_PATH.search(text) or own_home:
        reasons.append("it holds a path under a home directory")
    if KEY.search(text) or any(re.search(r"[A-Za-z]", t) and re.search(r"\d", t)
                               for t in LONG_TOKEN.findall(text)):
        reasons.append("it holds a string shaped like a key or token")
    return reasons
