"""CLI store digests: a path that is not a store file drops what it held."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openaidr.readers.cursor import CursorReader
from tests.fixtures.cursor_store import Conversation


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".cursor"


@pytest.fixture
def logs(tmp_path: Path) -> Path:
    return tmp_path / "tmp" / f"cursor-agent-logs-{os.getuid()}"


def _reader(home: Path, logs: Path) -> CursorReader:
    return CursorReader(root=home, log_root=logs)


def test_a_store_path_that_is_not_a_file_drops_its_digest(home: Path, logs: Path) -> None:
    """A missing store drops its digest. A directory at that path is not a
    store either, so it drops the digest too. A file that is there and
    cannot be read keeps it. Another session's digest stays.
    """
    reader = _reader(home, logs)
    gone = Conversation("a1")
    gone.user("go")
    gone_store = gone.write(home / "chats")
    kept = Conversation("b1", cwd="/work/other")
    kept.user("stay")
    kept_store = kept.write(home / "chats")

    assert [s.session_id for s in reader.collect_file(gone_store)[0]] == ["cursor:a1"]
    assert [s.session_id for s in reader.collect_file(kept_store)[0]] == ["cursor:b1"]

    gone_store.with_name(gone_store.name + "-wal").unlink(missing_ok=True)
    gone_store.with_name(gone_store.name + "-shm").unlink(missing_ok=True)
    gone_store.write_bytes(b"not a database")
    unread, failures = reader.collect_file(gone_store)
    assert unread == [] and failures
    assert "cursor:a1" in reader._digests
    assert "cursor:b1" in reader._digests

    gone_store.unlink()
    gone_store.mkdir()
    sessions, failures = reader.collect_file(gone_store)

    assert sessions == []
    assert [f.message for f in failures] == [f"{gone_store}: not a regular file"]
    assert "cursor:a1" not in reader._digests
    assert "cursor:a1" not in reader._cli_ids
    assert "cursor:b1" in reader._digests
    assert reader.collect_file(kept_store) == ([], [])

    gone_store.rmdir()
    gone.write(home / "chats")
    restored, failures = reader.collect_file(gone_store)
    assert failures == []
    assert [s.session_id for s in restored] == ["cursor:a1"]


def test_a_store_whose_parent_is_a_file_drops_its_digest(home: Path, logs: Path) -> None:
    """A parent that is a file cannot hold a store, so the digest goes."""
    reader = _reader(home, logs)
    conversation = Conversation("a1")
    conversation.user("go")
    store = conversation.write(home / "chats")
    other = Conversation("b1", cwd="/work/other")
    other.user("stay")
    other_store = other.write(home / "chats")

    assert [s.session_id for s in reader.collect_file(store)[0]] == ["cursor:a1"]
    assert [s.session_id for s in reader.collect_file(other_store)[0]] == ["cursor:b1"]

    parent = store.parent
    for leftover in parent.iterdir():
        leftover.unlink()
    parent.rmdir()
    parent.write_text("not a directory")

    sessions, failures = reader.collect_file(store)

    assert sessions == []
    assert failures and str(store) in failures[0].message
    assert "cursor:a1" not in reader._digests
    assert "cursor:b1" in reader._digests
