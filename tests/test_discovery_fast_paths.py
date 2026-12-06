"""The shortcuts the incremental readers take on every hook call give what the
full computation gives: the walk's symlink test, transcript discovery without
`resolve()`, and the per-directory memo of MCP log discovery."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openaidr.readers._walk import CachedWalk
from openaidr.readers.claude_code import _discover_transcripts, _is_transcript
from openaidr.readers.claude_code_mcp import _discover_mcp_logs, _walk_log_dirs
from tests.test_cached_walk import _age_tree, _same

# -- the walk ---------------------------------------------------------------


def test_a_directory_replaced_by_a_symlink_is_not_descended(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.jsonl").write_text("{}\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "g.jsonl").write_text("{}\n")
    _age_tree(root)
    walk = CachedWalk()
    _same(walk, root)
    (root / "a" / "f.jsonl").unlink()
    (root / "a").rmdir()
    (root / "a").symlink_to(elsewhere)
    _age_tree(root)
    _same(walk, root)
    _same(walk, root)


def test_a_name_the_caller_adds_is_descended_as_os_walk_would(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "real").mkdir(parents=True)
    (root / "real" / "f").write_text("x")
    (root / "link").symlink_to(root / "real")
    (root / "plain").write_text("x")
    (root / "flink").symlink_to(root / "plain")
    _age_tree(root)

    def rows(walk):
        out = []
        for top, dirs, files in walk:
            out.append((top, sorted(dirs), sorted(files)))
            if top == str(root):
                # Two names the listing gave as files: one plain, one a link.
                dirs[:] = ["real", "link", "plain", "flink"]
        return out

    walk = CachedWalk()
    assert rows(walk.walk(root)) == rows(os.walk(root))
    assert rows(walk.walk(root)) == rows(os.walk(root))


# -- transcript discovery ---------------------------------------------------


def _by_resolving(root: Path) -> list[Path]:
    """What discovery listed before: every `*.jsonl`, through `_is_transcript`."""
    files = [
        Path(dirpath) / name
        for dirpath, _dirs, names in os.walk(root)
        for name in names
        if name.endswith(".jsonl")
    ]
    return sorted(path for path in files if _is_transcript(path, root))


@pytest.fixture
def projects(tmp_path: Path) -> Path:
    root = tmp_path / "projects"
    session = root / "-p" / "s1"
    (session / "subagents" / "workflows" / "run").mkdir(parents=True)
    (root / "-p" / "s1.jsonl").write_text("{}\n")
    (session / "subagents" / "agent-1.jsonl").write_text("{}\n")
    (session / "subagents" / "journal.jsonl").write_text("{}\n")
    (session / "subagents" / "workflows" / "run" / "agent-2.jsonl").write_text("{}\n")
    (session / "subagents" / "workflows" / "run" / "journal.jsonl").write_text("{}\n")
    (root / "-p" / ".jsonl").write_text("{}\n")
    return root


def test_discovery_lists_what_resolving_each_file_lists(projects: Path) -> None:
    found, failures = _discover_transcripts(projects)
    assert failures == []
    assert found == _by_resolving(projects)
    assert projects / "-p" / "s1" / "subagents" / "journal.jsonl" not in found


def test_a_symlinked_file_is_judged_by_where_it_points(projects: Path, tmp_path: Path) -> None:
    # Lexically a main session; resolved, it sits under another `subagents`.
    outside = tmp_path / "outside" / "subagents"
    outside.mkdir(parents=True)
    (outside / "journal.jsonl").write_text("{}\n")
    (projects / "-p" / "pointer.jsonl").symlink_to(outside / "journal.jsonl")
    # Lexically under `subagents`; resolved, a main session in the root.
    (projects / "-p" / "s1" / "subagents" / "back.jsonl").symlink_to(projects / "-p" / "s1.jsonl")
    (projects / "-p" / "loop.jsonl").symlink_to(projects / "-p" / "loop.jsonl")
    assert _discover_transcripts(projects)[0] == _by_resolving(projects)


def test_a_root_reached_through_a_symlink(projects: Path, tmp_path: Path) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(projects)
    assert _discover_transcripts(alias)[0] == _by_resolving(alias)
    dotted = projects / "-p" / ".." / "-p" / ".."
    assert _discover_transcripts(dotted)[0] == _by_resolving(dotted)


def test_a_root_under_a_subagents_directory(tmp_path: Path) -> None:
    root = tmp_path / "subagents" / "projects"
    (root / "-p").mkdir(parents=True)
    (root / "-p" / "s1.jsonl").write_text("{}\n")
    assert _discover_transcripts(root)[0] == _by_resolving(root) == [root / "-p" / "s1.jsonl"]


# -- MCP log discovery ------------------------------------------------------


def _log(cache: Path, project: str, server: str, name: str) -> None:
    directory = cache / project / f"mcp-logs-{server}"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text("{}\n")


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    root = tmp_path / "cache"
    _log(root, "-a", "books", "2026-01-01.jsonl")
    _log(root, "-a", "books", "2026-01-02.jsonl")
    _log(root, "-a", "maps", "2026-01-01.jsonl")
    _log(root, "-b", "books", "2026-01-03.jsonl")
    (root / "-a" / "mcp-logs-books" / "notes.txt").write_text("not a log")
    return root


@pytest.mark.parametrize(
    "change",
    [
        lambda c: _log(c, "-a", "books", "2026-01-04.jsonl"),
        lambda c: (c / "-a" / "mcp-logs-books" / "2026-01-01.jsonl").unlink(),
        lambda c: _log(c, "-c", "new", "2026-02-01.jsonl"),
        lambda c: (
            [p.unlink() for p in (c / "-b" / "mcp-logs-books").iterdir()]
            and (c / "-b" / "mcp-logs-books").rmdir()
        ),
        lambda c: (c / "-a" / "mcp-logs-maps" / "2026-01-01.jsonl").rename(
            c / "-a" / "mcp-logs-maps" / "2026-01-09.jsonl"
        ),
    ],
    ids=["add log", "remove log", "add server", "remove server", "rename log"],
)
def test_memoized_discovery_matches_a_fresh_one(cache: Path, change) -> None:
    walk, memos = CachedWalk(), {}
    _age_tree(cache)
    first = _discover_mcp_logs((cache,), walk.walk, memos)
    assert first == _discover_mcp_logs((cache,))
    change(cache)
    _age_tree(cache)
    second = _discover_mcp_logs((cache,), walk.walk, memos)
    assert second == _discover_mcp_logs((cache,))
    assert second != first


def test_an_unchanged_cache_gives_the_same_objects(cache: Path) -> None:
    walk, memo = CachedWalk(), {}
    _age_tree(cache)
    first, _ = _walk_log_dirs(cache, walk.walk, memo)
    second, _ = _walk_log_dirs(cache, walk.walk, memo)
    assert second == first
    assert all(a is b for a, b in zip(first, second, strict=True))


def test_the_memo_forgets_removed_directories(cache: Path) -> None:
    memo: dict = {}
    _walk_log_dirs(cache, os.walk, memo)
    gone = cache / "-b" / "mcp-logs-books"
    for path in gone.iterdir():
        path.unlink()
    gone.rmdir()
    _walk_log_dirs(cache, os.walk, memo)
    assert str(gone) not in memo
