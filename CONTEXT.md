# Dev workflow

The coding workflow and the `changeable-software` doctrine it runs on: which skill fires when, how tickets are built and landed, and how the rules are enforced.

## Language

### Enforcement

**Declaration**:
A rule that exists only as prose an agent is asked to follow.
_Avoid_: Policy, guideline

**Tripwire**:
A local check that stops an honest mistake at the moment of action but can be bypassed.
_Avoid_: Guard, gate, sandbox

**Suite tripwire**:
The tripwire that runs a repository's own checks, named in `.claude/checks.json`, at three moments: after an edit, when a builder subagent stops, and when the session stops after a landing.
_Avoid_: Test hook, suite gate, CI

**Block cap**:
The number of times a tripwire blocks the same stop before it lets the stop through with a message naming the failure.
_Avoid_: Retry limit, loop guard

**Mechanism**:
A check that fails the suite or the server whoever acts and on whichever machine.
_Avoid_: Gate, guard, enforcement hook

**Frozen core**:
A component whose failure is unacceptable and whose change is rare, where correctness outranks changeability.
_Avoid_: Critical path, protected file

### Routing evals

**Floor**:
Per routing eval case, the worst pass count across three full runs, held in `evals/results/baseline.txt`.
_Avoid_: Threshold, pass mark, target

**Regression**:
A red case (no run passes), or a case two or more runs below its floor.
_Avoid_: Failure, flake, drop

### Main flow

**Show-me**:
The compact artefact (a screen, a state or schema diagram, or a contract table) built from a published spec for the user to approve before tickets are cut, and the step that produces it.
_Avoid_: Gate, mockup, visual check, design review

### Enhancer

**Enhancer**:
The system that reads past sessions for agent mistakes and proposes changes to the workflow, its skills and its checks.
_Avoid_: Optimiser, self-improver, upgrader

**Pass**:
One run of the Enhancer over the sessions since the last run.
_Avoid_: Cycle, sweep, upgrade

**Candidate**:
A possible agent mistake the filter kept from a session: a hook block, a permission denial, or the user correcting an agent.
_Avoid_: Event, hit, finding

**Lesson**:
A Candidate judged to be a real agent mistake that appears in two or more sessions, or once where it cost the user a ruling, a revert or an escaped bug.
_Avoid_: Mistake, insight, learning

**Harness fault**:
A fault in the tooling around the agent, such as a hook timing out or a wrong classifier denial. It is reported to the user and never becomes a Lesson.
_Avoid_: Infra error, tool bug

**Proposal**:
The change a Lesson asks for, with its evidence and the proof it must pass, waiting on the user's approval.
_Avoid_: Suggestion, fix, patch

**Scoreboard**:
Three numbers per week: corrections and blocks per session, failed fix rounds per landed ticket, and tokens per landed ticket.
_Avoid_: Metrics, dashboard, stats

**Slip**:
A Scoreboard number that got worse from one week to the next.
_Avoid_: Regression, drop

**Rung**:
One of the four places a Lesson's fix can live, highest first: a check or lint rule, an eval case or test, a changeable-software invariant, a note.
_Avoid_: Level, tier, layer

**Debt**:
A Lesson for which no proof of a fix can be written, listed for the user and never turned into a Proposal.
_Avoid_: Backlog, unproven lesson

**Judge**:
The Enhancer's one model-calling part: it rules on each Candidate, finds any existing rule that covers a Lesson, and drafts the Proposal.
_Avoid_: Classifier, grader, reviewer

**Bar**:
A minimum score the Judge must reach on the labelled set before a Pass is trusted. There are two: how many of its "real" verdicts are right, and how many known mistakes it finds.
_Avoid_: Floor (a routing-eval term), threshold

**Session source**:
A supplier of sessions to a Pass in one normalised shape, one per place sessions are kept.
_Avoid_: Reader, loader, feed

**Tracker**:
Where a Pass posts its issue and reads the user's rulings back.
_Avoid_: Publisher, GitHub client

**Commit history**:
The Enhancer's view of ticket commits and their fixed lines across the repositories the workflow builds in.
_Avoid_: Git log, repo reader

**Lesson ledger**:
The private record of every real mistake the Enhancer has seen, with its session counts and status. It holds no transcript text.
_Avoid_: Database, lesson list, history

**Evidence**:
The private excerpts and Judge outputs behind a Pass, kept on the VPS for 90 days and never posted.
_Avoid_: Logs, samples, data
