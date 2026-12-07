---
id: 0048
title: Continue the recovery pass from its own offset
status: proposed
date: 2026-12-07
supersedes: null
superseded-by: null
---

## Context

`collect_file` projects only the records appended since its last call
(ADR-0011, with the bound of ADR-0029). The Claude Code reader also takes a
second pass over the file for the values that upstream drops (ADR-0007). That
pass read the whole committed prefix again on each call. ADR-0011 accepted
this cost. It also said what to do if the pass came near the latency budget on
real sessions: make recovery stateful.

A process that calls `collect_file` again and again now measures that cost.
On a 61.5 MB transcript with 1,000 other transcripts under the root, a warm
call took 309 to 379 ms. The recovery pass was 263 to 332 ms of it. The cost
grows with the file, so each call of a long session is slower than the last.

## Decision

The recovery pass is a fold, `_Recovery`, and the incremental projection keeps
one with a byte offset of its own. Each call folds only the committed records
after that offset, and returns a shallow copy of the fold's containers. The
fold starts again from byte zero when the projection does. A fold is kept only
after a read of it completes. When a read of the fold fails, the call reports
the cold read `_recorded`, and the next call starts a new fold. The cold read
uses the same fold, so the two paths cannot drift apart. The detail is in
`docs/specs/session-collection.md`, "Collection".

## Alternatives considered

- **Keep the whole-file read.** Rejected: its cost is proportional to the file
  on every call, about 270 ms for 61.5 MB.
- **Keep the transcript until the file stamp changes.** Rejected: a growing
  transcript changes before each call that matters, so the read always misses.
- **Fold the appended records into a new transcript and merge it with the
  old one.** Rejected: the fold carries state across records. Examples are the
  permission mode in effect, the occurrence count of each uuid, and the tool
  that a later result belongs to. A merge needs a rule for each field and can
  drift from the cold read. A continued fold has one set of rules.
- **Return the fold's own containers.** Rejected: the next call changes them,
  so a transcript that a caller got from an earlier call could change. The copy
  is shallow, because no value changes after the fold stores it. It took less
  than 1 ms on the 61.5 MB transcript.
- **Count the fold's heap toward the 64 MiB budget.** Rejected: Python has no
  cheap measure of the heap that a container holds. The fold grows with the
  source bytes, and the budget already counts those.

## Consequences

- A warm call on the same 61.5 MB transcript takes 38 to 47 ms. A cold read is
  not changed: 235 to 250 ms before and after.
- A cached file holds its fold. The fold used 40 MB for 61.5 MB of source, and
  the projection used 3 MB. Before this change, the reader kept the last file's
  whole transcript between calls, so one active file uses about the same
  memory. With many cached files, the source budget limits the folds to about
  0.65 bytes for each budgeted byte.
- A file that is written again in place, with the same inode and no decrease
  in size, is not detected. This was already true of the projection
  (ADR-0011). The fold now keeps the old values together with the projection.

## When to revisit

- If upstream gets a parse that can continue and that carries the values this
  pass recovers, remove the fold.
- If consumers keep many large transcripts active and the fold's memory
  matters, give the fold a budget of its own.
