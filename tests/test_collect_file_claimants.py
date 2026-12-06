"""`collect_file` withholds the MCP log for a raw session id another
transcript claims, as `collect()` does, while it looks only at the candidates
that can claim this file's ids."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from openaidr.readers.base import Window
from openaidr.readers.claude_code import ClaudeCodeReader
from openaidr.readers.claude_code_mcp import read_mcp_logs
from tests.fixtures import mcp_logs as log
from tests.test_claude_code_mcp import SESSION, _transcript


def _log(cache: Path) -> None:
    log.write_server_log(
        cache,
        "books",
        [log.connected(SESSION, transport="stdio"), log.completed(SESSION, "search")],
        project="-project-one",
    )


def _reader(root: Path, cache: Path) -> ClaudeCodeReader:
    return ClaudeCodeReader(root=root, mcp_logs=read_mcp_logs((cache,)))


def _age_tree(top: Path) -> None:
    for dirpath, _dirs, _files in os.walk(top):
        info = os.stat(dirpath)
        os.utime(dirpath, ns=(info.st_atime_ns, info.st_mtime_ns - 10_000_000_000))


def _state(reader: ClaudeCodeReader, path: Path) -> str:
    sessions, failures = reader.collect_file(path)
    assert failures == []
    (session,) = sessions
    return session.mcp_log_state


def test_a_twin_in_another_project_withholds_as_collect_does(tmp_path: Path) -> None:
    root, cache = tmp_path / "projects", tmp_path / "cache"
    _transcript(root, ["search"], project="-project-one")
    _transcript(root, ["search"], project="-project-two")
    _log(cache)
    path = root / "-project-one" / f"{SESSION}.jsonl"
    expected = {s.mcp_log_state for s in _reader(root, cache).collect(Window(since=None))[0]}
    assert expected == {"session_id_collision"}
    assert _state(_reader(root, cache), path) == "session_id_collision"


def test_a_unique_id_is_not_withheld(tmp_path: Path) -> None:
    root, cache = tmp_path / "projects", tmp_path / "cache"
    _transcript(root, ["search"], project="-project-one")
    _transcript(root, ["search"], project="-project-two", session_id="other-session")
    _log(cache)
    path = root / "-project-one" / f"{SESSION}.jsonl"
    assert _state(_reader(root, cache), path) == "applied"


def test_a_twin_added_between_calls_is_seen_on_the_next(tmp_path: Path) -> None:
    root, cache = tmp_path / "projects", tmp_path / "cache"
    _transcript(root, ["search"], project="-project-one")
    _log(cache)
    _age_tree(root)
    reader = _reader(root, cache)
    path = root / "-project-one" / f"{SESSION}.jsonl"
    assert _state(reader, path) == "applied"
    (root / "-project-two").mkdir()
    shutil.copy(path, root / "-project-two" / path.name)
    _age_tree(root)
    assert _state(reader, path) == "session_id_collision"
    (root / "-project-two" / path.name).unlink()
    _age_tree(root)
    assert _state(reader, path) == "applied"
