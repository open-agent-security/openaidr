"""Claude Code sessions, parsed by `adr-sensor` and normalised here.

The division of labour is the point. `adr-sensor` owns the format: it knows how
Claude Code's JSONL is shaped and how to turn one file into an event. OpenAIDR
owns everything the shared event schema cannot express — which files exist, which
session each one belongs to, what a tool name means, and what an outcome was.

**Discovery is ours because identity is ours.** Upstream's whole-tree parse walks
`**/*.jsonl` and keys each session on the `sessionId` field, but every record in
a subagent transcript carries the *parent's* `sessionId`, and the event schema has
no field for the file it came from. Parsed that way, a parent and its subagents
collapse into one identity. Calling upstream per file keeps the path — the only
thing that distinguishes them — in our hands (ADR-0001).

**Three reads, one rule (ADR-0007).** One `collect()` pass holds three reads of
the same growing state, taken at three instants: the MCP connection log at the
top of `collect()`, upstream's `parse_jsonl_file` per file, and this reader's own
`_recorded` recovery pass over the raw JSONL — oldest to newest, in that order.
They can legitimately disagree, because the files are append-only and a session
may still be being written. Every place two of them describe the same call
resolves it the same way: **identity first**, so a read that cannot be shown to
be about *this* call contributes nothing however fresh it is; then **freshness**,
so among the reads that can identify it, the newest wins per fact. `pending`
means no read saw a result — not merely that the oldest one did not — and a
`pending` call carries neither a result nor a duration.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import stat
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adr_sensor.parsers.claude_parser import ClaudeParser
from adr_sensor.schemas.agent_event_schema import AgentEvent, ChatMessage, ToolUsage

from openaidr.kinds import map_source
from openaidr.model import (
    Compaction,
    ContextItem,
    ContextPart,
    MCPConnection,
    MCPLogState,
    ModelResponse,
    ProviderRefusal,
    Session,
    Status,
    TokenUsage,
    ToolCall,
    Turn,
    span_id,
)
from openaidr.readers._walk import CachedWalk
from openaidr.readers.base import ReaderFailure, Window
from openaidr.readers.claude_code_mcp import (
    MCPCallOutcome,
    MCPLogIndex,
    _IncrementalMCPLogReader,
    read_mcp_logs,
)
from openaidr.toolclass import canonical_arguments, tool_class
from openaidr.toolnames import listed_tool_name, split_tool_name

#: Where Claude Code keeps session transcripts, one directory per project root.
DEFAULT_ROOT = Path.home() / ".claude" / "projects"

#: The on-disk name this kind gives itself, as `adr-sensor` reports it.
SOURCE = "claude"

#: Bound retained projections by both file count and bytes read from their
#: sources. Source bytes are a cheap size proxy, not a Python heap limit. An
#: evicted file is read from byte zero when requested again.
#:
#: A long Claude Code session's transcript passes 10 MB, so at 16 MB two of
#: them read in turn evicted each other and each read rebuilt one from byte
#: zero. 64 MB holds several; on a real machine peak memory did not measurably
#: change.
_MAX_INCREMENTAL_FILES = 128
_MAX_INCREMENTAL_BYTES = 64 * 1024 * 1024

#: A subagent's transcript lives under this directory beside its parent's file.
_SUBAGENT_DIR = "subagents"


def _subagents_directory(path: Path, root: Path) -> Path | None:
    """The `subagents` directory `path` sits under, at any depth below `root`.

    A plain subagent is `<sid>/subagents/agent-<id>.jsonl`. A workflow writes
    its agents deeper, at `<sid>/subagents/workflows/<run>/agent-<id>.jsonl`,
    and their records carry the parent's session id the same way. Testing only
    the file's own directory read those as main sessions under the parent's
    identity (token-usage spec, "Sub-agents and workflow agents").

    Only directories below `root` are searched, so a root that itself sits
    under a directory of that name does not make every transcript a subagent.
    `relative_to` is a purely lexical check, so both are resolved first:
    unresolved, an embedded `..` can make `path` lexically start with `root`
    while actually sitting elsewhere, and a `root` spelled differently from
    `path` (relative vs. absolute, a different symlink alias) can lexically
    fail to match a `path` that really is under it. A path that is not under
    `root` once resolved has no "below `root`" to search, so it is never
    treated as a subagent rather than guessed from its unrelated ancestry.

    `_discover_transcripts` calls this while filtering every `*.jsonl` path
    it walks, before the per-file `stat()` below gets a chance to isolate a
    broken one, so a resolution failure here must not raise: a symlink loop
    makes `resolve()` raise `RuntimeError` even without `strict=True`, and
    one such file anywhere under `root` would otherwise abort discovery for
    every session. Leaving the path unresolved for the bound below, as a
    main-session file, lets `stat()` catch and isolate it by its own name.
    """
    try:
        path, root = path.resolve(), root.resolve()
    except (RuntimeError, OSError):
        return None
    try:
        depth = len(path.relative_to(root).parts) - 1
    except ValueError:
        return None
    return next(
        (parent for parent in list(path.parents)[:depth] if parent.name == _SUBAGENT_DIR),
        None,
    )


def _is_subagent(path: Path, root: Path) -> bool:
    return _subagents_directory(path, root) is not None


def _is_transcript(path: Path, root: Path) -> bool:
    """A transcript is a `.jsonl` file; under `subagents/`, only `agent-<id>.jsonl` is.

    `_discover_transcripts` already filters to `*.jsonl` before calling this,
    but `collect_file` takes any path a watcher hands it (ADR-0023), so the
    suffix check has to live here too rather than being assumed.

    A workflow run also keeps a `journal.jsonl` there, which records the run,
    not a conversation.
    """
    if path.suffix != ".jsonl":
        return False
    return not _is_subagent(path, root) or path.name.startswith("agent-")


#: What `toolDenialKind` says, mapped onto this package's vocabulary.
#:
#: All three are refusals, so all three are `rejected`. They are kept apart in
#: `ToolCall.denial_kind` because *who* refused is a different fact from *that*
#: something was refused: a person declining and an automated classifier blocking
#: are not the same event to anything reasoning downstream.
_DENIAL_KINDS = {
    "user-rejected": "a person declined the call",
    "automode-blocked": "an automated classifier blocked the call",
    "permission-rule": "a configured permission rule blocked the call",
}


class _Parser(ClaudeParser):
    """Upstream's parser, which also reads a prompt written as a list of blocks.

    Upstream keeps a `user` record's text only when its content is a string,
    which is how Claude Code writes a prompt typed in its terminal. A prompt
    sent through its SDK, as the Claude desktop app sends one, is written as
    a list of `text` blocks, and upstream projects it to no turn at all.

    Both reads of a transcript extract each record here: upstream's own
    `parse_jsonl_file`, and `_ProjectedSession.apply`. `_projects_to_message`
    reads the same `_prompt_text`, so both counts of occurrence agree.
    """

    def _extract_message_data(self, obj: dict[str, Any]) -> dict[str, Any] | None:
        extracted = super()._extract_message_data(obj)
        if extracted and extracted["type"] == "user" and not extracted.get("tool_results"):
            extracted["content"] = _prompt_text(obj["message"].get("content", ""))
        return extracted


@dataclass
class _ProjectedSession:
    """The dependency projection retained across appends for one raw session."""

    session_id: str
    project_path: str | None
    timestamp: datetime | None = None
    model: str | None = None
    messages: list[ChatMessage] = field(default_factory=list)
    pending_by_id: dict[str, tuple[str, str, str | None, str]] = field(default_factory=dict)
    pending_groups: dict[tuple[str, str, str | None, str], list[tuple[ChatMessage, deque[int]]]] = (
        field(default_factory=dict)
    )

    def apply(self, parser: ClaudeParser, record: dict[str, object]) -> None:
        timestamp = _timestamp(record.get("timestamp"))
        if timestamp is not None and (self.timestamp is None or timestamp < self.timestamp):
            self.timestamp = timestamp

        message = record.get("message")
        if record.get("type") == "assistant" and isinstance(message, dict):
            model = message.get("model")
            if isinstance(model, str):
                self.model = model

        extracted = parser._extract_message_data(record)  # type: ignore[attr-defined]
        if not extracted:
            return
        message_type = extracted["type"]
        sequence_id = extracted.get("uuid")
        if not isinstance(sequence_id, str):
            sequence_id = f"msg_{len(self.messages)}"

        if message_type == "user":
            results = extracted.get("tool_results", [])
            if results:
                for result in results:
                    call_id = result.get("tool_use_id")
                    body = result.get("result")
                    if not isinstance(call_id, str):
                        continue
                    key = self.pending_by_id.get(call_id)
                    if key is None:
                        continue
                    groups = self.pending_groups.get(key, [])
                    for projected, indexes in groups:
                        if not indexes:
                            continue
                        index = indexes.popleft()
                        old = projected.tools[index]
                        updated = ToolUsage(
                            tool_name=old.tool_name,
                            tool_type=old.tool_type,
                            server_name=old.server_name,
                            arguments=old.arguments,
                            result=body,
                            status="success" if body else "unknown",
                            error=old.error,
                        )
                        tools = list(projected.tools)
                        tools[index] = updated
                        object.__setattr__(projected, "tools", tools)
                    remaining = [(message, indexes) for message, indexes in groups if indexes]
                    if remaining:
                        self.pending_groups[key] = remaining
                    else:
                        self.pending_groups.pop(key, None)
                return
            content = extracted.get("content", "")
            if isinstance(content, str) and content:
                self.messages.append(
                    ChatMessage(role="user", content=content, tools=[], sequence_id=sequence_id)
                )
            return

        if message_type != "assistant":
            return
        content = extracted.get("content", "")
        text = content if isinstance(content, str) else ""
        tools: list[ToolUsage] = []
        tool_ids: list[str | None] = []
        for raw_tool in extracted.get("tools", []):
            if not isinstance(raw_tool, dict):
                continue
            name = raw_tool.get("name", "unknown")
            arguments = raw_tool.get("input", {})
            tool = ToolUsage(
                tool_name=name if isinstance(name, str) else "unknown",
                tool_type="tool_use",
                arguments=arguments if isinstance(arguments, dict) else {},
                result=None,
            )
            tools.append(tool)
            raw_id = raw_tool.get("id")
            tool_ids.append(raw_id if isinstance(raw_id, str) else None)
        if not text and not tools:
            return
        projected = ChatMessage(
            role="assistant",
            content=text or "[Assistant used tools]",
            tools=tools,
            sequence_id=sequence_id,
        )
        self.messages.append(projected)
        indexes_by_key: dict[tuple[str, str, str | None, str], deque[int]] = {}
        for index, (tool, call_id) in enumerate(zip(tools, tool_ids, strict=True)):
            if call_id is None:
                continue
            key = (tool.tool_name, tool.tool_type, tool.server_name, _freeze(tool.arguments))
            self.pending_by_id[call_id] = key
            indexes_by_key.setdefault(key, deque()).append(index)
        for key, indexes in indexes_by_key.items():
            self.pending_groups.setdefault(key, []).append((projected, indexes))

    def event(self, path: Path) -> AgentEvent:
        return AgentEvent(
            timestamp=self.timestamp or datetime.now(UTC),
            source=SOURCE,
            session_id=f"{SOURCE}_{self.session_id}",
            project_path=self.project_path,
            model=self.model,
            raw_log_path=str(path),
            chat_history=list(self.messages),
        )


class _IncrementalProjection:
    """Project complete appended JSONL records and retain the dependency state."""

    def __init__(self, parser: ClaudeParser) -> None:
        self._parser = parser
        self._identity: tuple[int, int] | None = None
        self._offset = 0
        self._partial = b""
        self._sessions: dict[str, _ProjectedSession] = {}
        self._recovery: _Recovery | None = None
        self._recovered = 0

    @property
    def committed_offset(self) -> int:
        return self._offset - len(self._partial)

    def recorded(self, path: Path) -> tuple[_Transcript, str | None]:
        """The recovery pass over the committed records, continued from where the
        last call stopped. It starts again from byte zero when the projection
        does."""
        limit = self.committed_offset
        # A fold that stopped inside a read cannot go on, whatever stopped it,
        # so it is kept again only once a read completes.
        recovery, offset, self._recovery = self._recovery, self._recovered, None
        if recovery is None:
            recovery, offset = _Recovery(), 0
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                recovery.read(handle, limit)
                offset = handle.tell()
        except (OSError, UnicodeDecodeError):
            # The cold read reports what this call gets.
            return _recorded(path, limit=limit)
        self._recovery, self._recovered = recovery, offset
        return recovery.transcript(), None

    def read(self, path: Path) -> tuple[list[AgentEvent], str | None]:
        try:
            metadata = path.stat()
            identity = (metadata.st_dev, metadata.st_ino)
            if self._identity != identity or metadata.st_size < self._offset:
                self._reset(identity)
            with path.open("rb") as handle:
                handle.seek(self._offset)
                appended = handle.read()
                next_offset = handle.tell()
        except OSError as error:
            return [], f"{path}: {error}"

        combined = self._partial + appended
        boundary = combined.rfind(b"\n")
        if boundary < 0:
            self._partial = combined
            self._offset = next_offset
            return self._events(path), None
        complete = combined[: boundary + 1]
        partial = combined[boundary + 1 :]
        try:
            text = complete.decode("utf-8")
        except UnicodeDecodeError as error:
            self._reset(identity)
            return [], f"{path}: {error}"

        records: list[dict[str, object]] = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
        try:
            for record in records:
                self._apply(record)
        except Exception as error:  # noqa: BLE001 - one file must not fail its kind
            self._reset(identity)
            return [], f"{path}: {error}"
        self._partial = partial
        self._offset = next_offset
        return self._events(path), None

    def _apply(self, record: dict[str, object]) -> None:
        raw_id = record.get("sessionId")
        if not isinstance(raw_id, str) or not raw_id:
            return
        projected = self._sessions.get(raw_id)
        if projected is None:
            cwd = record.get("cwd")
            projected = _ProjectedSession(
                session_id=raw_id,
                project_path=cwd if isinstance(cwd, str) else None,
            )
            self._sessions[raw_id] = projected
        projected.apply(self._parser, record)

    def _events(self, path: Path) -> list[AgentEvent]:
        events = [session.event(path) for session in self._sessions.values()]
        return [event for event in events if event.has_meaningful_content()]

    def _reset(self, identity: tuple[int, int]) -> None:
        self._identity = identity
        self._offset = 0
        self._partial = b""
        self._sessions = {}
        self._recovery = None
        self._recovered = 0


class ClaudeCodeReader:
    """Reads Claude Code sessions, one file at a time, through `adr-sensor`."""

    agent_kind = "claude-code"

    def __init__(self, root: Path | None = None, mcp_logs: MCPLogIndex | None = None) -> None:
        self._root = root if root is not None else DEFAULT_ROOT
        self._parser = _Parser()
        #: transcript path -> everything that file records and upstream drops.
        #: One read per file per `collect()` pass, however many sessions or
        #: fields ask for it; `collect()` clears this before each pass so a
        #: reader kept alive across calls never serves a stale read of a file
        #: that has since grown.
        self._transcripts: dict[Path, _Transcript] = {}
        #: Recovery reads that failed on this pass, reported once each. Scoped
        #: to the pass for the same reason `_transcripts` is: a file that could
        #: not be read now may read cleanly on the next pass, and a failure
        #: kept from an earlier one would be reported forever.
        self._transcript_failures: list[ReaderFailure] = []
        #: Read once per `collect()` pass rather than per session: the logs are
        #: filed under a mangled project directory, not under a session, so
        #: finding one session's would mean walking the same tree every time.
        #: An injected index is authoritative for this reader's whole lifetime
        #: (what makes a test independent of a real cache); the default is
        #: instead reloaded on every pass, since the log is append-only the
        #: same way a transcript is, and a reader kept alive across repeated
        #: `collect()` calls must see a connection or outcome the log gained
        #: since the last pass rather than the first pass's snapshot forever.
        self._injected_mcp_logs = mcp_logs
        self._mcp_logs: MCPLogIndex | None = mcp_logs
        self._incremental: OrderedDict[Path, _IncrementalProjection] = OrderedDict()
        self._incremental_mcp_logs = _IncrementalMCPLogReader()
        #: Directory listings kept across `collect_file` calls (`_walk.py`).
        self._walk = CachedWalk()

    def collect(self, window: Window) -> tuple[list[Session], list[ReaderFailure]]:
        try:
            root_is_dir = stat.S_ISDIR(self._root.stat().st_mode)
        except FileNotFoundError:
            # `stat()` follows symlinks, so this also fires for a dangling
            # symlink at `self._root` -- indistinguishable from true absence
            # unless `lstat()` is asked whether anything is there at all.
            try:
                self._root.lstat()
            except FileNotFoundError:
                # No configured or default root is the ordinary state for a
                # machine that has never run Claude Code -- not a failure.
                return [], []
            except OSError as error:
                return [], [
                    ReaderFailure(agent_kind=self.agent_kind, message=f"{self._root}: {error}")
                ]
            # `lstat()` succeeded where `stat()` did not: a symlink exists at
            # `self._root` but its target does not -- a broken
            # `OPENAIDR_CLAUDE_ROOT` or a stray dangling link at the default
            # path, not the ordinary absence the inner `FileNotFoundError`
            # above handles.
            return [], [
                ReaderFailure(agent_kind=self.agent_kind, message=f"{self._root}: broken symlink")
            ]
        except OSError as error:
            # The root exists but could not be statted -- a permission or
            # transient filesystem failure, unlike the ordinary absence
            # above. `Path.is_dir()` cannot be used to tell them apart: before
            # Python 3.14 it propagates some `OSError`s and swallows others,
            # and from 3.14 it swallows every `OSError` and reports `False`,
            # indistinguishable from a root that was never configured.
            return [], [ReaderFailure(agent_kind=self.agent_kind, message=f"{self._root}: {error}")]
        if not root_is_dir:
            # The root exists but is not a directory -- a misconfigured
            # `OPENAIDR_CLAUDE_ROOT` or a stray file at the default path, not
            # the ordinary absence the `FileNotFoundError` branch above
            # handles. Reporting it as a plain empty collection would make it
            # indistinguishable from "Claude Code has never run here", which
            # is exactly the falsehood-as-absence AGENTS.md's conventions
            # rule out.
            return [], [
                ReaderFailure(agent_kind=self.agent_kind, message=f"{self._root}: not a directory")
            ]
        # Scoped to this pass, not this reader's lifetime: a session file is
        # append-only, so a reader kept alive across repeated `collect()` calls
        # (the steady-state design in docs/specs/session-collection.md) must see
        # a growing file's new records each time, not the recovery data an
        # earlier, shorter read of the same path already cached.
        self._transcripts = {}
        self._transcript_failures = []
        self._mcp_logs = (
            self._injected_mcp_logs if self._injected_mcp_logs is not None else read_mcp_logs()
        )
        mcp_logs = self._mcp_logs
        failures: list[ReaderFailure] = [
            # The log itself could still be read; only these specific files
            # inside it could not, and each is one file, not a failed kind
            # (ADR-0003's argument, one layer down).
            ReaderFailure(agent_kind=self.agent_kind, message=f"{path}: could not be read")
            for path in mcp_logs.unreadable
        ]
        # Parsed before any session is built, not per file: whether this raw
        # session id is safe to look up in the MCP log at all (see
        # `_ambiguous_transcript_ids`) depends on every transcript file that
        # claims it, and that is only knowable once every file in this pass
        # has been read.
        parsed: list[tuple[Path, bool, list[AgentEvent]]] = []
        #: Files that never joined `parsed` but are not out of the claimant set
        #: (ADR-0008): whether an in-window transcript is the sole holder of
        #: its raw session id is a fact about every file on disk, not about
        #: the ones this pass happens to return or was able to read. A file
        #: excluded by the window and one this pass tried and failed to parse
        #: are the same case here -- neither was opened for its session id, so
        #: both are claimants by filename alone, same as an out-of-window file.
        unparsed: list[Path] = []
        jsonl_paths, walk_failures = _discover_transcripts(self._root)
        failures.extend(
            ReaderFailure(agent_kind=self.agent_kind, message=f"{error.filename}: {error}")
            for error in walk_failures
        )
        for path in jsonl_paths:
            try:
                is_dir = stat.S_ISDIR(path.stat().st_mode)
            except FileNotFoundError as error:
                # The file the walk listed a moment ago is gone by the time it
                # is stat'd. There is no file left to claim its raw session
                # id, unlike the merely-inaccessible case below.
                failures.append(
                    ReaderFailure(agent_kind=self.agent_kind, message=f"{path}: {error}")
                )
                continue
            except OSError as error:
                # `Path.is_file()` is not used for this probe: before Python
                # 3.14 it propagates some `OSError`s (e.g. a permission
                # failure) and swallows others, and from 3.14 it swallows
                # every `OSError` and reports `False` -- indistinguishable
                # from an ordinary directory either way. `stat()` always
                # raises, on every supported version, so a real I/O failure
                # is reported the same as any other unreadable file instead
                # of silently vanishing. The file still exists and its name
                # still claims its raw session id, so it must not vanish from
                # the claimant set (ADR-0008) the way a gone file does not.
                failures.append(
                    ReaderFailure(agent_kind=self.agent_kind, message=f"{path}: {error}")
                )
                unparsed.append(path)
                continue
            if is_dir:
                # `_discover_transcripts` sorts a name into `dirnames` rather
                # than here whenever `os.walk` can tell it is a directory, but
                # a name it could not type (a broken symlink, or one that
                # changed between the walk and this stat) falls through to
                # `filenames` regardless. Such a directory is not a transcript
                # under any interpretation, so it must not reach `_parse_file`
                # -- which would fail on it -- and land in `unparsed`, where
                # its name could collide with a real transcript's raw session
                # id it merely contains.
                continue
            try:
                in_window = _within_window(path, window)
            except FileNotFoundError as error:
                # The file listed by the glob a moment ago is gone by the time
                # it is stat'd. One missing transcript is not a failed kind:
                # report it and move on to the rest, the same isolation
                # `_parse_file` already gives a transcript it cannot parse.
                # There is no file left to claim its raw session id, unlike
                # the merely-inaccessible case below.
                failures.append(
                    ReaderFailure(agent_kind=self.agent_kind, message=f"{path}: {error}")
                )
                continue
            except (OSError, OverflowError, ValueError) as error:
                # Inaccessible rather than gone: the file still exists and its
                # name still claims its raw session id, so it must not vanish
                # from the claimant set (ADR-0008) the way an out-of-window or
                # failed-to-parse file does not.
                #
                # The stat is not the only step that can fail here. Turning the
                # `st_mtime` it returned into an instant rejects a NaN or a year
                # past 9999 with `ValueError`, and can overflow on the way, and
                # neither is an `OSError`. Both say the same thing this branch
                # already handles -- the file is there and its position in the
                # window is unknowable -- so they are isolated the same way
                # rather than escaping to fail every session of the kind.
                failures.append(
                    ReaderFailure(agent_kind=self.agent_kind, message=f"{path}: {error}")
                )
                unparsed.append(path)
                continue
            if not in_window:
                unparsed.append(path)
                continue
            events, file_failure = self._parse_file(path)
            if file_failure is not None:
                failures.append(file_failure)
                unparsed.append(path)
                continue
            parsed.append((path, _is_subagent(path, self._root), events))
        ambiguous_ids = _ambiguous_transcript_ids(parsed, unparsed, self._root)
        # A directory the walk could not enter yields no file *names*, and a
        # name is the whole of what `_ambiguous_transcript_ids` falls back to
        # for a file it cannot read (ADR-0008). So an unscanned subtree is not
        # one more unreadable file: it is the claimant set no longer being
        # known to be complete, for every session id at once, since a copied
        # transcript can sit under any project directory (ADR-0009).
        discovery_incomplete = bool(walk_failures)
        sessions = [
            self._session(event, path, is_subagent, ambiguous_ids, discovery_incomplete)
            for path, is_subagent, events in parsed
            for event in events
        ]
        # Extended after the sessions are built, not before: `_read` is what
        # discovers a failed recovery read, and it is only reached from
        # `_session`.
        failures.extend(self._transcript_failures)
        return sessions, failures

    def locations(self) -> tuple[Path, ...]:
        """The projects root: every transcript, a sub-agent's included, is beneath it.

        The MCP connection logs are not: they are read again whenever a
        transcript is, so a change to one alone surfaces on its session's
        next read rather than through the watcher.
        """
        return (self._root,)

    def collect_file(self, path: Path) -> tuple[list[Session], list[ReaderFailure]]:
        """Read one growing transcript, projecting only complete appended records."""
        if not _is_transcript(path, self._root):
            return [], []
        projection = self._incremental.setdefault(path, _IncrementalProjection(self._parser))
        self._incremental.move_to_end(path)
        try:
            events, failure = projection.read(path)
            if failure is not None:
                # The budget below never evicts the path just read. A path
                # that is gone, or that is not a regular file, would stay
                # the newest entry, and its projection would stay while a
                # watcher keeps naming it. Another stat failure is not
                # absence, so the projection stays.
                try:
                    missing = not stat.S_ISREG(path.stat().st_mode)
                except (FileNotFoundError, NotADirectoryError):
                    missing = True
                except OSError:
                    missing = False
                if missing:
                    self._incremental.pop(path, None)
                    # `recorded()` copied the recovery fold onto the reader.
                    # Dropping the projection does not drop that copy.
                    self._transcripts.pop(path, None)
        finally:
            # Include an unfinished trailing record in the budget. Never evict
            # the file just read: it is last after move_to_end above, so an
            # active transcript larger than the budget on its own still stays
            # cached rather than being rebuilt from byte zero on every call.
            retained = sum(item._offset for item in self._incremental.values())
            while len(self._incremental) > 1 and (
                len(self._incremental) > _MAX_INCREMENTAL_FILES or retained > _MAX_INCREMENTAL_BYTES
            ):
                _, evicted = self._incremental.popitem(last=False)
                retained -= evicted._offset
        if failure is not None:
            return [], [ReaderFailure(agent_kind=self.agent_kind, message=failure)]

        self._transcripts = {}
        self._transcript_failures = []
        transcript, transcript_failure = projection.recorded(path)
        self._transcripts[path] = transcript
        if transcript_failure is not None:
            self._transcript_failures.append(
                ReaderFailure(agent_kind=self.agent_kind, message=transcript_failure)
            )
        self._mcp_logs = (
            self._injected_mcp_logs
            if self._injected_mcp_logs is not None
            else self._incremental_mcp_logs.read()
        )
        jsonl_paths, walk_failures = _discover_transcripts(self._root, self._walk.walk)
        failures = [
            # Mirrors `collect()`'s treatment of these paths: the log itself
            # could still be read, only these files inside it could not, and
            # each is one file, not a failed kind (ADR-0003's argument).
            ReaderFailure(agent_kind=self.agent_kind, message=f"{unreadable}: could not be read")
            for unreadable in self._mcp_logs.unreadable
        ]
        failures.extend(
            ReaderFailure(agent_kind=self.agent_kind, message=f"{error.filename}: {error}")
            for error in walk_failures
        )
        # Only this file's sessions are built here, and a session reads the
        # ambiguity set only for its own raw id, so a candidate can matter
        # only if its name claims one of those ids (`_ambiguous_transcript_ids`
        # reads an unparsed file by its stem). Filtering first gives the same
        # answer for every id this file holds without a `samefile` per file.
        own_ids = {_strip_source_prefix(event.session_id) for event in events} or {path.stem}
        unparsed = [
            candidate
            for candidate in jsonl_paths
            if candidate.stem in own_ids and not _same_file(candidate, path)
        ]
        is_subagent = _is_subagent(path, self._root)
        parsed = [(path, is_subagent, events)]
        ambiguous_ids = _ambiguous_transcript_ids(parsed, unparsed, self._root)
        sessions = [
            self._session(event, path, is_subagent, ambiguous_ids, bool(walk_failures))
            for event in events
        ]
        failures.extend(self._transcript_failures)
        return sessions, failures

    def _parse_file(self, path: Path) -> tuple[list[AgentEvent], ReaderFailure | None]:
        """Parse one file upstream; normalising what comes back is the caller's job.

        Upstream narrates its progress on stdout, which would corrupt this
        package's own machine-readable output, so it is captured rather than
        left to print directly — but it is read, not merely discarded: upstream
        prints exactly when it caught a file it could not open or decode and
        returned no data for it, which is otherwise indistinguishable from a
        file with nothing in it.
        """
        sink = io.StringIO()
        try:
            with contextlib.redirect_stdout(sink):
                events = self._parser.parse_jsonl_file(path)
        except Exception as error:  # noqa: BLE001 - one unreadable file is not a failed kind
            return [], ReaderFailure(agent_kind=self.agent_kind, message=f"{path}: {error}")
        captured = sink.getvalue().strip()
        if captured:
            return [], ReaderFailure(agent_kind=self.agent_kind, message=f"{path}: {captured}")
        return events, None

    def _project_root(self, event: AgentEvent, path: Path) -> str | None:
        """Where the session ran, from the best evidence available.

        Three sources, most trustworthy first.

        Upstream fixes `project_path` from whichever record *first* carried the
        session's id and never refills it, so a session whose transcript opens
        with a record that has no `cwd` — a `queue-operation`, typically — loses
        the field permanently even though later records carry it. Measured on one
        machine: 44 of 333 sessions, one of which repeated its `cwd` on 93 later
        records. Upstream sharpens `timestamp` and `model` from later records in
        the same loop, so this reads as an omission rather than a decision; it is
        recorded as an upstream ask in `docs/specs/session-collection.md`.

        Rereading the transcript for it is ours to do and cheap — only sessions
        upstream left empty are reread, and the answer is the transcript's own
        recorded `cwd`, not an inference.

        Only when the file itself says nothing do we fall back to decoding the
        directory Claude Code names after the project root
        (`-Users-me-Projects-thing`). That decoding is ambiguous — a dash
        separates path segments *and* appears inside directory names — so every
        way of regrouping the parts into an existing directory is tried, and a
        path is returned only if exactly one way completes. Two candidate
        splits that both resolve to real, distinct directories are exactly as
        unverifiable as one that resolves to none, so both stay unknown rather
        than the first one tried becoming a confident wrong answer; so does a
        project since renamed or deleted.
        """
        if event.project_path:
            return event.project_path
        recorded = self._recorded_cwd(path, event.session_id)
        if recorded:
            return recorded
        # A subagent transcript lives at least two levels below the project
        # directory (`<project>/<sessionId>/subagents/agent-<id>.jsonl`,
        # ADR-0001), and a workflow agent deeper still. The project directory
        # is the parent of the session id's own directory, however deep the
        # file sits, never the mangled-looking name of a directory in between.
        subagents = _subagents_directory(path, self._root)
        directory = subagents.parent.parent if subagents is not None else path.parent
        return _decode_project_directory(directory.name)

    def _read(self, path: Path) -> _Transcript:
        """What this transcript records, read once per file.

        A read that failed is reported once, on the pass that failed it, rather
        than once per field that asked for it: `self._transcripts` caches the
        (empty) result, so the second caller finds it here and adds nothing.
        """
        cached = self._transcripts.get(path)
        if cached is None:
            cached, failure = _recorded(path)
            self._transcripts[path] = cached
            if failure is not None:
                self._transcript_failures.append(
                    ReaderFailure(agent_kind=self.agent_kind, message=failure)
                )
        return cached

    def _recorded_cwd(self, path: Path, session_id: str) -> str | None:
        """The `cwd` this transcript records for this session, if any.

        Keyed by session id rather than taken from the file as a whole: one file
        can hold more than one session, and lending one session's directory to
        another would be exactly the confident wrong answer this exists to avoid.
        """
        recorded = self._read(path).cwds
        raw = _strip_source_prefix(session_id)
        return recorded.get(raw) or recorded.get(session_id)

    def _session(
        self,
        event: AgentEvent,
        path: Path,
        is_subagent: bool,
        ambiguous_ids: set[str],
        discovery_incomplete: bool,
    ) -> Session:
        raw_id = _strip_source_prefix(event.session_id)
        # A subagent's records carry its parent's session id, so the file's own
        # path is what makes it a distinct session (ADR-0001).
        identity = f"{raw_id}:{path.stem}" if is_subagent else raw_id
        session_id = f"{self.agent_kind}:{identity}"
        transcript = self._read(path)
        if is_subagent:
            # The log is keyed by `raw_id` too, which for a subagent is the
            # *parent's* session id (ADR-0001) -- the same collision the
            # session identity above works around. Looking it up here would
            # hand every subagent the parent's connections and, where
            # per-tool counts happen to agree, the parent's or a sibling
            # subagent's outcomes. Nothing survives the dependency boundary
            # that disambiguates one file's share of that log from
            # another's, so it is withheld rather than attributed on a
            # guess (ADR-0002, ADR-0003's argument).
            enrichment = _MCPEnrichment(state="not_attempted")
        elif raw_id in ambiguous_ids:
            # More than one transcript file claims this raw session id -- the
            # same collision the collector reports one layer up (ADR-0001) --
            # so a cache log found under exactly one project is not evidence
            # of whose transcript it belongs to. `for_session`'s
            # single-match fast path (ADR-0004) trusts that match only because
            # it assumes one session id names one session; once the transcript
            # side breaks that assumption, handing the log to either candidate
            # is the same confident wrong answer a cache-side collision is
            # already withheld for.
            enrichment = _MCPEnrichment(state="session_id_collision")
        elif discovery_incomplete:
            # Reported after the collision above, not before: a collision this
            # pass actually observed is the sharper statement, and it is true
            # of this session id in particular rather than of the pass as a
            # whole. Both withhold the same amount; only one of them explains
            # why accurately (ADR-0009).
            enrichment = _MCPEnrichment(state="transcript_discovery_incomplete")
        else:
            # The cache files a log under a mangled *project* directory, so a
            # session id is only unique within one of them; this is the
            # transcript's own project directory, and the only thing that can
            # break a tie between two of them claiming the same id.
            enrichment = self._mcp_enrichment(raw_id, path.parent.name, event)
        return Session(
            session_id=session_id,
            agent_kind=map_source(event.source),
            source=event.source,
            started_at=transcript.first_record.get(raw_id),
            model=event.model,
            working_directory=self._project_root(event, path),
            machine=event.hostname,
            user=event.username,
            agent_version=transcript.versions.get(raw_id),
            entrypoint=transcript.entrypoints.get(raw_id),
            git_branch=transcript.branches.get(raw_id),
            initial_prompt=transcript.initial_prompts.get(raw_id),
            title=transcript.titles.get(raw_id),
            context_items=_context_items(session_id, transcript.context.get(raw_id, ())),
            compactions=tuple(
                Compaction(
                    trigger=trigger, pre_tokens=pre, dropped_tokens=dropped, occurred_at=occurred_at
                )
                for trigger, pre, dropped, occurred_at in transcript.compactions.get(raw_id, ())
            ),
            provider_refusals=tuple(
                ProviderRefusal(category=category, original_model=original, fallback_model=fallback)
                for category, original, fallback in transcript.refusals.get(raw_id, ())
            ),
            mcp_connections=enrichment.connections,
            mcp_log_state=enrichment.state,
            mcp_overlap_withheld=enrichment.overlap_withheld,
            last_activity_at=transcript.last_record.get(raw_id),
            turns=_turns(
                event.chat_history, session_id, raw_id, is_subagent, transcript, enrichment
            ),
            responses=tuple(
                replace(response, is_sidechain=True) if is_subagent else response
                for response in transcript.responses.get(raw_id, {}).values()
            ),
            generated_title=transcript.generated_titles.get(raw_id),
            compactions_recorded=True,
            subagents_recorded=True,
        )

    def _mcp_enrichment(self, raw_id: str, project: str, event: AgentEvent) -> _MCPEnrichment:
        """What the connection log adds to this session, and whether it may.

        **The guard.** The log carries no span and no call id -- only an ordered
        run of `Tool 'x' completed`/`failed` lines -- so the only way to say
        *which* call an outcome belongs to is position within that tool's
        sequence. That is sound while both sides recorded every call, and
        silently wrong the moment one did not: a single dropped line shifts
        every later outcome onto the wrong call, with nothing to show for it.

        So per-`(server, tool)` counts must agree before any outcome is
        attributed -- the same compound key the join itself uses, since a name
        alone would let two servers' sequences cover for each other. Where
        they do not, the connection-scoped facts are still kept -- transport and
        advertised identity are properties of the connection, unaffected by how
        many calls went over it -- and the per-call half is withheld. A gap that
        says so beats an attribution that cannot be checked.
        """
        index = self._mcp_logs
        if index is None:
            return _MCPEnrichment(state="not_attempted")
        if not index.root_found:
            # `root_unreadable` says whether that is because the root was
            # never configured or because it exists but could not be statted
            # -- the same distinction `ClaudeCodeReader.collect` already
            # draws for the transcript root, one layer down.
            state: MCPLogState = "log_root_unreadable" if index.root_unreadable else "no_log_root"
            return _MCPEnrichment(state=state)
        if index.discovery_incomplete:
            # The mirror of the transcript-side check in `_session`, one
            # directory tree over. `for_session`'s single-match fast path
            # (ADR-0004) reads a session id found under exactly one project as
            # that session's log; that holds only while every project which
            # filed a log under the id was enumerated, and an unscanned cache
            # subtree can hold any project, including one whose mangled name
            # this read never saw. Nothing survives that -- unlike a count
            # mismatch, where the connection half is a property of a connection
            # this session certainly had, here it is the *identity* that is in
            # doubt, so the connections go too (ADR-0009).
            return _MCPEnrichment(state="log_discovery_incomplete")
        logs, ambiguous, resolved_project = index.for_session(raw_id, project)
        if ambiguous:
            # Two projects filed a log under this session id and neither can be
            # shown to be this one's. Not even the connections survive that:
            # unlike a count mismatch, where the connection half is a property
            # of a connection this session certainly had, here it is the
            # *identity* that is in doubt, so every fact in either entry may
            # belong to the other project's session (ADR-0001, ADR-0003).
            return _MCPEnrichment(state="session_id_collision")
        if logs is None:
            # Only a session that actually called an MCP tool is missing
            # anything; the rest simply never opened a connection.
            if not _calls_mcp(event):
                return _MCPEnrichment(state="applied")
            # Ordinarily "no log at all" means the cache was pruned. But when a
            # server this session calls had a log file this read could not open
            # or decode, "no log found" is an artifact of that failure rather
            # than evidence the cache was ever pruned, and reporting it the same
            # way would read as absence when it is really unread data.
            #
            # Matched on the server name alone, not on the scoped pair
            # `incomplete_project_servers` holds. Nothing resolved here, so
            # there is no cache-side project to scope against -- and the
            # transcript's own `project` cannot stand in for one: the two
            # manglings are different functions, and most cache directories
            # measured on one machine have no counterpart under
            # `~/.claude/projects` at all (ADR-0009's table), so comparing the
            # names could only ever fail to match and the guard never fired. The
            # scoped pair is still what a *resolved* log is checked against
            # below, where the cache project is known (ADR-0006).
            calls_incomplete_server = any(
                server in index.incomplete_servers for server, _tool in _mcp_tool_counts(event)
            )
            state: MCPLogState = (
                "log_discovery_incomplete" if calls_incomplete_server else "no_log_for_session"
            )
            return _MCPEnrichment(state=state)
        connections = tuple(
            MCPConnection(
                server=c.server,
                transport=c.transport,
                endpoint=c.endpoint,
                advertised_name=c.advertised_name,
                advertised_version=c.advertised_version,
                connected=c.connected,
                failure_category=c.failure_category,
                failure_detail=c.failure_detail,
                duration_ms=c.duration_ms,
            )
            for c in sorted(logs.connections.values(), key=lambda c: c.server)
        )
        # Compared per `(server, tool)`, and only over the ones the transcript
        # actually calls. Outcomes are queued and popped under that same key, so
        # a tool present only in the log can never shift one that is in both --
        # the client makes MCP calls of its own (`closeAllDiffTabs`,
        # `getDiagnostics` against the IDE server) that are not agent tool calls
        # and never appear in a transcript. Comparing whole count maps would
        # read those as corruption and withhold outcomes over nothing.
        transcript_counts = _mcp_tool_counts(event)
        log_counts = logs.tool_counts()
        # A count agreement is only as trustworthy as the read it was taken
        # from. A server whose log spans more than one file -- one per run --
        # can have some of those files unreadable while others parsed cleanly;
        # `log_counts` then reflects only the readable remainder, and nothing
        # about a count built from a partial read can tell "this really is
        # every call" from "this merely looks complete because the missing
        # file's share went uncounted." Any server this session actually calls
        # that had an unreadable file anywhere in *this session's own project*
        # is therefore treated the same as a count that failed to agree,
        # rather than trusted on a guard run against data known to be
        # incomplete -- scoped to `resolved_project` (not the transcript's own
        # `project`, which can name the same session's log under a different
        # string, ADR-0004) so an unrelated project's same-named server and its
        # unreadable file never withhold outcomes here (ADR-0006).
        touches_incomplete_server = any(
            (resolved_project, server) in index.incomplete_project_servers
            for server, _tool in transcript_counts
        )
        if touches_incomplete_server or any(
            log_counts.get(key, 0) != n for key, n in transcript_counts.items()
        ):
            return _MCPEnrichment(state="count_mismatch", connections=connections)
        transports = {
            server: connection.transport for server, connection in logs.connections.items()
        }
        # A count agreement says the two sides logged the same number of
        # calls; it says nothing about whether the log's completion order
        # matches the transcript's invocation order. Two calls to the same key
        # that overlapped can complete in either order, with nothing in the
        # log to say which is which, so a key `logs` ever saw overlap on is
        # left out of the ordinal join entirely rather than risk swapping two
        # calls' status and duration.
        outcomes = {
            key: deque(queue) for key, queue in logs.outcomes.items() if key not in logs.unordered
        }
        # `applied` alone says nothing about this: the log and the transcript
        # still agree on totals, so the guard above never fires. Counted here
        # so it can be reported rather than read as full coverage.
        overlap_withheld = sum(n for key, n in transcript_counts.items() if key in logs.unordered)
        return _MCPEnrichment(
            state="applied",
            connections=connections,
            outcomes=outcomes,
            transports=transports,
            overlap_withheld=overlap_withheld,
        )


@dataclass
class _MCPEnrichment:
    """What the connection log contributes to one session.

    Stateful by design: `take` pops from a per-`(server, tool)` queue, so
    consecutive calls to the same tool on the same server consume consecutive
    outcomes. That is the ordinal join, and it is only ever reached once
    `_mcp_enrichment`'s guard has established that both sides counted the same
    calls.
    """

    state: MCPLogState
    connections: tuple[MCPConnection, ...] = ()
    outcomes: dict[tuple[str, str], deque[MCPCallOutcome]] = field(default_factory=dict)
    transports: dict[str, str | None] = field(default_factory=dict)
    #: How many of this transcript's calls fall under a `(server, tool)` key
    #: the log saw overlap on, and so have no outcome queued for them at all.
    overlap_withheld: int = 0

    def take(self, server: str, tool: str) -> MCPCallOutcome | None:
        queue = self.outcomes.get((server, tool))
        return queue.popleft() if queue else None

    def transport_for(self, server: str | None) -> str | None:
        return self.transports.get(server) if server else None


def _ambiguous_transcript_ids(
    parsed: list[tuple[Path, bool, list[AgentEvent]]],
    unparsed: list[Path],
    root: Path,
) -> set[str]:
    """Raw session ids more than one transcript file claims.

    A subagent's records carry its *parent's* session id by construction
    (ADR-0001) and never reach `_mcp_enrichment` at all, so counting a
    subagent file here would manufacture a collision out of the one case that
    is not one.

    `for_session`'s single-match fast path (ADR-0004) hands over a cache log
    found under exactly one project on the reasoning that the cache's own
    mangled directory name cannot be compared to the transcript's, so a
    session id found under one project is that session's log whatever either
    is called. That reasoning holds only while exactly one transcript claims
    the id in the first place. A copied or restored transcript is the
    ordinary way two files end up sharing one raw session id -- the same
    collision the collector already reports one layer up -- and it can land
    beside the original under the *same* project directory just as easily as
    under a different one, so this is keyed on the file itself rather than on
    project name: two files agreeing on a project would otherwise collapse
    into one entry and hide the collision. Once it happens, a single
    cache-side match cannot say which of the transcripts it belongs to.
    Handing it to either is the same silent misattribution a cache-side
    collision is already withheld for.

    A file the window excluded, one this pass tried and failed to parse, or one
    upstream accepted but judged to carry no reportable session, is still one
    of those claimants (ADR-0008): none of the three was opened for its raw
    session id -- upstream's own trivial-session judgement (see
    `test_a_session_the_dependency_judges_trivial_is_not_reported`) is silent
    on what that id even was -- so all three are read from their name instead,
    the same way and for the same reason. `--since` defaults to 14d, so the
    ordinary case for the first is that one of two twins was touched recently
    and the other was not; a failed parse or an empty result is rarer but no
    different once it happens -- a corrupted, truncated, or merely trivial
    copy of a session still claims that session's id. Claude Code files a
    transcript as `<session id>.jsonl`, which held for all 437 non-subagent
    transcripts on the corpus this was measured against. That leaves one shape
    uncovered -- a copy *renamed* in place, whose name no longer states its
    contents -- and ADR-0008 records why it is not worth a read of every file
    on disk to close.
    """
    paths_by_id: dict[str, set[Path]] = defaultdict(set)
    for path, is_subagent, events in parsed:
        if is_subagent:
            continue
        if not events:
            # Upstream parsed the file without error but returned nothing
            # reportable for it (e.g. a single message it judges too trivial
            # to carry a session). No event survived to name this file's raw
            # session id, so -- like an out-of-window or failed-parse file --
            # it is read from the filename instead, rather than dropping out
            # of the claimant set as if it had never existed.
            paths_by_id[path.stem].add(path)
            continue
        for event in events:
            paths_by_id[_strip_source_prefix(event.session_id)].add(path)
    for path in unparsed:
        # The same exclusion the parsed side makes, from the only evidence an
        # unparsed file offers: a subagent's records carry its parent's id, so
        # counting one would manufacture a collision with its own parent.
        if _is_subagent(path, root):
            continue
        paths_by_id[path.stem].add(path)
    return {raw_id for raw_id, paths in paths_by_id.items() if len(paths) > 1}


def _calls_mcp(event: AgentEvent) -> bool:
    return any(
        _server_and_tool(tool)[0] is not None
        for message in event.chat_history
        for tool in message.tools
    )


def _mcp_tool_counts(event: AgentEvent) -> Counter[tuple[str, str]]:
    """How many times each MCP tool was called, as the transcript has it.

    Compared against the log's own count to decide whether the ordinal join is
    trustworthy. Counted per `(server, tool)` rather than in total: a total would
    hide one server's log being pruned behind another's being complete, and two
    servers exposing the same tool name would cover for each other on a name
    alone.
    """
    counts: Counter[tuple[str, str]] = Counter()
    for message in event.chat_history:
        for tool in message.tools:
            server, name = _server_and_tool(tool)
            if server is not None:
                # Keyed by the log's spelling of the server, so a plugin server's
                # count agrees with its hyphenated log directory (`_log_server_key`).
                counts[(_log_server_key(server), name)] += 1
    return counts


def _turns(
    messages: list[ChatMessage],
    session_id: str,
    raw_session_id: str,
    is_subagent: bool,
    transcript: _Transcript,
    mcp: _MCPEnrichment,
) -> tuple[Turn, ...]:
    """Build turns, keeping each turn's key unique within its session.

    Upstream's `sequence_id` is the record's own identifier and is *usually*
    unique, but real transcripts repeat it — a resumed session can re-emit a
    record. A repeat is disambiguated by occurrence, and only the later one:
    the first keeps the plain key, so a span already emitted for it never
    changes when a duplicate turns up later in the file (ADR-0001).
    """
    turns: list[Turn] = []
    seen: dict[str, int] = {}
    compromised = _compromised_results(messages)
    reused_call_ids = _reused_call_ids(transcript, raw_session_id)
    for message in messages:
        base = message.sequence_id or f"turn-{len(turns)}"
        occurrence = seen.get(base, 0)
        seen[base] = occurrence + 1
        key = base if occurrence == 0 else f"{base}.{occurrence}"
        turns.append(
            Turn(
                position=len(turns),
                key=key,
                role=message.role,
                text=message.content,
                is_sidechain=is_subagent,
                tool_calls=_tool_calls(
                    message.tools,
                    session_id,
                    key,
                    raw_session_id,
                    base,
                    occurrence,
                    compromised,
                    reused_call_ids,
                    transcript,
                    mcp,
                ),
                permission_mode=transcript.permission_modes.get((raw_session_id, base, occurrence)),
                occurred_at=transcript.record_times.get((raw_session_id, base, occurrence)),
                response_id=transcript.response_ids.get((raw_session_id, base, occurrence)),
            )
        )
    return tuple(turns)


def _reused_call_ids(transcript: _Transcript, session_id: str) -> set[str]:
    """Raw provider call ids this session's own records attach to more than one
    call.

    `_compromised_results` only catches upstream's own structural mismatch --
    two calls that share tool name, type, server and arguments. It says
    nothing about a literal id reused across two calls whose *shape* differs
    (one `Read`, one `Bash`), because those land in different structural
    groups there and neither is flagged. But `call_ids`, `results`, `errored`,
    `denials`, `started` and `ended` are all keyed on the bare id this reader
    recovers directly from the raw record -- shape never enters into it -- so
    a reused id hands every call that carries it whichever call's data this
    pass's single pass over the file wrote there last, regardless of whether
    the calls look alike (ADR-0001, ADR-0002's argument extended to this
    reader's own recovery, not just upstream's).
    """
    counts = Counter(
        call_id
        for (recorded, _uuid, _occurrence, _position), call_id in transcript.call_ids.items()
        if recorded == session_id
    )
    return {call_id for call_id, count in counts.items() if count > 1}


def _compromised_results(messages: list[ChatMessage]) -> set[int]:
    """Find calls whose result cannot be trusted as necessarily their own.

    Upstream resolves a provider result by locating any structurally-identical
    *pending* `ToolUsage` in the whole transcript, not only the one that issued
    the call, and updates every match it finds rather than stopping at the
    first (`ClaudeParser._create_entry_from_extracted_session`). Two calls with
    the same tool name, server and arguments therefore end up sharing one
    result even when they had distinct provider ids and distinct results in
    the file — one copy wins and the other is silently discarded.

    Two or more otherwise-identical calls left holding one byte-identical
    result is what that mismatch looks like from the projected model — but it
    is an ambiguous signal, not a diagnostic one: the same shape is produced
    by two calls that genuinely ran independently and happened to return the
    same thing (rereading an unchanged file, for one). Nothing surviving the
    dependency boundary — no provider id, no result-arrival order — can tell
    those two apart, so both are withheld alike (ADR-0002).
    """
    groups: dict[tuple[str, str, str | None, str], list[ToolUsage]] = {}
    for message in messages:
        for tool in message.tools:
            key = (tool.tool_name, tool.tool_type, tool.server_name, _freeze(tool.arguments))
            groups.setdefault(key, []).append(tool)
    compromised: set[int] = set()
    for group in groups.values():
        if len(group) < 2:
            continue
        by_result: dict[str, list[ToolUsage]] = {}
        for tool in group:
            if tool.result is not None:
                by_result.setdefault(tool.result, []).append(tool)
        for shared in by_result.values():
            if len(shared) >= 2:
                compromised.update(id(tool) for tool in shared)
    return compromised


def _freeze(arguments: dict | None) -> str:
    return json.dumps(arguments or {}, sort_keys=True, default=str)


def _tool_calls(
    tools: list[ToolUsage],
    session_id: str,
    turn_key: str,
    raw_session_id: str,
    record_uuid: str,
    occurrence: int,
    compromised: set[int],
    reused_call_ids: set[str],
    transcript: _Transcript,
    mcp: _MCPEnrichment,
) -> tuple[ToolCall, ...]:
    """Normalise one message's calls, joining each to what the record says about it.

    The join is `(raw session id, record uuid, occurrence, position)` — the
    same `(uuid, position)` pair span identity is already built from, plus the
    occurrence a repeated uuid is disambiguated by, and the raw session id a
    uuid shared across two sessions in one file is disambiguated by
    (ADR-0001), verified against 1,063 real messages where upstream's tool
    order matched the record's in every one. It is what makes latency, a real
    outcome and the provider's own call id reachable at all: the shared event
    schema carries none of them, and without an identifier per call there is
    nothing to attach them to. Occurrence keeps a resumed session's re-emitted
    record from lending its data to the original's already-disambiguated
    turn; the session id keeps a second session in the same file from lending
    its data to a uuid it merely happens to share with the first.
    """
    calls: list[ToolCall] = []
    for index, tool in enumerate(tools):
        server, name = _server_and_tool(tool)
        call_id = transcript.call_ids.get((raw_session_id, record_uuid, occurrence, index))
        withheld = id(tool) in compromised or (call_id is not None and call_id in reused_call_ids)
        if withheld:
            status: Status = "pending"
            result, size, error_text, truncated = None, None, None, False
            denial: str | None = None
        else:
            keyed = (raw_session_id, call_id) if call_id else None
            denial = transcript.denials.get(keyed) if keyed else None
            # The recovery pass is the *newer* read of the same file (ADR-0007):
            # a session still being written can grow between upstream's snapshot
            # and this one, so a call upstream saw unfinished can already have
            # its result here. `keyed` carries the full identity that makes it
            # unique (ADR-0004) and the ambiguous cases left in the branch above,
            # so a body found under it is this call's own.
            recorded = transcript.results.get(keyed) if keyed else None
            # What the *recovery pass* says about whether the call returned, as
            # opposed to what it holds of the body. It files an `ended`
            # timestamp for every result record it reads, whatever that record
            # carried, and `results` deliberately holds no entry for an empty
            # body -- so the body alone would report a return with nothing in it
            # as a call that never came back.
            completed = keyed is not None and keyed in transcript.completed
            returned = keyed is not None and (
                keyed in transcript.ended
                or keyed in transcript.errored
                or completed
                or recorded is not None
            )
            status = _status(
                tool, denial, transcript.errored.get(keyed) if keyed else None, returned, completed
            )
            if recorded is not None:
                # The record's own body, whole. Upstream's copy is a fallback,
                # and it arrives already abridged — so `truncated` is derived
                # from whichever body is actually carried.
                result, truncated, size = recorded, False, len(recorded)
            elif tool.result is not None:
                truncated, size = _truncation(tool.result)
                result = tool.result
            else:
                result, truncated, size = None, False, None
            error_text = tool.error
        # The connection log answers what the transcript cannot for an MCP
        # call: 129 of 130 measured carry `unknown` here despite every one
        # having returned. It only ever *fills a gap* -- a status the transcript
        # actually stated is evidence from the record itself and is never
        # overwritten by a second source.
        #
        # `pending` is a gap too, not a statement, whichever of two reasons
        # produced it: this reader withholding a result it could not place
        # (ADR-0002), or -- the far more common case -- no transcript read
        # having recorded a result for this call yet, because the log is the
        # *oldest* of the three reads (ADR-0007) and can catch a call the
        # transcript has not finished writing. Either way the log can still
        # place it -- by ordinal, already guarded by a per-`(server, tool)`
        # count, an identification method the transcript's own gap or ambiguity
        # never touches -- so letting the outcome through is the same rule as
        # the `unknown` case, not an exception to it.
        #
        # It is also the case that matters most. A retry loop is duplicates by
        # definition, so without this the one shape where the outcome is most
        # informative is the one shape that never receives it: three identical
        # rejected calls reached consumers as three `pending` with the failure
        # stripped off, and the loop read as silence.
        outcome = mcp.take(_log_server_key(server), name) if server is not None else None
        # `ok is None` means the client reported the call still running and
        # nothing ever followed -- from the log's own vantage point, not an
        # outcome to assert. Leaving `status` unchanged in that case is exactly
        # the corollary ADR-0007 states: a call no read has proven finished must
        # not report one that has.
        if outcome is not None and outcome.ok is not None and status in ("unknown", "pending"):
            status = "ok" if outcome.ok else "error"
        # `started`/`ended` are keyed on the bare provider call id, with no
        # occurrence to disambiguate it -- exactly what made `call_id` itself
        # ambiguous for a withheld call. Reading them here would hand a
        # withheld call a duration measured off whichever of the colliding
        # calls wrote to that key last, the same silent misattribution its
        # result was already withheld to avoid.
        #
        # A call whose status is still `pending` gets the same treatment as
        # withheld: `pending` now means *no* read of the file saw a result
        # (ADR-0007), so an `ended` timestamp for it would be a fact none of the
        # reads support, and a `pending` call reporting a duration is the same
        # contradiction as one reporting a result.
        duration = (
            None
            if withheld or status == "pending"
            else _duration(raw_session_id, call_id, transcript)
        )
        # `outcome.duration_ms` can be a `still running` wait rather than a
        # round trip -- `seal()` gives `ok=None` exactly that elapsed, for a
        # call the log never saw finish. That wait is only a lower bound on
        # the eventual duration, not the duration itself, so it is used only
        # when the log itself saw the call resolve (`outcome.ok is not None`);
        # otherwise a `pending` call would report a duration, which is the
        # corollary ADR-0007 forbids: no call may report a fact its own status
        # contradicts.
        if (
            duration is None
            and outcome is not None
            and outcome.ok is not None
            and status != "pending"
        ):
            duration = outcome.duration_ms
        skill, plugin = transcript.attribution.get(
            (raw_session_id, record_uuid, occurrence), (None, None)
        )
        # The record's own input, whole, where the recovery pass reached it.
        # Upstream's copy is a fallback, already abridged, and it keeps the
        # marker upstream left in each value it cut. Not withheld with the
        # result: the join is positional, so no provider id can blur it.
        recorded_input = transcript.inputs.get((raw_session_id, record_uuid, occurrence, index))
        arguments = dict(recorded_input if recorded_input is not None else tool.arguments or {})
        calls.append(
            ToolCall(
                span=span_id(session_id, turn_key, index),
                tool_name=name,
                mcp_server=server,
                status=status,
                arguments=arguments,
                result=result,
                result_size=size,
                error_text=error_text,
                truncated=truncated,
                denial_kind=denial,
                provider_call_id=call_id,
                duration_ms=duration,
                working_directory=transcript.cwd_at.get((raw_session_id, record_uuid, occurrence)),
                attributed_skill=skill,
                attributed_plugin=plugin,
                # Transport is a property of the connection, keyed by the server
                # parsed from the tool name, not by whether an ordinal outcome
                # could be placed for this particular call. A call withheld for
                # overlap still ran over a known connection; only its status
                # and duration are genuinely ambiguous.
                transport=mcp.transport_for(_log_server_key(server) if server else None),
                tool_class=tool_class(ClaudeCodeReader.agent_kind, name, server),
                canonical_arguments=canonical_arguments(
                    ClaudeCodeReader.agent_kind, name, server, arguments
                ),
                result_withheld=withheld,
            )
        )
    return tuple(calls)


def _duration(session_id: str, call_id: str | None, transcript: _Transcript) -> int | None:
    """How long the call took, where both ends of it were recorded.

    Both ends, or nothing: a call whose result never came back has no duration,
    and a start alone would invite a consumer to treat *still running* as *fast*.
    Rounded to whole milliseconds, which is finer than the record's own precision
    warrants but avoids a float in a value consumers will sum.

    **This is wall clock, not tool latency, and for some tools that is the whole
    difference.** `AskUserQuestion` and `ExitPlanMode` block on a person: the
    longest measured on one machine is 24 hours, which is someone going to bed
    mid-session. The median across every call is 67ms. A consumer reading this as
    *how slow the tool is* will be wrong for exactly the tools that wait on a
    human, and it is named here rather than corrected, because the elapsed time
    is a true fact and which tools block on people is the consumer's to know.
    """
    if call_id is None:
        return None
    key = (session_id, call_id)
    began, finished = transcript.started.get(key), transcript.ended.get(key)
    if began is None or finished is None:
        return None
    elapsed = (finished - began).total_seconds() * 1000
    # Records are written in the order events happened; a negative span would
    # mean the file contradicts itself, and inventing a zero would hide that.
    return round(elapsed) if elapsed >= 0 else None


def _server_and_tool(tool: ToolUsage) -> tuple[str | None, str]:
    """Prefer what upstream populated; recover the server from the name otherwise.

    Some parsers set `server_name`; the Claude one does not, leaving the server
    inside the tool name. Recovering it is this package's contract rather than an
    optional enrichment, because it is the key the whole downstream join uses.
    """
    server, name = _tool_names(tool.tool_name)
    if tool.server_name:
        return tool.server_name, name
    return server, name


def _tool_names(raw: str) -> tuple[str | None, str]:
    """`(server, tool)` for a tool the transcript names `raw`: the rule for a
    call, and for a tool a tool listing names."""
    return split_tool_name("claude-code", raw)


def _log_server_key(server: str) -> str:
    """The server name as the MCP connection log's directory spells it.

    Claude Code names a plugin-bundled server `plugin_<plugin>_<server>` inside a
    tool name but `plugin-<plugin>-<server>` in its `mcp-logs-` directory, so the
    transcript-derived server (`_server_and_tool`) and the log-derived server
    (the directory name, `claude_code_mcp.py`) never join for a plugin server
    without reconciling the two. The divergence is only ever the `plugin_`
    prefix's separators: the cache directory replaces every character outside
    `[A-Za-z0-9-]` with `-`, so for a plugin server mapping the transcript form
    forward with `_`->`-` reproduces the directory form exactly, including when
    the plugin or server name carries its own underscores. A non-plugin server's
    name is used verbatim in both places, so it is returned untouched -- its own
    hyphens must not be disturbed. The directory form is lossy (a hyphen may be
    an original hyphen or a mapped separator) and must never be parsed back; this
    maps forward, which is deterministic.
    """
    if not server.startswith("plugin_"):
        return server
    return server.replace("_", "-")


#: The `toolUseResult` field that states a built-in file tool succeeded, by tool
#: (ADR-0026). Claude Code writes `is_error` on these tools' results only when a
#: call failed; on success it leaves it out and records what the call did in
#: `toolUseResult` -- the file written or changed, or the file read. Measured on
#: one machine's whole history, every such object came with a success and every
#: failure carried `is_error: true` and a plain-text `toolUseResult` instead.
#:
#: A table, not "any structured result": WebFetch records one with no `is_error`
#: for a 403 as readily as for a 200, so a tool joins only once its own record
#: has been checked the same way.
_STATED_SUCCESS: dict[str, str] = {"Write": "filePath", "Edit": "filePath", "Read": "file"}


def _status(
    tool: ToolUsage,
    denial: str | None,
    errored: bool | None,
    returned: bool = False,
    completed: bool = False,
) -> Status:
    """Normalise one outcome, asserting only what the surviving evidence supports.

    Every value here is **read**, never inferred. `pending` is structural: no
    result came back — in *either* read of the file. Upstream's `tool.result` and
    `returned` (what this reader's own recovery pass saw) are two reads of a
    growing file taken at different instants, so a result present in only the
    newer one is still a result; requiring both would report a returned call as
    unresolved until the next collection pass (ADR-0007). `rejected` comes from
    the record's `toolDenialKind`.
    `ok` and `error` come from `is_error` on the result block — the agent's own
    statement about whether the call worked. Where it is absent, a built-in file
    tool's `toolUseResult` states the same thing (`completed`, `_STATED_SUCCESS`).

    `unknown` is what remains, and it is not a failure state. It means the call
    ran and returned and the record does not say how it went. Claiming `ok`
    there would assert something unsupported, since a consumer reads `ok` as
    *worked*.

    Upstream's own `status` is deliberately not consulted. It reports `success`
    for a Claude Code call merely because a result exists — it never reads
    `is_error` — so passing it through would launder an absence of evidence into
    a claim of success. Its explicit `error`, and any `tool.error` text, are
    still honoured as a last resort where the record itself says nothing.
    """
    if tool.result is None and not returned:
        return "pending"
    if denial is not None:
        return "rejected"
    if errored is not None:
        return "error" if errored else "ok"
    if completed:
        return "ok"
    if (tool.status or "").lower() == "error" or tool.error:
        return "error"
    return "unknown"


#: Upstream abridges a long result from the *middle*, leaving
#: `... [truncated N chars] ...` between two retained edges. The marker is
#: therefore never near either end, and it carries the count of what was
#: removed — which is what makes the original size recoverable.
_TRUNCATION_MARKER = re.compile(r"\.\.\. \[truncated (\d+) chars\] \.\.\.")


def _truncation(result: str | None) -> tuple[bool, int | None]:
    """Report whether a result was abridged upstream, and how large it really was.

    `result_size` is the size of what the agent actually produced, not the size
    of the abridged copy we hold: reporting the copy would understate every long
    result, and the marker upstream leaves behind makes the true figure exact
    rather than estimated.
    """
    if result is None:
        return False, None
    match = _TRUNCATION_MARKER.search(result)
    if match is None:
        return False, len(result)
    removed = int(match.group(1))
    return True, len(result) - len(match.group(0)) + removed


def _strip_source_prefix(session_id: str) -> str:
    """Upstream namespaces its own ids (`claude_<uuid>`); ours is the agent kind."""
    prefix = f"{SOURCE}_"
    return session_id.removeprefix(prefix)


@dataclass(frozen=True)
class _Transcript:
    """Everything one transcript records that the shared event schema drops.

    **One pass, not one per field.** These accreted as separate recoveries — a
    directory, then a refusal, then a permission mode — each walking the same
    file for its own key. Four reads of a transcript to build one session is a
    shape nobody chose; this is that shape corrected.

    What is recovered here is the transcript's own recorded values, never an
    inference from them. Where a value is absent it stays absent: a field this
    reader cannot establish is reported unknown rather than defaulted, because a
    plausible value is indistinguishable from a real one once it is in the model.
    """

    #: session id -> the working directory it recorded.
    cwds: dict[str, str]
    #: session id -> the agent build that wrote it.
    versions: dict[str, str]
    #: session id -> how the agent was driven (`cli`, `claude-vscode`, `sdk-cli`).
    entrypoints: dict[str, str]
    #: (session id, record uuid, occurrence) -> the permission mode in effect at
    #: that record. Occurrence-keyed for the same reason `call_ids` is: a
    #: resumed session can re-emit a record under the same uuid, and a plain
    #: uuid key would let the later occurrence's value silently answer for the
    #: earlier one. Session-keyed too: one file can hold more than one session
    #: (a resume mints a new session id but keeps writing to the same file),
    #: and a uuid is only guaranteed unique within the session that wrote it --
    #: a bare `(uuid, occurrence)` key lets one session's record silently
    #: answer for another's occurrence of the same uuid.
    permission_modes: dict[tuple[str, str, int], str]
    #: (session id, record uuid, occurrence, position within the message) ->
    #: the provider's call id. This is the association everything per-call
    #: rests on, and the (uuid, position) pair is the same one span identity is
    #: already built from. Verified against 1,063 real messages: upstream's
    #: tool order matches the record's in every one.
    #:
    #: Occurrence-keyed because a resumed session can re-emit a record under
    #: the same uuid (ADR-0001): without it, a single pass over the file would
    #: let the later occurrence's call id overwrite the earlier one's at the
    #: same `(uuid, position)` key, and the disambiguated turn built for the
    #: first occurrence would silently read the second occurrence's call id,
    #: result, duration, denial, working directory and attribution.
    #:
    #: Session-keyed for the same reason `permission_modes` is: occurrence is
    #: counted per uuid across the *whole file*, and a uuid is only promised
    #: unique within the session that wrote it. Without the session id in the
    #: key, a second session in the same file reusing a uuid the first session
    #: already used would read the first session's data at what looks, from
    #: the second session's own count, like occurrence zero.
    call_ids: dict[tuple[str, str, int, int], str]
    #: (session id, provider call id) -> when the call was issued.
    #:
    #: Session-keyed for the same reason `call_ids` is, and it is the same
    #: hazard one identifier along: a provider call id is only promised unique
    #: within the session that issued it, and one file routinely holds more
    #: than one session -- 386 of 594 real transcripts on one machine. A bare
    #: id key lets a second session's record overwrite the first's here, and
    #: `_reused_call_ids` cannot see it, because only one record ever *issues*
    #: the id and nothing about the file looks duplicated. The first call would
    #: then report a stranger's result, a stranger's `is_error` and a duration
    #: measured against a stranger's clock (ADR-0001).
    started: dict[tuple[str, str], datetime]
    #: (session id, provider call id) -> when its result came back.
    ended: dict[tuple[str, str], datetime]
    #: (session id, provider call id) -> whether the result was an error.
    #: Absent where the record carries no `is_error`, which is not the same as
    #: False.
    errored: dict[tuple[str, str], bool]
    #: (session id, provider call id) -> `toolDenialKind`, where the call was
    #: refused.
    denials: dict[tuple[str, str], str]
    #: (session id, provider call id) -> the result body **as the agent
    #: recorded it**.
    #:
    #: Upstream abridges every result to 1,000 characters from the middle, which
    #: on one corpus held 22% of 56.5M characters and cut 38% of results — with
    #: the cap sitting *below* the median result size. The result body is where a
    #: consumer's evidence usually is, and middle-truncation removes exactly the
    #: middle while leaving both ends looking whole.
    #:
    #: Read here unabridged and deliberately unbounded. Measured cost for the
    #: entire corpus: 117MB peak RSS against an 18MB baseline. A cap can be added
    #: when the reported figure says it is needed; one chosen before then would
    #: be the same arbitrary threshold at a different number.
    results: dict[tuple[str, str], str]

    # Added after the fields above, with defaults, so a consumer or a test
    # that builds this record positionally is not broken by the reader
    # learning to recover one more thing.
    #: session id -> the branch checked out where it ran.
    branches: dict[str, str] = field(default_factory=dict)
    #: session id -> the request that started it, recorded apart from the turns
    #: and therefore surviving compaction, which the first user turn does not.
    initial_prompts: dict[str, str] = field(default_factory=dict)
    #: session id -> the client's own name for it, where it recorded one. The
    #: only label chosen to identify a session; see `Session.title`.
    titles: dict[str, str] = field(default_factory=dict)
    #: (session id, record uuid, occurrence) -> the directory *that record* ran
    #: in. Distinct from `cwds`, which is the session's first: a session can
    #: `cd`, and a relative path in a tool argument means nothing without the
    #: directory it was relative to. Session- and occurrence-keyed for the same
    #: reason `call_ids` is.
    cwd_at: dict[tuple[str, str, int], str] = field(default_factory=dict)
    #: (session id, record uuid, occurrence) -> (skill, plugin) the agent
    #: attributed the record to. Its own attribution, not an inference from
    #: names. Session- and occurrence-keyed for the same reason `call_ids` is.
    attribution: dict[tuple[str, str, int], tuple[str | None, str | None]] = field(
        default_factory=dict
    )
    #: session id -> material that reached the model outside the turn structure.
    context: dict[
        str, list[tuple[str, str | None, str, tuple[ContextPart, ...], datetime | None]]
    ] = field(default_factory=dict)
    #: session id -> compaction boundaries, as (trigger, pre, dropped, time).
    compactions: dict[str, list[tuple[str, int | None, int | None, datetime | None]]] = field(
        default_factory=dict
    )
    #: session id -> provider refusals, as (category, original, fallback).
    refusals: dict[str, list[tuple[str | None, str | None, str | None]]] = field(
        default_factory=dict
    )
    #: (session id, record uuid, occurrence) -> when that record was written.
    #:
    #: Keyed exactly as `permission_modes` and `cwd_at` are, and for the same
    #: reasons -- which is the point: this is the *unambiguous* key, counted
    #: only over the records upstream projects into a turn, so a turn reads its
    #: own record's time and never a colliding call id's. Nothing here touches
    #: `started`/`ended`, whose bare-call-id key is what forces those to be
    #: withheld for a duplicate or reused call.
    record_times: dict[tuple[str, str, int], datetime] = field(default_factory=dict)
    #: session id -> the oldest record observed for it, folded over the same
    #: population as `last_record`.
    #:
    #: The session's start is recovered here rather than taken from the
    #: dependency's event, which substitutes `datetime.now()` for a session
    #: whose records state no time it can read -- a value that is neither in the
    #: file nor distinguishable from one that is, and that dates a months-old
    #: transcript to whenever it happened to be read. Recovered on this side, a
    #: start is a record's or it is absent, which is the rule the rest of the
    #: model's times already follow (ADR-0010).
    first_record: dict[str, datetime] = field(default_factory=dict)
    #: session id -> the newest record observed for it, over *every* record
    #: rather than only the projected ones. A `system` boundary or a tool
    #: result is still activity in that session even though no turn is built
    #: for it, so a max over turns alone would understate how recently the
    #: session did anything.
    last_record: dict[str, datetime] = field(default_factory=dict)
    #: session id -> response id -> the response, as its latest record states
    #: it (ADR-0014). Insertion order is each response's first record, which is
    #: the order `Session.responses` reports; a later record replaces the value
    #: without moving it. Built as a main session's response: `_session` marks
    #: a subagent's sidechain, on the same rule as its turns.
    responses: dict[str, dict[str, ModelResponse]] = field(default_factory=dict)
    #: (session id, record uuid, occurrence) -> the response that record belongs
    #: to. Keyed as `record_times` is, which is the key a turn reads.
    response_ids: dict[tuple[str, str, int], str] = field(default_factory=dict)
    #: session id -> the name the client generated, from its latest `ai-title`.
    generated_titles: dict[str, str] = field(default_factory=dict)
    #: (session id, provider call id) for a built-in file tool whose result
    #: carries no `is_error` but whose `toolUseResult` states what it did
    #: (`_STATED_SUCCESS`). Keyed as `errored` is, for the same reasons.
    completed: set[tuple[str, str]] = field(default_factory=set)
    #: (session id, record uuid, occurrence, position within the message) ->
    #: the call's input **as the agent recorded it**.
    #:
    #: Upstream abridges every string argument over 1,000 characters to its
    #: first and last 400, the cut it makes to results. A file tool's content
    #: is an argument, and what the call wrote sits in exactly the middle that
    #: cut removes. Keyed as `call_ids` is, and for the same reasons: it is the
    #: join span identity is built from, so no provider id is involved.
    inputs: dict[tuple[str, str, int, int], dict[str, object]] = field(default_factory=dict)


class _Recovery:
    """The fold `_recorded` takes over a transcript's records, kept so that an
    incremental read can go on from where it stopped (ADR-0048).

    Every value here is a function of the records before it in file order.
    Folding a file in two reads therefore gives what one read of it gives.
    """

    def __init__(self) -> None:
        self.cwds: dict[str, str] = {}
        self.versions: dict[str, str] = {}
        self.entrypoints: dict[str, str] = {}
        self.branches: dict[str, str] = {}
        self.initial_prompts: dict[str, str] = {}
        self.titles: dict[str, str] = {}
        self.cwd_at: dict[tuple[str, str, int], str] = {}
        self.attribution: dict[tuple[str, str, int], tuple[str | None, str | None]] = {}
        self.context: dict[
            str, list[tuple[str, str | None, str, tuple[ContextPart, ...], datetime | None]]
        ] = {}
        self.compactions: dict[str, list[tuple[str, int | None, int | None, datetime | None]]] = {}
        self.refusals: dict[str, list[tuple[str | None, str | None, str | None]]] = {}
        self.generated_titles: dict[str, str] = {}
        self.responses: dict[str, dict[str, ModelResponse]] = {}
        self.response_ids: dict[tuple[str, str, int], str] = {}
        self.permission_modes: dict[tuple[str, str, int], str] = {}
        self.call_ids: dict[tuple[str, str, int, int], str] = {}
        self.inputs: dict[tuple[str, str, int, int], dict[str, object]] = {}
        self.started: dict[tuple[str, str], datetime] = {}
        self.ended: dict[tuple[str, str], datetime] = {}
        self.errored: dict[tuple[str, str], bool] = {}
        #: (session id, provider call id) -> the tool the call named, so a result
        #: record can be read by its own tool's rules (`_STATED_SUCCESS`).
        self.tool_names: dict[tuple[str, str], str] = {}
        self.completed: set[tuple[str, str]] = set()
        self.denials: dict[tuple[str, str], str] = {}
        self.results: dict[tuple[str, str], str] = {}
        self.record_times: dict[tuple[str, str, int], datetime] = {}
        self.first_record: dict[str, datetime] = {}
        self.last_record: dict[str, datetime] = {}
        self.modes: dict[str, str] = {}
        #: (session id, uuid) -> how many records with that uuid have been seen so
        #: far *in that session*. A resumed session can re-emit a record under the
        #: same uuid, and this is what keeps the re-emitted record's own data from
        #: overwriting the original's at the same key (ADR-0001).
        #:
        #: Session-keyed, not just uuid-keyed: one file can hold more than one
        #: session (a resume mints a new session id but keeps writing to the same
        #: file), and a record's uuid is only promised unique within the session
        #: that wrote it. Counting occurrences per uuid across the whole file would
        #: let a second session's record land at whatever occurrence number the
        #: *file-wide* count of that uuid happened to reach -- not the occurrence
        #: number its own session would compute independently when normalising
        #: that session's turns -- and read a stranger session's call id, result,
        #: permission mode, working directory and attribution instead of its own.
        self.uuid_occurrences: dict[tuple[str, str], int] = {}

    def read(self, handle: io.BufferedIOBase, limit: int | None) -> None:
        """Fold the records from the handle's position up to `limit`. A line
        that will not decode raises `UnicodeDecodeError`, and a failed read
        raises `OSError`."""
        # Local names, not attribute reads: this loop runs once for each
        # record, and a cold read folds every record of the file.
        cwds = self.cwds
        versions = self.versions
        entrypoints = self.entrypoints
        branches = self.branches
        initial_prompts = self.initial_prompts
        titles = self.titles
        cwd_at = self.cwd_at
        attribution = self.attribution
        context = self.context
        compactions = self.compactions
        refusals = self.refusals
        generated_titles = self.generated_titles
        responses = self.responses
        response_ids = self.response_ids
        permission_modes = self.permission_modes
        call_ids = self.call_ids
        inputs = self.inputs
        started = self.started
        ended = self.ended
        errored = self.errored
        tool_names = self.tool_names
        completed = self.completed
        denials = self.denials
        results = self.results
        record_times = self.record_times
        first_record = self.first_record
        last_record = self.last_record
        modes = self.modes
        uuid_occurrences = self.uuid_occurrences
        while True:
            remaining = None if limit is None else limit - handle.tell()
            if remaining is not None and remaining <= 0:
                break
            raw_line = handle.readline() if remaining is None else handle.readline(remaining)
            if not raw_line:
                break
            line = raw_line.decode("utf-8").strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue

            recorded_id = record.get("sessionId")
            session_id = recorded_id if isinstance(recorded_id, str) and recorded_id else None
            if session_id is not None:
                for key, store in (
                    ("cwd", cwds),
                    ("version", versions),
                    ("entrypoint", entrypoints),
                    ("gitBranch", branches),
                ):
                    value = record.get(key)
                    if isinstance(value, str) and value:
                        store.setdefault(session_id, value)
                _recover_session_scoped(
                    record,
                    session_id,
                    initial_prompts,
                    titles,
                    context,
                    compactions,
                    refusals,
                    generated_titles,
                )
                response = _model_response(record)
                if response is not None:
                    # Assigned, not `setdefault`: the latest record states
                    # the response, and replacing a key keeps its place.
                    responses.setdefault(session_id, {})[response.response_id] = response

            declared = record.get("permissionMode")
            if session_id is not None and isinstance(declared, str) and declared:
                modes[session_id] = declared
            mode = modes.get(session_id) if session_id is not None else None
            # Parsed here rather than below the block that follows, because
            # the record's own time is now one of the values keyed on
            # `(session, uuid, occurrence)` inside it.
            timestamp = _timestamp(record.get("timestamp"))
            # Folded over *every* record, not only the ones that project to
            # a turn: a `system` boundary or a tool result is still activity
            # in this session, and the oldest of them is when the session
            # started whether or not a turn was built for it. Guarded on
            # `session_id is not None` rather than the `sid` fallback below
            # -- an empty-string session is not a session, and a fold under
            # it would be a clock for nothing.
            #
            # Both ends are folded per session id, not per file: one file
            # holds every session a resume minted, and a file-wide fold
            # would hand the oldest session's start and the newest one's
            # activity to all of them alike.
            if session_id is not None and timestamp is not None:
                opened_at = first_record.get(session_id)
                if opened_at is None or timestamp < opened_at:
                    first_record[session_id] = timestamp
                seen_at = last_record.get(session_id)
                if seen_at is None or timestamp > seen_at:
                    last_record[session_id] = timestamp
            # A uuid is only promised unique within the session that wrote
            # it, and one file can hold more than one session -- so the
            # session id joins the uuid in every key below, not just in
            # `uuid_occurrences` itself.
            sid = session_id or ""
            uuid = record.get("uuid")
            # Counted over exactly the records upstream turns into a
            # `ChatMessage`, because that is the population `_turns` counts
            # *its* occurrence over -- it walks `event.chat_history`, which
            # upstream builds from a strict subset of the file. Counting
            # every record here instead would let a record upstream drops
            # (a `system` boundary, an `attachment`, a `user` record
            # carrying a tool result) take an occurrence number no turn
            # will ever ask for, and shift every later record with the same
            # uuid one place past the key its own turn looks under
            # (ADR-0001).
            key_uuid = (
                uuid if isinstance(uuid, str) and uuid and _projects_to_message(record) else None
            )
            occurrence = 0
            if key_uuid is not None:
                occurrence = uuid_occurrences.get((sid, key_uuid), 0)
                uuid_occurrences[(sid, key_uuid)] = occurrence + 1
                if mode is not None:
                    permission_modes[(sid, key_uuid, occurrence)] = mode
                if timestamp is not None:
                    record_times[(sid, key_uuid, occurrence)] = timestamp
                response_id = _response_id(record)
                if response_id is not None:
                    response_ids[(sid, key_uuid, occurrence)] = response_id
                where = record.get("cwd")
                if isinstance(where, str) and where:
                    cwd_at[(sid, key_uuid, occurrence)] = where
                skill, plugin = (
                    record.get("attributionSkill"),
                    record.get("attributionPlugin"),
                )
                if isinstance(skill, str) or isinstance(plugin, str):
                    attribution[(sid, key_uuid, occurrence)] = (
                        skill if isinstance(skill, str) else None,
                        plugin if isinstance(plugin, str) else None,
                    )

            denial = record.get("toolDenialKind")
            message = record.get("message")
            blocks = message.get("content") if isinstance(message, dict) else None
            # `toolUseResult` sits on the record, not the block, so it is
            # read only where the record holds a single result for it to
            # describe; with two, which one it describes is not recorded.
            stated = record.get("toolUseResult")
            single = (
                isinstance(blocks, list)
                and sum(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks) == 1
            )
            position = 0
            for block in blocks if isinstance(blocks, list) else []:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                identifier = block.get("id") if kind == "tool_use" else block.get("tool_use_id")
                if not isinstance(identifier, str) or not identifier:
                    continue
                if kind == "tool_use":
                    if key_uuid is not None:
                        call_ids[(sid, key_uuid, occurrence, position)] = identifier
                        given = block.get("input")
                        if isinstance(given, dict):
                            inputs[(sid, key_uuid, occurrence, position)] = given
                    position += 1
                    if timestamp is not None:
                        started[(sid, identifier)] = timestamp
                    name = block.get("name")
                    if isinstance(name, str):
                        tool_names[(sid, identifier)] = name
                elif kind == "tool_result":
                    if timestamp is not None:
                        ended[(sid, identifier)] = timestamp
                    if isinstance(block.get("is_error"), bool):
                        errored[(sid, identifier)] = block["is_error"]
                    elif single and isinstance(stated, dict):
                        field_name = _STATED_SUCCESS.get(tool_names.get((sid, identifier), ""))
                        if field_name is not None and field_name in stated:
                            completed.add((sid, identifier))
                    if isinstance(denial, str) and denial in _DENIAL_KINDS:
                        denials[(sid, identifier)] = denial
                    body = block.get("content")
                    text = body if isinstance(body, str) else json.dumps(body, default=str)
                    if text:
                        results[(sid, identifier)] = text

    def transcript(self) -> _Transcript:
        """What the fold holds now, in containers of its own: the fold goes on
        changing its own, and a session built from it must not change after."""
        return _Transcript(
            cwds=dict(self.cwds),
            versions=dict(self.versions),
            entrypoints=dict(self.entrypoints),
            branches=dict(self.branches),
            initial_prompts=dict(self.initial_prompts),
            titles=dict(self.titles),
            cwd_at=dict(self.cwd_at),
            attribution=dict(self.attribution),
            context={sid: list(parts) for sid, parts in self.context.items()},
            compactions={sid: list(parts) for sid, parts in self.compactions.items()},
            refusals={sid: list(parts) for sid, parts in self.refusals.items()},
            permission_modes=dict(self.permission_modes),
            call_ids=dict(self.call_ids),
            started=dict(self.started),
            ended=dict(self.ended),
            errored=dict(self.errored),
            denials=dict(self.denials),
            results=dict(self.results),
            record_times=dict(self.record_times),
            first_record=dict(self.first_record),
            last_record=dict(self.last_record),
            responses={sid: dict(by_id) for sid, by_id in self.responses.items()},
            response_ids=dict(self.response_ids),
            generated_titles=dict(self.generated_titles),
            completed=set(self.completed),
            inputs=dict(self.inputs),
        )


def _recorded(path: Path, *, limit: int | None = None) -> tuple[_Transcript, str | None]:
    """Read one transcript once, for everything upstream drops, and say whether
    the read itself failed.

    A best-effort read of a file upstream has already parsed: a line that will
    not decode is skipped rather than raised on, because the session it belongs
    to has been built successfully and losing it over a recovery pass would turn
    a missing field into a missing session.

    **A failed read is reported, not swallowed.** This is the *second* read of
    the same file (ADR-0007), taken at a later instant than upstream's, so it
    can fail where the first succeeded -- and everything per-call rides on it:
    the provider call id, the result body, both ends of the duration, the
    denial kind, the permission mode. Losing it silently leaves a session shaped
    exactly like one whose calls genuinely never returned, with nothing on the
    run to say a read was lost, which is the substitution of absence for
    falsehood this package refuses everywhere else.

    The permission mode is carried forward across records in file order within
    the session that declared it — it is declared on a turn and holds until the
    next declaration in that same session, and one file can hold more than one —
    while every other value is taken from the record that states it.
    """
    recovery = _Recovery()
    try:
        with path.open("rb") as handle:
            recovery.read(handle, limit)
    except (OSError, UnicodeDecodeError) as error:
        # `UnicodeDecodeError` is a `ValueError`, not an `OSError`, so it
        # escaped this guard entirely and took the whole kind down with it --
        # the one outcome every other read in this module is careful to avoid.
        # It is reachable for the same reason a permission failure is: upstream
        # can decode a file that has since gained a byte that will not.
        failure = f"{path}: {error}"
        # A record folded in before the failing line is genuine, but every
        # *newest*-over-the-whole-file fold -- a session's recency (ADR-0010),
        # and a response, which is likewise read from its last record
        # (ADR-0014) -- withholds exactly the later records that would have
        # raised it, so what survives here is not "the newest seen" but "the
        # newest seen before the read broke": a non-final response here can be
        # one whose real final record was the very thing that failed to
        # decode, indistinguishable from a genuine lower bound. ADR-0010
        # promises a failed second read yields no time, not a truncated one;
        # the same holds for a response, its turn link, and a generated title.
        recovery.record_times.clear()
        recovery.first_record.clear()
        recovery.last_record.clear()
        recovery.responses.clear()
        recovery.response_ids.clear()
        recovery.generated_titles.clear()
    else:
        failure = None
    return recovery.transcript(), failure


def _projects_to_message(record: dict[str, object]) -> bool:
    """Whether upstream would turn this record into a `ChatMessage`.

    A deliberate restatement of `_Parser._extract_message_data` and upstream's
    `_create_entry_from_extracted_session`, and the one place this reader
    depends on upstream's *filtering* rather than on its output. It is needed
    because occurrence is a position within a sequence, and the two sides of
    the join count that position over different files' worth of records unless
    they agree on which records count: `_turns` counts over
    `event.chat_history`, and only these records reach it.

    Four ways a record is dropped before it gets there, all of them ordinary in
    a real transcript: it is not a `user` or `assistant` record at all
    (`system`, `attachment`, `summary`, `queue-operation`, `last-prompt`,
    `custom-title`); it
    carries no `message`; it is a `user` record whose content is a tool result,
    which upstream folds into the call that issued it instead of emitting a
    turn for; or it is left with neither text nor a tool call once projected.
    A `user` record's text is `_prompt_text`, the same function the parser
    reads, so the two cannot disagree on a prompt written as blocks.

    Restating a dependency's internals is a cost, and it is the smaller one:
    the alternative is a silent misjoin that only appears when a uuid repeats,
    which is the failure this whole occurrence scheme exists to prevent. It is
    recorded as an upstream ask in `docs/specs/session-collection.md` -- a
    parser that carried the record's own identity through projection would let
    this go.
    """
    kind = record.get("type")
    if kind not in ("user", "assistant"):
        return False
    message = record.get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content", "")
    if kind == "user":
        return bool(_prompt_text(content))
    if not isinstance(content, list):
        return False
    return any(
        item.get("type") == "tool_use" or (item.get("type") == "text" and item.get("text"))
        for item in content
        if isinstance(item, dict)
    )


#: The client's own reminder envelope. A client that sends a prompt through
#: the SDK, as the Claude desktop app does, writes one as a text block of its
#: own before the person's text.
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def _prompt_text(content: object) -> str:
    """The text of a `user` record's prompt, or "" where it holds none.

    A string is the prompt as written. A list holding a tool result is no
    prompt: upstream folds it into the call that issued it. Any other list is
    its `text` blocks, joined by a newline, less each block that holds only
    reminder envelopes. Such a block is the client's, not the person's, and
    the record itself sets it apart. A block that mixes the two is kept whole.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    texts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_result":
            return ""
        text = block.get("text")
        if (
            block.get("type") == "text"
            and isinstance(text, str)
            and _REMINDER.sub("", text).strip()
        ):
            texts.append(text)
    return "\n".join(texts)


#: Attachment types that carry *material* into the conversation, mapped to the
#: provenance a consumer reasons about, together with the keys that hold their
#: body. Each type stores it differently, which is why this is a table rather
#: than one key name.
#:
#: Deliberately absent: `total_tokens_reminder` (12,522 of 15,653 real
#: attachments, and bookkeeping rather than content), and the mode records
#: `plan_mode` / `command_permissions` / `auto_mode`, which announce a state
#: change and carry no text. A record with nothing in it is not a provenance
#: class; carrying it would put empty rows on the surface a consumer scans.
_CONTEXT_SOURCES: dict[str, tuple[str, tuple[str, ...]]] = {
    "hook_success": ("hook", ("stdout", "content")),
    "hook_additional_context": ("hook", ("additionalContext", "content", "stdout")),
    "skill_listing": ("skill_listing", ("content",)),
    "agent_listing_delta": ("agent_listing", ("addedLines",)),
    # An MCP server's own instructions, reaching the model directly. The
    # highest-value member of this table: a server's instruction block is
    # attacker-controllable in a supply-chain compromise and arrives as neither
    # a user turn nor a tool result.
    "mcp_instructions_delta": ("mcp_instructions", ("addedBlocks",)),
    "edited_text_file": ("file", ("snippet",)),
    "file": ("file", ("content",)),
    "nested_memory": ("memory", ("content",)),
    "compact_file_reference": ("file", ("content", "snippet")),
}

#: What names the item, by type.
_CONTEXT_NAMES = ("hookName", "filename", "path", "displayPath", "name")

#: Attachment types that list the tools the model can call, each tool with its
#: own `name` and `description`, mapped to the key that holds the list:
#: `prompt_snapshot` the tools loaded at the start, `deferred_tools_record` the
#: tools a tool search has just loaded. A tool search's own result is a
#: `tool_reference` that names the tool and holds no description.
_TOOL_LISTINGS = {"prompt_snapshot": "tools", "deferred_tools_record": "entries"}


def _context_items(
    session_id: str,
    recovered: Iterable[tuple[str, str | None, str, tuple[ContextPart, ...], datetime | None]],
) -> tuple[ContextItem, ...]:
    """The session's context items, each addressed the way a call is.

    The same shape a call's span has, so a finding cites one the same way
    rather than a consumer learning a second addressing scheme. `context` is
    the turn-key position. A tool listing counts under its own key,
    `context.tools`, so reading listings moved no other item's span (ADR-0047).
    """
    counts: dict[str, int] = {}
    items: list[ContextItem] = []
    for source, name, text, parts, occurred_at in recovered:
        key = "context.tools" if source == "tool_listing" else "context"
        index = counts.get(key, 0)
        counts[key] = index + 1
        items.append(
            ContextItem(
                span=span_id(session_id, key, index),
                source=source,
                name=name,
                text=text,
                parts=parts,
                occurred_at=occurred_at,
            )
        )
    return tuple(items)


def _tool_parts(tools: object, listed: set[tuple[str, str]]) -> tuple[ContextPart, ...]:
    """One part for each tool a listing names with a description, in the
    record's order, that the session has not listed with that description.
    A part is named by `_tool_names`, the rule that names a call, so a
    consumer joins a description to a call by name.

    A tool with no name or no description has no part: there is nothing of its
    own to carry. A tool listed again with other words is a new part, because
    the model reads the new words from then on.
    """
    if not isinstance(tools, list):
        return ()
    parts: list[ContextPart] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name, description = tool.get("name"), tool.get("description")
        if not (isinstance(name, str) and name and isinstance(description, str) and description):
            continue
        listed_name = listed_tool_name(*_tool_names(name))
        if (listed_name, description) in listed:
            continue
        listed.add((listed_name, description))
        parts.append(ContextPart(name=listed_name, text=description))
    return tuple(parts)


def _context_parts(attachment: dict[str, object], body: str) -> tuple[ContextPart, ...]:
    """The named parts of an attachment that describes several things at once,
    or none where the record does not pair each with its name for certain.

    - `mcp_instructions_delta` pairs `addedNames[i]` with `addedBlocks[i]`, as
      the client itself reads the record back.
    - `skill_listing` holds one `- name: description` entry per skill (`- name`
      alone over the listing's budget), in the order of `names`. The entries
      are the body's lines that start a new `- ` item; they pair only when
      there is one per name and each entry's first line names it right after
      `- `, either bare or followed by `: ` — a skill id can itself contain a
      `:` (a plugin's skill is named `plugin:skill`), so a bare `:` is not an
      unambiguous end of the name.
    """
    kind = attachment.get("type")
    if kind == "mcp_instructions_delta":
        names = attachment.get("addedNames")
        blocks = attachment.get("addedBlocks")
        if (
            isinstance(names, list)
            and isinstance(blocks, list)
            and len(names) == len(blocks)
            and all(isinstance(n, str) and n for n in names)
            and all(isinstance(b, str) and b for b in blocks)
        ):
            return tuple(ContextPart(name=n, text=b) for n, b in zip(names, blocks, strict=True))
        return ()
    if kind == "skill_listing":
        names = attachment.get("names")
        if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
            return ()
        entries: list[str] = []
        for line in body.split("\n"):
            if line.startswith("- ") or not entries:
                entries.append(line)
            else:
                entries[-1] += "\n" + line
        if len(entries) != len(names) or not all(
            entry.startswith("- ")
            and (
                (heading := entry.split("\n", 1)[0][2:]) == name or heading.startswith(f"{name}: ")
            )
            for name, entry in zip(names, entries, strict=True)
        ):
            return ()
        return tuple(ContextPart(name=n, text=e) for n, e in zip(names, entries, strict=True))
    return ()


def _body(value: object, depth: int = 0) -> str | None:
    """The text inside an attachment body, whatever shape it is stored in.

    Three shapes occur in real transcripts: a plain string; a list of strings
    (`addedLines`, `addedBlocks`); and a nested object whose own `content` holds
    the text (`file`, `nested_memory`). Bounded against a hostile nesting depth.
    """
    if depth > 4:
        return None
    if isinstance(value, str):
        return value or None
    if isinstance(value, list):
        parts = [text for item in value if (text := _body(item, depth + 1))]
        return "\n".join(parts) or None
    if isinstance(value, dict):
        for key in ("content", "text", "file"):
            found = _body(value.get(key), depth + 1)
            if found:
                return found
    return None


def _recover_session_scoped(
    record: dict[str, object],
    session_id: str,
    initial_prompts: dict[str, str],
    titles: dict[str, str],
    context: dict[str, list[tuple[str, str | None, str, tuple[ContextPart, ...], datetime | None]]],
    compactions: dict[str, list[tuple[str, int | None, int | None, datetime | None]]],
    refusals: dict[str, list[tuple[str | None, str | None, str | None]]],
    generated_titles: dict[str, str],
) -> None:
    """Everything recorded about a session rather than about one of its turns.

    Record shapes upstream's event schema has no place for, each of which
    bounds or explains what the turns say: the initiating prompt (which survives
    compaction, unlike the first user turn), material injected outside the turn
    structure, the compaction boundaries themselves, the provider declining,
    and the client's generated name.
    """
    kind = record.get("type")

    # Assigned rather than kept from the first, as `custom-title` is, though no
    # session was seen to change it.
    if kind == "ai-title":
        title = record.get("aiTitle")
        if isinstance(title, str):
            generated_titles[session_id] = title
        return

    # The client's running totals: not read. They carry no time, follow the
    # work they cover, and add little to the responses' own counts (ADR-0015).
    if kind == "cost-state":
        return

    if kind == "last-prompt":
        prompt = record.get("lastPrompt")
        if isinstance(prompt, str) and prompt:
            initial_prompts.setdefault(session_id, prompt)
        return

    # The client rewrites this record every time the name changes, so the file
    # holds one per rename and the last is the current one -- assigned rather
    # than `setdefault`, which is what `last-prompt` wants and this does not.
    if kind == "custom-title":
        title = record.get("customTitle")
        if isinstance(title, str):
            titles[session_id] = title
        return

    if kind == "attachment":
        attachment = record.get("attachment")
        if not isinstance(attachment, dict):
            return
        listing = _TOOL_LISTINGS.get(str(attachment.get("type")))
        if listing is not None:
            listed = {
                (part.name, part.text)
                for source, _, _, parts, _ in context.get(session_id, ())
                if source == "tool_listing"
                for part in parts
            }
            tool_parts = _tool_parts(attachment.get(listing), listed)
            if tool_parts:
                context.setdefault(session_id, []).append(
                    (
                        "tool_listing",
                        None,
                        "\n\n".join(part.text for part in tool_parts),
                        tool_parts,
                        _timestamp(record.get("timestamp")),
                    )
                )
            return
        entry = _CONTEXT_SOURCES.get(str(attachment.get("type")))
        if entry is None:
            return
        source, body_keys = entry
        body = next(
            (text for key in body_keys if (text := _body(attachment.get(key)))),
            None,
        )
        if body is None:
            return
        name = next(
            (
                value
                for key in _CONTEXT_NAMES
                if isinstance(value := attachment.get(key), str) and value
            ),
            None,
        )
        context.setdefault(session_id, []).append(
            (
                source,
                name,
                body,
                _context_parts(attachment, body),
                _timestamp(record.get("timestamp")),
            )
        )
        return

    if kind != "system":
        return
    subtype = record.get("subtype")
    if subtype == "compact_boundary":
        metadata = record.get("compactMetadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        compactions.setdefault(session_id, []).append(
            (
                str(metadata.get("trigger") or "unknown"),
                _count(metadata.get("preTokens")),
                _count(metadata.get("cumulativeDroppedTokens")),
                _timestamp(record.get("timestamp")),
            )
        )
    elif subtype in ("model_refusal_fallback", "model_consent_fallback"):
        refusals.setdefault(session_id, []).append(
            (
                _text(record.get("apiRefusalCategory")),
                _text(record.get("originalModel")),
                _text(record.get("fallbackModel")),
            )
        )


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _response_id(record: dict[str, object]) -> str | None:
    """The provider response an `assistant` record belongs to, if it names one."""
    if record.get("type") != "assistant":
        return None
    return _text(_mapping(record.get("message")).get("id"))


def _model_response(record: dict[str, object]) -> ModelResponse | None:
    """What one record states about its provider response, or None if it is
    not a usage-bearing `assistant` record (ADR-0014, rule 1).

    Every field is this record's own: the caller keeps the latest record per
    response, so nothing is merged across records (rule 4). Final is a stop
    reason on this record (rule 5).
    """
    message = _mapping(record.get("message"))
    usage = message.get("usage")
    response_id = _response_id(record)
    if response_id is None or not isinstance(usage, dict):
        return None
    return ModelResponse(
        response_id=response_id,
        request_id=_text(record.get("requestId")),
        model=_text(message.get("model")),
        occurred_at=_timestamp(record.get("timestamp")),
        final=message.get("stop_reason") is not None,
        is_sidechain=False,
        usage=_token_usage(usage),
        service_tier=_text(usage.get("service_tier")),
        speed=_text(usage.get("speed")),
        inference_region=_text(usage.get("inference_geo")),
    )


def _token_usage(usage: dict[str, object]) -> TokenUsage:
    """Claude Code's `usage`, in the disjoint buckets. Its `input_tokens`
    already excludes cache reads and writes, so it is uncached input as is."""
    cache = _mapping(usage.get("cache_creation"))
    details = _mapping(usage.get("output_tokens_details"))
    server = _mapping(usage.get("server_tool_use"))
    return TokenUsage(
        input_tokens=_count(usage.get("input_tokens")),
        cache_read_input_tokens=_count(usage.get("cache_read_input_tokens")),
        cache_creation_input_tokens=_count(usage.get("cache_creation_input_tokens")),
        cache_creation_5m_input_tokens=_count(cache.get("ephemeral_5m_input_tokens")),
        cache_creation_1h_input_tokens=_count(cache.get("ephemeral_1h_input_tokens")),
        output_tokens=_count(usage.get("output_tokens")),
        reasoning_tokens=_count(details.get("thinking_tokens")),
        web_search_requests=_count(server.get("web_search_requests")),
        web_fetch_requests=_count(server.get("web_fetch_requests")),
    )


def _timestamp(value: object) -> datetime | None:
    """A record's timestamp as an instant in UTC, or None where it stated none.

    **One rule, and it is the dependency's** (ADR-0010). `adr-sensor` resolves
    the session start by converting an offset-bearing value to UTC and taking a
    value with no offset as UTC; this does the same, so the two time fields on
    the model cannot resolve a zone differently. A model where the session start
    guesses and a turn's time refuses to is one a consumer has to memorise.

    Converting to UTC rather than passing the offset through is lossless -- the
    same instant, one canonical spelling -- and it is what lets times from
    machines in different zones be compared, sorted and folded at all. `Z` needs
    no rewriting here: `fromisoformat` accepts it on every Python this package
    supports.

    An unparseable value is None, which is the *absence* of a time rather than
    an interpretation of one -- the line this package does not cross is
    inventing a value the transcript never stated.

    The conversion is inside the guard, not after it, because the parse is not
    the only step that rejects a value: a boundary instant `fromisoformat`
    accepts can still have an offset that pushes it off the end of `datetime`,
    and `astimezone` raises `OverflowError` -- not a `ValueError` -- when it
    does. A record's timestamp is an arbitrary string from the file, so that is
    reachable by any writer; left to escape it fails the whole kind and discards
    every valid session, rather than leaving this one value absent.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            return moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC)
    except (OverflowError, ValueError):
        return None


def _decode_project_directory(name: str) -> str | None:
    """`-Users-me-Projects-thing` -> `/Users/me/Projects/thing`, if it uniquely exists.

    A dash separates path segments *and* appears inside directory names, so more
    than one regrouping of the parts can each resolve to a real directory (e.g.
    both `/a-b/c` and `/a/b-c` on disk for `-a-b-c`). Picking the first one found
    would be exactly the confident wrong answer this module refuses elsewhere —
    so every full regrouping is tried, and a path is returned only when exactly
    one of them resolves to an existing directory.
    """
    parts = [part for part in name.lstrip("-").split("-") if part]
    if not parts:
        return None
    matches, complete = _project_directory_candidates(Path("/"), parts)
    # A single match is only unambiguous once every other regrouping was tested
    # and ruled out. One that could not be tested is as unverifiable as one that
    # resolved, so an incomplete search stays unknown rather than reporting the
    # only answer it happened to be able to check.
    if complete and len(matches) == 1:
        return str(matches.pop())
    return None


def _project_directory_candidates(current: Path, parts: list[str]) -> tuple[set[Path], bool]:
    """Every existing directory `parts` can regroup into, and whether every
    regrouping could actually be tested.

    `Path.is_dir()` is refused here for the same reason it is refused for the
    roots and the per-file probes: before Python 3.14 it propagates some
    `OSError`s -- which took the whole kind down from inside this recursion --
    and swallows others, and from 3.14 it swallows every one and reports
    `False`, indistinguishable from a candidate that does not exist. Either way
    a candidate this process cannot stat would leave the comparison silently,
    and two real matches collapsing into one is precisely the confident wrong
    answer `_decode_project_directory` exists to refuse. `stat()` always
    raises, on every supported version, so an untestable candidate is reported
    as untestable instead.
    """
    if not parts:
        return {current}, True
    matches: set[Path] = set()
    complete = True
    for end in range(len(parts), 0, -1):
        candidate = current / "-".join(parts[:end])
        try:
            is_dir = stat.S_ISDIR(candidate.stat().st_mode)
        except FileNotFoundError:
            # This regrouping simply does not exist, which is the ordinary
            # answer for all but one branch of the search.
            continue
        except OSError:
            complete = False
            continue
        if not is_dir:
            continue
        found, subtree_complete = _project_directory_candidates(candidate, parts[end:])
        matches |= found
        complete = complete and subtree_complete
    return matches, complete


def _same_file(a: Path, b: Path) -> bool:
    """Whether two paths name the same file, however differently each is spelled.

    `collect_file`'s own `path` argument and `_discover_transcripts`'s walk
    output can disagree on relative-versus-absolute form for the identical
    file -- the caller and the walk have no shared convention to guarantee
    otherwise. A bare `!=` would then read one file as two claimants of its
    raw session id (ADR-0008) and manufacture a collision that does not
    exist, withholding MCP enrichment over nothing. `samefile` compares by
    device and inode, so it agrees regardless of spelling; a stat failure on
    either side (a candidate gone since the walk) falls back to "not this
    one" rather than raising out of an ambiguity check.
    """
    if a == b:
        return True
    try:
        return a.samefile(b)
    except OSError:
        return False


def _within_window(path: Path, window: Window) -> bool:
    if window.since is None:
        return True
    modified = datetime.fromtimestamp(path.stat().st_mtime, tz=window.since.tzinfo)
    return modified >= window.since


def _discover_transcripts(
    root: Path, walk: Callable[..., Iterator[tuple[str, list[str], list[str]]]] = os.walk
) -> tuple[list[Path], list[OSError]]:
    """Every `*.jsonl` path under `root`, and every subtree scan `glob()`
    would have silently dropped.

    `Path.glob()`/`Path.rglob()` suppress every `OSError` raised while
    scanning the filesystem as of Python 3.13 -- including a `PermissionError`
    on a directory this process cannot list -- so a subdirectory this process
    cannot enter vanishes from `**/*.jsonl` with no trace: not a failure, not
    even a path the per-file `stat()` guards below get a chance to report on.
    Nothing downstream can recover a file glob never yielded a path for in the
    first place -- unlike a listed path that later fails to stat or parse,
    there is no filename here for `_ambiguous_transcript_ids` to fall back to
    either (ADR-0008's fallback presumes a name was seen).

    `os.walk`'s `onerror` is the one stdlib primitive still willing to name a
    directory it could not scan rather than swallowing it the way `glob()`
    now does; each error's `filename` attribute is the directory that failed.

    A `*.jsonl` under `subagents/` that is not an agent's transcript -- a
    workflow run's journal -- is not listed (`_is_transcript`).
    """
    files: list[Path] = []
    failures: list[OSError] = []
    try:
        resolved_root: Path | None = root.resolve()
    except (RuntimeError, OSError):
        resolved_root = None
    for dirpath, _dirnames, filenames in walk(root, onerror=failures.append):
        files.extend(Path(dirpath) / name for name in filenames if name.endswith(".jsonl"))
    return sorted(
        path for path in files if _is_listed_transcript(path, root, resolved_root)
    ), failures


def _is_listed_transcript(path: Path, root: Path, resolved_root: Path | None) -> bool:
    """`_is_transcript` for a path a walk of `root` listed, without resolving it.

    A walk that does not follow symlinks reaches a file through real
    directories only, so unless the file is itself a symlink it resolves to
    `root` resolved plus the same names below it. `_subagents_directory` then
    reads the same names it would after resolving both, and resolving each of
    thousands of files costs a system call per path component on every walk.
    A symlinked file, or a root that does not resolve, takes the full path.
    """
    if resolved_root is None or path.suffix != ".jsonl" or os.path.islink(path):
        return _is_transcript(path, root)
    try:
        below = path.relative_to(root).parts
    except ValueError:
        return _is_transcript(path, root)
    return _SUBAGENT_DIR not in below[:-1] or path.name.startswith("agent-")
