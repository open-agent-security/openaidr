"""`CachedWalk.walk` yields what `os.walk` yields, however the tree changes."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from openaidr.readers._walk import CachedWalk


def _os(top: Path) -> tuple[list[tuple[str, list[str], list[str]]], list[str]]:
    errors: list[OSError] = []
    rows = list(os.walk(top, onerror=errors.append))
    return rows, [str(e.filename) for e in errors]


def _cached(
    walk: CachedWalk, top: Path
) -> tuple[list[tuple[str, list[str], list[str]]], list[str]]:
    errors: list[OSError] = []
    rows = list(walk.walk(top, onerror=errors.append))
    return rows, [str(e.filename) for e in errors]


def _age(path: Path, seconds: int = 10) -> None:
    """Move a directory's time back, so its listing counts as settled."""
    info = path.stat()
    then = info.st_mtime_ns - seconds * 1_000_000_000
    os.utime(path, ns=(info.st_atime_ns, then), follow_symlinks=False)


def _age_tree(top: Path) -> None:
    for dirpath, _dirs, _files in os.walk(top):
        _age(Path(dirpath))


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    (root / "a" / "subagents").mkdir(parents=True)
    (root / "b").mkdir()
    (root / "a" / "s1.jsonl").write_text("{}\n")
    (root / "a" / "subagents" / "agent-1.jsonl").write_text("{}\n")
    (root / "b" / "s2.jsonl").write_text("{}\n")
    (root / "top.txt").write_text("x")
    _age_tree(root)
    return root


def _remove(directory: Path) -> None:
    for p in directory.iterdir():
        p.unlink()
    directory.rmdir()


def _same(walk: CachedWalk, top: Path) -> None:
    assert _cached(walk, top) == _os(top)


def test_an_unchanged_tree_reads_the_same_twice(tree: Path) -> None:
    walk = CachedWalk()
    _same(walk, tree)
    _same(walk, tree)


@pytest.mark.parametrize(
    "change",
    [
        lambda r: (r / "a" / "new.jsonl").write_text("{}\n"),
        lambda r: (r / "a" / "s1.jsonl").unlink(),
        lambda r: (r / "b" / "s2.jsonl").rename(r / "b" / "renamed.jsonl"),
        lambda r: (r / "c" / "d").mkdir(parents=True),
        lambda r: _remove(r / "b"),
        lambda r: ((r / "a" / "s1.jsonl").unlink(), (r / "a" / "s1.jsonl").mkdir()),
    ],
    ids=[
        "add file",
        "remove file",
        "rename file",
        "add directory",
        "remove directory",
        "file becomes directory",
    ],
)
def test_each_change_is_seen_once_it_settles(tree: Path, change) -> None:
    walk = CachedWalk()
    _same(walk, tree)
    change(tree)
    _age_tree(tree)
    _same(walk, tree)
    _same(walk, tree)


def test_a_recent_directory_is_listed_again_even_with_the_same_key(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    walk = CachedWalk()
    _same(walk, fresh)
    info = fresh.stat()
    (fresh / "same-tick.jsonl").write_text("{}\n")
    # Two changes inside one clock tick leave the key as it was.
    os.utime(fresh, ns=(info.st_atime_ns, info.st_mtime_ns))
    _same(walk, fresh)


def test_a_symlink_retargeted_without_touching_its_parent(tree: Path) -> None:
    link = tree / "link"
    link.symlink_to(tree / "a")
    _age_tree(tree)
    walk = CachedWalk()
    _same(walk, tree)
    info = tree.stat()
    link.unlink()
    link.symlink_to(tree / "top.txt")
    os.utime(tree, ns=(info.st_atime_ns, info.st_mtime_ns))
    _same(walk, tree)
    link.unlink()
    link.symlink_to(tree / "missing")
    os.utime(tree, ns=(info.st_atime_ns, info.st_mtime_ns))
    _same(walk, tree)


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_an_unreadable_directory_is_reported_the_same(tree: Path) -> None:
    walk = CachedWalk()
    _same(walk, tree)
    locked = tree / "b"
    locked.chmod(0)
    try:
        _age_tree(tree)
        _same(walk, tree)
        _same(walk, tree)
    finally:
        locked.chmod(0o755)
    _age_tree(tree)
    _same(walk, tree)


def test_a_missing_top_is_reported_the_same(tmp_path: Path) -> None:
    assert _cached(CachedWalk(), tmp_path / "gone") == _os(tmp_path / "gone")


def test_a_caller_editing_the_lists_does_not_change_the_next_walk(tree: Path) -> None:
    walk = CachedWalk()
    for _top, dirs, files in walk.walk(tree):
        dirs.clear()
        files.clear()
    _same(walk, tree)


def test_listings_of_removed_directories_are_dropped(tree: Path) -> None:
    walk = CachedWalk()
    _same(walk, tree)
    for p in (tree / "b").iterdir():
        p.unlink()
    (tree / "b").rmdir()
    _age_tree(tree)
    _same(walk, tree)
    assert str(tree / "b") not in walk._listings  # pyright: ignore[reportPrivateUsage]


def test_listings_outside_the_tops_still_walked_are_dropped(tmp_path: Path) -> None:
    """A walk prunes only under its own top. A sibling whose name starts
    with that top stays in the cache until something drops it."""
    cache = tmp_path / "cache"
    sibling = tmp_path / "cache2"
    (cache / "a").mkdir(parents=True)
    (sibling / "b").mkdir(parents=True)
    walk = CachedWalk()
    list(walk.walk(cache))
    list(walk.walk(sibling))

    walk.forget_outside([cache])

    assert str(cache) in walk._listings  # pyright: ignore[reportPrivateUsage]
    assert str(cache / "a") in walk._listings  # pyright: ignore[reportPrivateUsage]
    assert str(sibling) not in walk._listings  # pyright: ignore[reportPrivateUsage]
    assert str(sibling / "b") not in walk._listings  # pyright: ignore[reportPrivateUsage]


def test_a_symlink_whose_target_changes_type_elsewhere(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (root / "link").symlink_to(target)
    _age_tree(root)
    walk = CachedWalk()
    _same(walk, root)
    # The target becomes a file; the directory holding the link is untouched.
    target.rmdir()
    target.write_text("now a file")
    _same(walk, root)
