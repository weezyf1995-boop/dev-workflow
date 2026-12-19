# Enhancer model: lifecycle, stored data and contracts

This file shows the shape of spec #48, so its owner can approve it before tickets are cut.

## 1. Lesson lifecycle

A Candidate that the Judge calls a real agent mistake enters the Lesson ledger as seen. A Candidate judged a Harness fault or not a mistake never enters it. Each move below happens inside a Pass.

```mermaid
stateDiagram-v2
    state "did not hold" as DidNotHold

    [*] --> Candidate
    Candidate --> [*] : judged Harness fault or not a mistake
    Candidate --> Seen : judged real mistake
    Seen --> Open : second distinct session or costly occurrence
    Open --> Proposed : cross-repo Lesson and draft finds a proof
    Open --> Debt : no proof can be written or no removal named
    Proposed --> Approved : a ticket naming its id exists
    Proposed --> Rejected : Pass issue closed with no ticket naming it
    Approved --> Landed : a commit naming its id is on main
    Landed --> Held : four completed Passes without two new sessions
    Landed --> DidNotHold : two or more sessions began after the landing commit
    Held --> DidNotHold : two new sessions later
    DidNotHold --> Proposed : new Proposal on a higher Rung
    DidNotHold --> Debt : no proof can be written or no removal named
    DidNotHold --> DidNotHold : fix was already a check or lint rule so no higher Rung
    Debt --> Open : user reopens
```

- A project-specific Lesson stays open and never gets a Proposal.
- A Proposal that has no ticket stays proposed while its Pass issue is open.
- Rejected is final: the Lesson is never proposed again.
- Debt returns to open only when the user reopens it.

## 2. Stored data

```mermaid
erDiagram
    EVIDENCE {
        string candidate_excerpt
        string judge_output
        string cloud_turns
        datetime written_at
    }
    LESSON_LEDGER {
        string id PK
        string signature
        string description
        string scope
        bool costly
        string passes_seen
        string covering_rule
        string pass_issue
        string ticket
        string fix_rung
        string fix_commit
        string status
    }
    PASS_RECORD {
        string id PK
        datetime run_at
        string coverage_counts
        string cloud_sessions_read
    }
    SCOREBOARD_HISTORY {
        date week_start PK
        int real_candidates
        int sessions_read
        int tickets_landed
        int fix_rounds
        int ticket_tokens
        bool estimated
    }
    LABELLED_SET {
        string candidate
        string human_label
        string full_session
        string marked_mistake
    }
    LABEL_RESULT {
        string model
        string effort
        float real_precision
        float mistakes_found
    }
    REPOSITORY_LIST {
        string repository
    }
    SIZE_BUDGET {
        int bytes
    }
    PASS_RECORD }o--o{ LESSON_LEDGER : appears_in
    LABELLED_SET ||--o| LABEL_RESULT : measured_into
```

| Store | Where it lives | How long it is kept |
|---|---|---|
| Evidence | Private, on the VPS outside the repository | Deleted by the Pass after 90 days |
| Lesson ledger | Private, on the VPS | Kept, not deleted |
| Pass record | Private, on the VPS | Kept, not deleted |
| Scoreboard history | Private, on the VPS | Kept, not deleted |
| Labelled set | Private, on the VPS | Kept until relabelled |
| Label result (the result file) | Private, on the VPS | Kept until relabelled |
| Repository list | Private, on the VPS outside this repository | Kept until the user edits it |
| Size budget | In the repository, in one file | Kept; only the user raises it |

The Pass issue lives in the Tracker, so it is not drawn as a store here.

## 3. Contracts

The four collaborators a Pass is handed. A Pass takes its clock and the private stores as well, but those are not collaborators.

| Collaborator | Operation | Input | Output | Errors | Real adapter or adapters |
|---|---|---|---|---|---|
| Session source | Yield sessions | The time of the last Pass (the cloud adapter ignores it) | Sessions as ordered turns: speaker, text, tool calls, tool results with error flag, permission denials, hook blocks, start time, session reference | A session that cannot be read is skipped and counted | VPS adapter reading local transcript files; cloud adapter reading fetched turns in Evidence |
| Judge | Judge | A Candidate with its context, plus the signatures and descriptions in the Lesson ledger | Verdict, description, signature, scope, whether costly | A failed call counts the Candidate as not judged | The real Judge, on the Helper subagent model and effort |
| Judge | Match | A Lesson, the text of the workflow file, the skills and the list of checks | The existing rule that covers it, or none | A failed call fails the Pass | The real Judge |
| Judge | Draft | A Lesson, any covering rule, the Rung of any earlier fix | A Proposal (Rung, change, proof, removal if it adds to the workflow file), or no proof can be written | A failed call fails the Pass | The real Judge |
| Judge | Count rounds | The message of a ticket commit | The number of review rounds that sent work back to the builder | A failed call fails the Pass | The real Judge |
| Tracker | Post | The Pass issue text, published with the needs-triage label | A reference to the issue | A failed post fails the Pass | An issue tracker adapter, GitHub issues |
| Tracker | Report ruling | The reference of an earlier Pass issue | Whether it is closed, and which Lesson ids have a ticket | A failed read fails the Pass | The same issue tracker adapter |
| Commit history | Fixed-line commits | A time | The commits on each main branch since then that carry the fixed lines | An unreadable repository fails the Pass | Adapter over the local repositories on the private list |
| Commit history | All messages | A period | The messages of all commits on each main branch in that period (backfill only) | An unreadable repository fails the Pass | Adapter over the local repositories on the private list |
