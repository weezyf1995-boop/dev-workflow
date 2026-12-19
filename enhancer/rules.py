"""The rules a Lesson may already be covered by, read from this repository.

load(repo) -> Rules: the workflow file's text and size in bytes, the size
budget, the skills (name -> the text of its SKILL.md) and the names of the
checks. The Judge's match operation reads the first three; the Pass holds
each Proposal to the size budget.

The size budget is one number of bytes in BUDGET_FILE. checks/27-size-budget.sh
fails when the workflow file is larger. Only the user raises the number.
Raises OSError or ValueError when a part cannot be read.
"""
import os
from collections import namedtuple

WORKFLOW_FILE = os.path.join("workflow", "dev-workflow.md")
BUDGET_FILE = os.path.join("workflow", "size-budget")

Rules = namedtuple("Rules", "workflow size budget skills checks")


def read_budget(path):
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    if not text.isdigit():
        raise ValueError("the size budget is not a number of bytes")
    return int(text)


def load(repo):
    path = os.path.join(repo, WORKFLOW_FILE)
    with open(path, "rb") as f:
        raw = f.read()
    skills = {}
    folder = os.path.join(repo, "skills")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        skill = os.path.join(folder, name, "SKILL.md")
        if os.path.isfile(skill):
            with open(skill, encoding="utf-8") as f:
                skills[name] = f.read()
    checks = sorted(os.listdir(os.path.join(repo, "checks")))
    return Rules(raw.decode("utf-8"), len(raw), read_budget(os.path.join(repo, BUDGET_FILE)),
                 skills, checks)
