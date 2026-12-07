"""The recovery pass of an incremental read reads only the appended bytes.

`collect_file` projects only the records appended since its last call, but its
second pass, which recovers what upstream drops (call ids, results, times,
permission modes, responses), read the whole committed prefix again on every
call. On a 61.5 MB transcript that pass was about 270 ms of a 330 ms warm call.
The pass now keeps its fold beside the projection and continues from its own
offset (ADR-0048). Each test here holds the incremental result to the cold one.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from openaidr.collector import IncrementalCollector, collect
from openaidr.kinds import parse_kind_filter
from openaidr.readers import claude_code
from openaidr.readers.base import Window
from openaidr.readers.claude_code import ClaudeCodeReader
from openaidr.readers.claude_code_mcp import MCPLogIndex
from tests.fixtures.claude_jsonl import (
    ai_title,
    assistant_response,
    assistant_tool_use,
    custom_title,
    last_prompt,
    system_event,
    tool_result,
    user_text,
    write_session,
)

_USAGE = {"input_tokens": 10, "output_tokens": 2}


def _reader(root: Path) -> ClaudeCodeReader:
    return ClaudeCodeReader(root=root, mcp_logs=MCPLogIndex(by_session={}, root_found=False))


def _append(path: Path, *records: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


def _assert_matches_cold(root: Path, path: Path, incremental: IncrementalCollector) -> None:
    warm = incremental.collect("claude-code", path)
    cold = collect(parse_kind_filter(["claude-code"]), Window(since=None), readers=[_reader(root)])
    assert warm.failures == cold.failures
    assert warm.sessions == cold.sessions


def test_a_warm_read_does_not_read_the_transcript_from_byte_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_session(
        tmp_path, "-work-project", [user_text("s1", "u1", "2026-09-18T10:00:00Z", "look")]
    )
    incremental = IncrementalCollector(readers=[_reader(tmp_path)])
    incremental.collect("claude-code", path)
    cold_reads: list[int | None] = []
    original = claude_code._recorded

    def counted(file: Path, *, limit: int | None = None):
        cold_reads.append(limit)
        return original(file, limit=limit)

    monkeypatch.setattr(claude_code, "_recorded", counted)
    _append(path, assistant_tool_use("s1", "u2", "2026-09-18T10:00:01Z", "toolu_1", "Read"))
    session = incremental.collect("claude-code", path).sessions[0]
    assert cold_reads == []
    assert session.turns[-1].tool_calls[0].provider_call_id == "toolu_1"


def test_each_append_matches_a_cold_read(tmp_path: Path) -> None:
    """Every fold the recovery pass carries across records: a permission mode
    declared once and carried on, a uuid a resumed session writes again, a
    second session in the same file, results, denials, refusals, compactions,
    titles, and a response revised by its final record."""
    path = write_session(
        tmp_path,
        "-work-project",
        [user_text("s1", "u1", "2026-09-18T10:00:00Z", "start", permissionMode="plan")],
    )
    incremental = IncrementalCollector(readers=[_reader(tmp_path)])
    steps: list[list[dict]] = [
        [
            assistant_tool_use("s1", "u2", "2026-09-18T10:00:01Z", "toolu_1", "Bash", {"c": 1}),
            last_prompt("s1", "start"),
        ],
        [
            tool_result("s1", "u3", "2026-09-18T10:00:02Z", "toolu_1", "boom", is_error=True),
            user_text("s1", "u4", "2026-09-18T10:00:03Z", "again", permissionMode="default"),
        ],
        [
            assistant_tool_use("s1", "u5", "2026-09-18T10:00:04Z", "toolu_2", "Bash", {"c": 2}),
            tool_result(
                "s1", "u6", "2026-09-18T10:00:05Z", "toolu_2", "no", toolDenialKind="user-rejected"
            ),
        ],
        [
            system_event(
                "s1",
                "c1",
                "2026-09-18T10:00:06Z",
                "compact_boundary",
                compactMetadata={"trigger": "auto", "preTokens": 900},
            ),
            system_event(
                "s1",
                "r1",
                "2026-09-18T10:00:07Z",
                "model_refusal_fallback",
                apiRefusalCategory="cyber",
                originalModel="a",
                fallbackModel="b",
            ),
            custom_title("s1", "named"),
            ai_title("s1", "generated"),
        ],
        [
            assistant_response("s1", "u7", "2026-09-18T10:00:08Z", "msg_1", _USAGE),
            assistant_response(
                "s1", "u8", "2026-09-18T10:00:09Z", "msg_1", _USAGE, stop_reason="end_turn"
            ),
        ],
        # A resumed session: a new id in the same file, and a uuid written again.
        [
            user_text("s2", "u1", "2026-09-18T11:00:00Z", "resumed", permissionMode="plan"),
            assistant_tool_use("s2", "u2", "2026-09-18T11:00:01Z", "toolu_3", "Read"),
            user_text("s1", "u1", "2026-09-18T11:00:02Z", "start", permissionMode="plan"),
        ],
        [tool_result("s2", "u3", "2026-09-18T11:00:03Z", "toolu_3", "contents")],
    ]
    _assert_matches_cold(tmp_path, path, incremental)
    for records in steps:
        _append(path, *records)
        _assert_matches_cold(tmp_path, path, incremental)


def test_a_partial_record_is_recovered_once_its_newline_arrives(tmp_path: Path) -> None:
    path = write_session(
        tmp_path,
        "-work-project",
        [assistant_tool_use("s1", "u1", "2026-09-18T10:00:00Z", "toolu_1", "Read")],
    )
    incremental = IncrementalCollector(readers=[_reader(tmp_path)])
    incremental.collect("claude-code", path)
    record = json.dumps(tool_result("s1", "u2", "2026-09-18T10:00:01Z", "toolu_1", "body"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(record[:40])
    call = incremental.collect("claude-code", path).sessions[0].turns[0].tool_calls[0]
    assert call.result is None
    with path.open("a", encoding="utf-8") as handle:
        handle.write(record[40:] + "\n")
    _assert_matches_cold(tmp_path, path, incremental)


def test_a_replaced_transcript_recovers_its_fields_from_byte_zero(tmp_path: Path) -> None:
    path = write_session(
        tmp_path,
        "-work-project",
        [
            user_text("s1", "u1", "2026-09-18T10:00:00Z", "one", cwd="/first"),
            assistant_tool_use("s1", "u2", "2026-09-18T10:00:01Z", "toolu_1", "Read", cwd="/first"),
            user_text("s1", "u3", "2026-09-18T10:00:02Z", "two", cwd="/first"),
        ],
    )
    incremental = IncrementalCollector(readers=[_reader(tmp_path)])
    assert incremental.collect("claude-code", path).sessions[0].working_directory == "/first"
    # Shorter than before, so the projection sees a truncation and starts again.
    replacement = [
        user_text("s1", "u9", "2026-09-18T11:00:00Z", "new", cwd="/second"),
        assistant_tool_use("s1", "u8", "2026-09-18T11:00:01Z", "toolu_9", "Read", cwd="/second"),
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in replacement), encoding="utf-8")
    session = incremental.collect("claude-code", path).sessions[0]
    assert session.working_directory == "/second"
    _assert_matches_cold(tmp_path, path, incremental)


def test_a_failed_warm_read_gives_a_cold_read_and_starts_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_session(
        tmp_path,
        "-work-project",
        [assistant_tool_use("s1", "u1", "2026-09-18T10:00:00Z", "toolu_1", "Read")],
    )
    incremental = IncrementalCollector(readers=[_reader(tmp_path)])
    incremental.collect("claude-code", path)
    original = claude_code._Recovery.read
    calls = {"n": 0}

    def failing_once(self, handle, limit):
        calls["n"] += 1
        if calls["n"] == 1:
            handle.readline()
            raise OSError("gone for a moment")
        return original(self, handle, limit)

    monkeypatch.setattr(claude_code._Recovery, "read", failing_once)
    _append(path, tool_result("s1", "u2", "2026-09-18T10:00:01Z", "toolu_1", "body"))
    _assert_matches_cold(tmp_path, path, incremental)
    _append(path, user_text("s1", "u3", "2026-09-18T10:00:02Z", "next"))
    _assert_matches_cold(tmp_path, path, incremental)


def test_a_read_stopped_by_any_error_keeps_no_part_of_the_fold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_session(
        tmp_path,
        "-work-project",
        [assistant_tool_use("s1", "u1", "2026-09-18T10:00:00Z", "toolu_1", "Read")],
    )
    incremental = IncrementalCollector(readers=[_reader(tmp_path)])
    incremental.collect("claude-code", path)
    original = claude_code._Recovery.read
    calls = {"n": 0}

    def folding_then_failing_once(self, handle, limit):
        calls["n"] += 1
        if calls["n"] == 1:
            original(self, handle, limit)
            raise RuntimeError("stopped after folding")
        return original(self, handle, limit)

    monkeypatch.setattr(claude_code._Recovery, "read", folding_then_failing_once)
    _append(
        path,
        assistant_tool_use("s1", "u2", "2026-09-18T10:00:01Z", "toolu_2", "Bash"),
        tool_result("s1", "u3", "2026-09-18T10:00:02Z", "toolu_2", "body"),
    )
    assert incremental.collect("claude-code", path).failures
    _assert_matches_cold(tmp_path, path, incremental)


def test_a_returned_transcript_does_not_change_as_the_fold_goes_on(tmp_path: Path) -> None:
    path = write_session(
        tmp_path,
        "-work-project",
        [
            assistant_tool_use("s1", "u1", "2026-09-18T10:00:00Z", "toolu_1", "Read"),
            system_event("s1", "c1", "2026-09-18T10:00:01Z", "compact_boundary"),
        ],
    )
    reader = _reader(tmp_path)
    reader.collect_file(path)
    before = reader._transcripts[path]
    kept = copy.deepcopy(before)
    _append(
        path,
        tool_result("s1", "u2", "2026-09-18T10:00:02Z", "toolu_1", "body"),
        system_event("s1", "c2", "2026-09-18T10:00:03Z", "compact_boundary"),
    )
    reader.collect_file(path)
    after = reader._transcripts[path]
    assert after.results == {("s1", "toolu_1"): "body"}
    assert len(after.compactions["s1"]) == 2
    assert before == kept
