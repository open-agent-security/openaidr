"""`os.walk` for readers that walk the same tree on every call.

A daemon asks an incremental reader about one transcript per hook call, and
each ask walks every directory under the transcript and MCP log roots to see
what else is there. Almost none of those directories change between calls,
yet each walk lists all of them again: on a machine with a year of Claude
Code sessions that is tens of thousands of `scandir` calls per hook.

`CachedWalk.walk` yields exactly what `os.walk(top, onerror=onerror)` yields,
top-down and without following symlinks, and in the same order. It keeps each
directory's listing keyed on the directory's device, inode and modification
and status-change times, read before the listing is taken. Adding, removing or
renaming an entry changes a directory's modification time, and a change of
mode or owner (which decides whether it can be listed at all) changes its
status-change time, so an unchanged key means an unchanged listing. A listing
is reused only when both times are older than `SETTLE_NS`: a directory changed
twice within one clock tick would otherwise keep its key while its names
change. Anything that fails, or differs, falls
back to the real `scandir`, so errors reach `onerror` exactly as before.

A symlink's target can change without its parent changing, so a symlink entry
is classified again on every walk, as `os.walk` does. Whether an entry is a
symlink at all cannot change without its parent changing, so that comes from
the listing: `os.walk` asks `islink` of every directory it descends into,
which here would be one more system call per directory on every walk.
"""

from __future__ import annotations

import functools
import os
import stat
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

#: A directory changed this recently is listed again rather than trusted.
SETTLE_NS = 2_000_000_000


@dataclass(frozen=True)
class _Listing:
    key: tuple[int, int, int, int]
    #: `(name, is_dir, is_symlink)` in `scandir` order.
    entries: tuple[tuple[str, bool, bool], ...]


class CachedWalk:
    """One reader's cache of directory listings, across its walks."""

    def __init__(self, settle_ns: int = SETTLE_NS) -> None:
        self._listings: dict[str, _Listing] = {}
        self._settle_ns = settle_ns

    def clear(self) -> None:
        """Drop every retained listing.

        A finished walk prunes directories under the top it was given. A top
        that is not walked again, because it is gone, never gets that prune.
        """
        self._listings.clear()

    def forget_outside(self, tops: Iterable[os.PathLike[str] | str]) -> None:
        """Drop listings that sit under none of `tops`.

        A finished walk prunes only the top it was given. A top that this
        pass does not walk keeps its listings until this drops them. A
        sibling whose name starts with a top is not under that top.
        """
        prefixes: list[tuple[str, str]] = []
        for top in tops:
            text = os.fspath(top)
            prefixes.append((text, os.path.join(text, "")))
        for path in list(self._listings):
            if not any(path == top or path.startswith(child) for top, child in prefixes):
                del self._listings[path]

    def walk(
        self,
        top: os.PathLike[str] | str,
        onerror: Callable[[OSError], object] | None = None,
    ) -> Iterator[tuple[str, list[str], list[str]]]:
        """What `os.walk(top, onerror=onerror)` yields, from cached listings
        where a directory has not changed."""
        stack = [os.fspath(top)]
        seen: set[str] = set()
        now = time.time_ns()
        while stack:
            current = stack.pop()
            seen.add(current)
            try:
                entries = self._entries(current, now)
            except OSError as error:
                self._listings.pop(current, None)
                if onerror is not None:
                    onerror(error)
                continue
            dirs: list[str] = []
            nondirs: list[str] = []
            links: set[str] = set()
            for name, is_dir, is_symlink in entries:
                if is_symlink:
                    links.add(name)
                    # Its target may have changed with no change to this
                    # directory: classify it now, as `entry.is_dir()` would.
                    is_dir = _is_dir(functools.partial(os.stat, os.path.join(current, name)))
                (dirs if is_dir else nondirs).append(name)
            listed = frozenset(dirs)
            yield current, dirs, nondirs
            for name in reversed(dirs):
                path = os.path.join(current, name)
                # Whether a listed name is a symlink is part of the listing just
                # checked against the directory's key: replacing a directory with
                # a symlink changes its parent. A name the caller added is not in
                # the listing, so it is asked about, as `os.walk` asks.
                is_link = name in links if name in listed else os.path.islink(path)
                if not is_link:
                    stack.append(path)
        # Only a walk that finished knows which directories are gone.
        for path in self._listings.keys() - seen:
            if path == os.fspath(top) or path.startswith(os.path.join(os.fspath(top), "")):
                del self._listings[path]

    def _entries(self, path: str, now: int) -> tuple[tuple[str, bool, bool], ...]:
        try:
            info = os.stat(path)
        except OSError:
            key = None
        else:
            key = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
            changed = max(info.st_mtime_ns, info.st_ctime_ns)
            cached = self._listings.get(path)
            if cached is not None and cached.key == key and now - changed >= self._settle_ns:
                return cached.entries
        listed: list[tuple[str, bool, bool]] = []
        with os.scandir(path) as found:
            for entry in found:
                is_dir = _is_dir(entry.stat)
                try:
                    is_symlink = entry.is_symlink()
                except OSError:
                    is_symlink = False
                listed.append((entry.name, is_dir, is_symlink))
        entries = tuple(listed)
        if key is not None:
            self._listings[path] = _Listing(key, entries)
        else:
            self._listings.pop(path, None)
        return entries


def _is_dir(read: Callable[[], os.stat_result]) -> bool:
    """`os.walk`'s own answer: a directory once symlinks are followed, and not
    a directory when that cannot be told (it lists the entry as a file)."""
    try:
        return stat.S_ISDIR(read().st_mode)
    except OSError:
        return False
