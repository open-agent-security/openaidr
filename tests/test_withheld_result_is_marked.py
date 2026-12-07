"""A call whose result this reader withholds says so (ADR-0049).

A withheld call reports `pending` with no result (ADR-0001, ADR-0002), as a call
whose result has not come back yet does. A consumer that waits for a result, or
reads a missing one as empty output, needs to tell the two apart. Withholding
is about the result alone: a status the MCP connection log places does not
clear the marker.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openaidr.collector import IncrementalCollector, collect
from openaidr.kinds import parse_kind_filter
from openaidr.readers.base import Window
from openaidr.readers.claude_code import ClaudeCodeReader
from openaidr.readers.claude_code_mcp import MCPLogIndex, read_mcp_logs
from tests.fixtures import mcp_logs as log
from tests.fixtures.claude_jsonl import assistant_tool_use, tool_result, user_text, write_session

_T = "2026-08-01T10:00:0{}.000Z"

_WITHHELD = {
    "a reused call id": [
        assistant_tool_use("s1", "u1", _T.format(0), "dup-id", "Read"),
        assistant_tool_use("s1", "u2", _T.format(1), "dup-id", "Read"),
        tool_result("s1", "u3", _T.format(2), "dup-id", "file contents"),
    ],
    "a reused call id on two shapes": [
        assistant_tool_use("s1", "u1", _T.format(0), "dup-id", "Read"),
        assistant_tool_use("s1", "u2", _T.format(1), "dup-id", "Bash"),
        tool_result("s1", "u3", _T.format(2), "dup-id", "shared result"),
    ],
    "distinct ids with identical arguments": [
        assistant_tool_use("s1", "u1", _T.format(0), "id-1", "Read"),
        assistant_tool_use("s1", "u2", _T.format(1), "id-2", "Read"),
        tool_result("s1", "u3", _T.format(2), "id-1", "result one"),
        tool_result("s1", "u4", _T.format(3), "id-2", "result two"),
    ],
    "a genuine identical repeat": [
        assistant_tool_use("s1", "u1", _T.format(0), "id-1", "Read"),
        tool_result("s1", "u2", _T.format(1), "id-1", "unchanged contents"),
        assistant_tool_use("s1", "u3", _T.format(2), "id-2", "Read"),
        tool_result("s1", "u4", _T.format(3), "id-2", "unchanged contents"),
    ],
}


def _calls(root: Path, mcp_logs: MCPLogIndex | None = None):
    reader = ClaudeCodeReader(
        root=root, mcp_logs=mcp_logs or MCPLogIndex(by_session={}, root_found=False)
    )
    collection = collect(parse_kind_filter(["claude-code"]), Window(since=None), readers=[reader])
    return [c for s in collection.sessions for t in s.turns for c in t.tool_calls]


@pytest.mark.parametrize("records", _WITHHELD.values(), ids=_WITHHELD.keys())
def test_a_withheld_result_is_marked(tmp_path: Path, records: list[dict]) -> None:
    write_session(tmp_path, "-p", records)
    calls = _calls(tmp_path)
    assert [(c.status, c.result, c.result_withheld) for c in calls] == [("pending", None, True)] * 2


@pytest.mark.parametrize("records", _WITHHELD.values(), ids=_WITHHELD.keys())
def test_more_records_do_not_place_a_withheld_result(tmp_path: Path, records: list[dict]) -> None:
    """A consumer that waits for a result can stop waiting on a withheld one."""
    path = write_session(tmp_path, "-p", records)
    reader = ClaudeCodeReader(root=tmp_path, mcp_logs=MCPLogIndex(by_session={}, root_found=False))
    collector = IncrementalCollector(readers=[reader])
    first = [c.span for c in _incremental_calls(collector, path) if c.result_withheld]
    later = [
        assistant_tool_use("s1", "u7", _T.format(7), "id-7", "Read"),
        tool_result("s1", "u8", _T.format(8), "id-7", "a third result"),
        tool_result("s1", "u9", _T.format(9), "dup-id", "a late result"),
        tool_result("s1", "u10", _T.format(9), "id-1", "a late result"),
    ]
    with path.open("a", encoding="utf-8") as handle:
        handle.writelines(json.dumps(record) + "\n" for record in later)
    calls = _incremental_calls(collector, path)
    assert len(first) == 2
    assert [c.span for c in calls if c.result_withheld][:2] == first


def _incremental_calls(collector: IncrementalCollector, path: Path):
    collection = collector.collect("claude-code", path)
    return [c for s in collection.sessions for t in s.turns for c in t.tool_calls]


def test_a_result_not_back_yet_is_not_marked(tmp_path: Path) -> None:
    write_session(
        tmp_path,
        "-p",
        [
            assistant_tool_use("s1", "u1", _T.format(0), "id-1", "Read"),
            tool_result("s1", "u2", _T.format(1), "id-1", "contents"),
            assistant_tool_use("s1", "u3", _T.format(2), "id-2", "Bash", {"command": "ls"}),
        ],
    )
    returned, running = _calls(tmp_path)
    assert (returned.result, returned.result_withheld) == ("contents", False)
    assert (running.status, running.result, running.result_withheld) == ("pending", None, False)


def test_a_status_the_mcp_log_places_keeps_the_result_withheld(tmp_path: Path) -> None:
    session, root, cache = "11111111-2222-3333-4444-555555555555", tmp_path / "p", tmp_path / "c"
    write_session(
        root,
        "project",
        [
            user_text(session, "u0", _T.format(0), "go"),
            assistant_tool_use(session, "a0", _T.format(1), "toolu_0", "mcp__books__search"),
            tool_result(session, "r0", _T.format(2), "toolu_0", "same page"),
            assistant_tool_use(session, "a1", _T.format(3), "toolu_1", "mcp__books__search"),
            tool_result(session, "r1", _T.format(4), "toolu_1", "same page"),
        ],
    )
    log.write_server_log(
        cache,
        "books",
        [
            log.connected(session, transport="stdio"),
            log.calling(session, "search"),
            log.completed(session, "search", ms=5),
            log.calling(session, "search"),
            log.completed(session, "search", ms=6),
        ],
    )
    calls = _calls(root, read_mcp_logs((cache,)))
    assert [(c.status, c.result, c.result_withheld) for c in calls] == [("ok", None, True)] * 2
