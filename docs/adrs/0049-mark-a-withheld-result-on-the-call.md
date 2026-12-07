---
id: 0049
title: Mark a withheld result on the call
status: proposed
date: 2026-12-07
supersedes: null
superseded-by: null
---

## Context

ADR-0001 and ADR-0002 withhold a call's result when the Claude Code reader
cannot place it as that call's own: a reused provider call id, or calls of one
shape that hold one identical result. The call reports `pending` with no
result. A call whose result has not come back yet reports the same thing.

A consumer cannot tell the two apart. The causes are gone with the result, so
the consumer cannot check them again. ADR-0002 names the ordinary case: the
same file read twice with no change. A process that waits a short time for an
earlier call's result, before it judges the next call, waits the full time
after every withheld call. A consumer that reads a pending call followed by
later responses as withheld guesses, and an interrupted call looks the same.

## Decision

`ToolCall` gets `result_withheld: bool = False`. The Claude Code reader sets it
on exactly the calls that ADR-0001 and ADR-0002 withhold. Nothing else about the
call changes: the result stays None, and the status stays `pending` unless the
MCP connection log placed the outcome. The other readers leave it False,
because none of them withholds a result as `pending`. The detail is in
`docs/specs/session-collection.md`, "The session model".

## Alternatives considered

- **A seventh status, `withheld`.** Rejected: the status says what happened to
  the call, and the marker says what this package can attribute. The two are
  independent. The MCP connection log can place `ok` on a call whose result is
  withheld. A new status also changes the vocabulary that each consumer
  matches.
- **Let consumers infer it from later responses.** Rejected: an interrupted
  call and a call that the session went past look the same. The two causes
  are not visible to a consumer once the result is gone.
- **Carry the result and mark it as unsure.** Rejected by ADR-0002: absence is
  better than a result attached to the wrong call.
- **Say which cause withheld the result.** Rejected for now: a consumer acts
  the same way on both causes, and a cause is easy to add later as a new field.

## Consequences

- The field is new and has a default, so no consumer breaks. The JSON document
  of `render` does not carry it, as it does not carry the denial kind.
- A consumer can stop waiting on a withheld result. More records do not place
  one: the count of a reused id only grows, and upstream changes only a pending
  call's result, never a result it has already placed (ADR-0002).
- A consumer can show a withheld result as withheld, not as empty output.

## When to revisit

- If upstream carries the provider call id through projection, the structural
  withholding of ADR-0002 can end, and fewer calls carry the marker.
- If a reader other than Claude Code starts to withhold results, it sets the
  marker too.
