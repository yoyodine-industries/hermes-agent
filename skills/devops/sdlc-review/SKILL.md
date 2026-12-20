---
name: sdlc-review
description: Independently verify a yaanban review handoff and record one verdict.
version: 1.2.0
author: Jakub Wolniewicz (@frizikk) + Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [review, quality, verification, yaanban, sdlc]
    category: devops
---

# SDLC Review Skill

Independently verify work handed to the review lane, then approve, request changes, or escalate. This skill reviews the deliverable and its evidence; it does not take over the implementer's work.

## When to Use

Use this skill when all of the following are true:

- you were routed a card sitting in the `review` state of the yaanban board of record;
- an implementer submitted a review handoff (state `review`, with its verification receipts);
- the work needs an independent verdict before it can be accepted.

Do not use it for a separate downstream review card. A downstream card is ordinary implementation work with a review-oriented specification and completes through its own lifecycle.

## Prerequisites

- Access to the yaanban board of record through its tools only: `yaanban_read`, `yaanban_task`, `yaanban_pass`, `yaanban_project`, `yaanban_workstream`.
- Workspace access through `read_file`, `search_files`, and `terminal` when the deliverable is code.
- The task's original specification, acceptance criteria, handoff summary, and prior review history are read from the task row itself.

Never open the board's database file by hand, never shell a legacy board CLI, and treat any result quoted from a private store as unverified.

## How to Run

Start with `yaanban_read(what="task", id="<task-id>")` before inspecting files or choosing a verdict. Use `yaanban_read(what="tree", root_id="<task-id>")` to see parents and children.

1. Read the task specification, acceptance text, state, and the latest handoff evidence.
2. Inspect the actual deliverable and run relevant verification.
3. Choose exactly one verdict: approve, request changes, or escalate.
4. Record concrete evidence on the card with the matching `yaanban_task` verb.

## Quick Reference

| Verdict | When | Final action |
|---|---|---|
| Approve | Acceptance criteria and verification pass | `yaanban_task(verb="register_review", id="<id>", evidence={...})`; then `yaanban_task(verb="accept", id="<id>")` when you are the acceptor |
| Request changes | Correctable implementation defects remain | `yaanban_task(verb="note", id="<id>", note="...")`, then `yaanban_task(verb="return", id="<id>", reason="...")` |
| Escalate | A human decision or external prerequisite is required | `yaanban_task(verb="block", id="<id>", reason="<named decision or prerequisite>")` |

Acceptance is legal only out of `review`, and only when the verification triple is coherent at ONE
revision: PR merged at it, tests green at it, and every inherited requirement passed at it. If you
are not the acceptor, record the review evidence (`register_review`) and leave the row in `review`
for the seat that holds acceptance authority; a verdict is not an authorization.

A `return` sends the task back to its implementer (`review` -> `in_flight`). Its review history stays
on the card as notes and review rows, so the next review round can read what was asked.

## Review Lenses

Vary how you look at the work on each round instead of repeating the same inspection. Decorrelated lenses catch different defect classes: a cold read of the artifact surfaces design and correctness problems that the implementer's narrative would have framed away, execution surfaces claims that do not reproduce, and a strict contract audit surfaces quiet scope drift. Repeating the round-1 lens on round 3 mostly re-finds what round 1 already found.

Determine the current round from the card's own history: count the prior change-request rounds (`return` transitions and review rows requesting changes) the card carries. The current review round is that count plus one. Round 1 therefore shows zero change-request rounds; round 2 shows one; and so on.

| Round | Lens | How to apply it |
|---|---|---|
| 1 | Artifact | Read the diff or deliverable cold, before the implementer's summary. Form an independent judgment, then compare it against the handoff narrative and investigate every mismatch. |
| 2 | Execution | Check out the work and actually run it via `terminal`: build, test, and exercise the reported behavior yourself. Verify each handoff claim empirically instead of re-reading the artifact. |
| 3+ | Contract | Re-read the ORIGINAL task body and acceptance criteria, then audit the deliverable strictly against them. Also verify that every item from every prior change-request round actually landed. |

The baseline duties in the Procedure section still apply on every round; the lens sets which inspection you lead with and weight most heavily.

### Lens variation for ad-hoc review fan-outs

The same principle applies outside the review lane. When spawning multiple parallel reviewers via `delegate_task`, give each reviewer a different lens — one diff-only brief, one full-context brief, one checkout-and-run brief — rather than identical briefs. Identical briefs produce correlated verdicts and duplicate findings; varied briefs cover more defect classes for the same review spend.

## Procedure

### 1. Orient from the durable task record

Call `yaanban_read(what="task", id="<task-id>")` and identify:

- the original task body and acceptance criteria;
- the latest implementation summary and structured evidence;
- changed files, commit identifiers, and test evidence;
- notes and decisions from earlier rounds;
- findings from prior review rounds.

Treat the handoff as a claim to verify, not as proof that the work is correct. An evidence field is a
self-report until you reproduce it: check the PR state and revision at the forge, and run the tests
yourself.

### 2. Compare requested behavior with delivered behavior

Map every acceptance criterion to concrete implementation or output evidence. Note omissions, changed semantics, and unrelated scope before deciding whether to run deeper checks.

For code work:

1. Use `read_file` and `search_files` to inspect the changed paths and their callers.
2. Use `terminal` to inspect the diff and run the project's existing focused tests, lint, type checks, or build commands.
3. Exercise the reported failure path and at least one ordinary control path when practical.
4. Check error handling, edge cases, concurrency boundaries, data preservation, security boundaries, and cross-platform behavior relevant to the change.
5. Confirm that tests assert behavior rather than merely snapshotting source text or constants.

For non-code work:

1. Inspect the complete deliverable rather than only its summary.
2. Check correctness, completeness, formatting, and provenance.
3. Validate referenced URLs or external facts with the appropriate tools when they affect the verdict.

### 3. Choose one verdict

#### Approve

Approve only when the acceptance criteria are satisfied and the evidence is sufficient. Record the review with its checks:

```text
yaanban_task(
    verb="register_review",
    id="<task-id>",
    evidence={"review_outcome": "approved", "reviewer_checks": [...]},
    note="Reviewed and approved. <what was verified>",
)
```

When you hold acceptance authority for the card, accept it:

```text
yaanban_task(verb="accept", id="<task-id>", acceptor="<your seat>")
```

Include the exact checks that passed and any bounded caveat that does not block acceptance.

#### Request changes

Use this for specific, correctable defects. First record actionable findings as a note:

```text
yaanban_task(
    verb="note",
    id="<task-id>",
    note="Changes requested:\n1. <file or artifact + defect>\n2. <required correction>",
)
```

Then return the same task to its implementer:

```text
yaanban_task(
    verb="return",
    id="<task-id>",
    reason="<concise summary of the required corrections>",
)
```

State where the defect is, how it reproduces, why it violates the task, and what minimum outcome would resolve it.

#### Escalate

Use escalation only when the reviewer and implementer cannot resolve the problem without a human decision or external prerequisite:

```text
yaanban_task(
    verb="block",
    id="<task-id>",
    reason="escalation: <decision or prerequisite required> — owner: <seat or operator>",
)
```

Explain the blocked decision and the smallest information needed to continue. When the decision needs
the operator's authority, raise it through the escalation flow, not a free-text note.

### 4. Preserve role separation

Do not edit the implementation while acting as reviewer. Request changes and let the implementer produce the next candidate; then independently verify that candidate in the next review run. Never accept your own work.

## Pitfalls

- **Rubber-stamping:** A passing handoff summary is not independent evidence.
- **Reviewer implementation:** Editing the deliverable hides ownership and weakens the re-review boundary.
- **Vague findings:** “Needs work” does not give the implementer a reproducible correction target.
- **Style-only blocking:** Do not request changes for preference-level nits when behavior and repository standards are satisfied.
- **Skipping prior rounds:** Re-review must confirm both the requested corrections and preservation of previously passing behavior.
- **Using a block for ordinary rework:** Correctable defects belong in `return`; reserve `block` for genuine external blockers or human decisions.
- **Completing without evidence:** Every approval summary must name the checks or artifacts actually inspected.

## Verification

Before submitting the verdict, confirm:

- [ ] The task row was read for the current state and its review history.
- [ ] Every acceptance criterion was mapped to evidence.
- [ ] The actual deliverable was inspected.
- [ ] Relevant focused checks were run or an explicit reason was recorded when execution was impossible.
- [ ] Prior requested changes were re-tested on re-review.
- [ ] Unrelated regressions and scope changes were considered.
- [ ] The verdict uses exactly one terminal action.
- [ ] The summary contains concrete, non-secret evidence.
- [ ] No implementation files were edited by the reviewer.
