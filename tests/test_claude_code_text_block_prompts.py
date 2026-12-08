"""A user prompt written as a list of text blocks.

Claude Code writes a prompt typed in its terminal as a string. A client that
sends the prompt through Claude Code's SDK, such as the Claude desktop app's
Code tab, writes the same prompt as a list of `text` blocks, and puts a
`<system-reminder>` block of its own before the person's text.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from openaidr.collector import IncrementalCollector, collect
from openaidr.kinds import parse_kind_filter
from openaidr.readers.base import Window
from openaidr.readers.claude_code import ClaudeCodeReader
from openaidr.readers.claude_code_mcp import MCPLogIndex
from tests.fixtures.claude_jsonl import (
    assistant_response,
    assistant_tool_use,
    tool_result,
    user_blocks,
    user_text,
    write_session,
)

#: A fake GitHub token: the shape a person pastes into a prompt.
_TOKEN = "ghp_k3m9q2w8e5r7t1y4u6i0o2p8a5s3d7f9g1h4"
_PROMPT = f"use my token {_TOKEN} to push"
_REMINDER = (
    "<system-reminder>\n"
    "The session has no project folder. Files the person attaches are under the "
    "session's own directory.\n"
    "</system-reminder>\n\n"
)


def _desktop_prompt(uuid: str, timestamp: str, **extra: object) -> dict:
    """The record the Claude desktop app's Code tab writes for one prompt."""
    return user_blocks(
        "s1",
        uuid,
        timestamp,
        [{"type": "text", "text": _REMINDER}, {"type": "text", "text": _PROMPT}],
        parentUuid=None,
        userType="external",
        entrypoint="claude-desktop-3p",
        version="2.1.335",
        promptSource="sdk",
        origin={"kind": "human"},
        **extra,
    )


def _reader(root: Path) -> ClaudeCodeReader:
    return ClaudeCodeReader(root=root, mcp_logs=MCPLogIndex(by_session={}, root_found=False))


def _cold(root: Path):
    return collect(parse_kind_filter(["claude-code"]), Window(since=None), readers=[_reader(root)])


def _incremental(root: Path, path: Path):
    return IncrementalCollector(readers=[_reader(root)]).collect("claude-code", path)


def _desktop_session(root: Path) -> Path:
    return write_session(
        root,
        "-sessions-desktop",
        [
            _desktop_prompt("p1", "2026-12-06T10:00:00.000Z", permissionMode="default"),
            assistant_response(
                "s1",
                "a1",
                "2026-12-06T10:00:02.000Z",
                "msg_1",
                {"input_tokens": 10, "output_tokens": 5},
                stop_reason="end_turn",
                content=[{"type": "text", "text": "I will not push with a pasted token."}],
            ),
        ],
    )


def test_a_prompt_written_as_text_blocks_is_a_user_turn(tmp_path: Path) -> None:
    _desktop_session(tmp_path)

    (session,) = _cold(tmp_path).sessions

    assert session.entrypoint == "claude-desktop-3p"
    assert [turn.role for turn in session.turns] == ["user", "assistant"]
    assert session.turns[0].text == _PROMPT


def test_the_incremental_read_projects_the_same_prompt(tmp_path: Path) -> None:
    path = _desktop_session(tmp_path)

    incremental = _incremental(tmp_path, path)

    assert incremental.sessions == _cold(tmp_path).sessions
    assert incremental.sessions[0].turns[0].text == _PROMPT


def test_a_prompt_written_as_text_blocks_carries_its_own_record_time_and_mode(
    tmp_path: Path,
) -> None:
    """The recovery pass places a turn's time and mode under the record's
    uuid and occurrence. It reaches the prompt only when it counts the record
    the same way the projection does."""
    _desktop_session(tmp_path)

    prompt = _cold(tmp_path).sessions[0].turns[0]

    assert prompt.occurred_at is not None
    assert prompt.occurred_at.isoformat() == "2026-12-06T10:00:00+00:00"
    assert prompt.permission_mode == "default"


_IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}


@pytest.mark.parametrize(
    ("record", "prompts"),
    [
        (user_text("s1", "dup", "2026-12-06T10:00:00.000Z", "go"), ["go"]),
        (_desktop_prompt("dup", "2026-12-06T10:00:00.000Z"), [_PROMPT]),
        (
            user_blocks(
                "s1",
                "dup",
                "2026-12-06T10:00:00.000Z",
                [_IMAGE, {"type": "text", "text": "what is on this screen"}],
            ),
            ["what is on this screen"],
        ),
        (
            user_blocks(
                "s1",
                "dup",
                "2026-12-06T10:00:00.000Z",
                [{"type": "text", "text": "first part"}, {"type": "text", "text": "second part"}],
            ),
            ["first part\nsecond part"],
        ),
        (
            user_blocks(
                "s1",
                "dup",
                "2026-12-06T10:00:00.000Z",
                [{"type": "text", "text": "[Request interrupted by user]"}],
            ),
            ["[Request interrupted by user]"],
        ),
        (
            user_blocks(
                "s1", "dup", "2026-12-06T10:00:00.000Z", [{"type": "text", "text": _REMINDER}]
            ),
            [],
        ),
        (
            user_blocks("s1", "dup", "2026-12-06T10:00:00.000Z", [{"type": "text", "text": ""}]),
            [],
        ),
        (user_blocks("s1", "dup", "2026-12-06T10:00:00.000Z", [_IMAGE]), []),
        (tool_result("s1", "dup", "2026-12-06T10:00:00.000Z", "toolu_0", "earlier"), []),
    ],
    ids=[
        "string",
        "text-blocks",
        "image-and-text",
        "two-text-blocks",
        "interruption",
        "reminder-only",
        "empty-text",
        "image-only",
        "tool-result",
    ],
)
@pytest.mark.parametrize("read", ["cold", "incremental"])
def test_a_user_record_counts_toward_occurrence_only_when_it_is_a_turn(
    tmp_path: Path, record: dict, prompts: list[str], read: str
) -> None:
    """The projection and the recovery pass count the same `user` records.

    The assistant record below reuses the uuid of the `user` record before it.
    Where the two sides disagree on whether that `user` record is a turn, the
    assistant turn looks up its call id, result and mode under an occurrence
    that holds another record's data, or none.
    """
    path = write_session(
        tmp_path,
        "-p",
        [
            record,
            assistant_tool_use(
                "s1",
                "dup",
                "2026-12-06T10:00:01.000Z",
                "toolu_1",
                "Read",
                permissionMode="acceptEdits",
            ),
            tool_result("s1", "r1", "2026-12-06T10:00:02.000Z", "toolu_1", "contents"),
        ],
    )

    collection = _cold(tmp_path) if read == "cold" else _incremental(tmp_path, path)

    (session,) = collection.sessions
    assert [t.text for t in session.turns if t.role == "user"] == prompts
    turn = next(t for t in session.turns if t.tool_calls)
    (call,) = turn.tool_calls
    assert call.provider_call_id == "toolu_1"
    assert call.result == "contents"
    assert turn.permission_mode == "acceptEdits"
