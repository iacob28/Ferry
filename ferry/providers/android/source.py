"""An Android phone's shared storage (DCIM, ...) over ADB."""

from __future__ import annotations

import calendar
import posixpath
import shlex
import time
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from ...core.media import MediaItem, SourceError
from ...core.names import time_from_name
from .adb import Adb, AdbError

MAX_DEPTH = 4
SCAN_ACTION = "android.intent.action.MEDIA_SCANNER_SCAN_FILE"


def wall_clock(epoch: float) -> int:
    """Android stores UTC; shift into the server's timezone, like every other source's wall-clock times."""
    return calendar.timegm(time.localtime(epoch))


def parse_listing(text: str, root: str, extensions: set[str]) -> list[MediaItem]:
    """`stat -c '%s %Y %n'` lines ("size mtime /storage/emulated/0/DCIM/...") as media items."""
    items = []
    for line in text.splitlines():
        parts = line.split(" ", 2)
        if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        size, mtime, full = int(parts[0]), int(parts[1]), parts[2]
        rel = posixpath.relpath(full, root)
        segments = rel.split("/")
        name = segments[-1]
        # Hidden files and folders: .thumbnails, .trashed-<when>-IMG.jpg (Android's recycle bin), ...
        if rel.startswith("..") or any(s.startswith(".") for s in segments) or len(segments) > MAX_DEPTH + 1:
            continue
        if name.rsplit(".", 1)[-1].lower() not in extensions:
            continue
        items.append(MediaItem(rel, name, time_from_name(name) or wall_clock(mtime), size))
    return items


class AdbSource:
    """MediaSource over ADB; item paths are relative to the shared storage root (/storage/emulated/0)."""

    def __init__(self, adb: Adb, serial: str, root: str, folders: tuple[str, ...] = ("DCIM",),
                 extensions: tuple[str, ...] = ()):
        self.adb = adb
        self.serial = serial
        self.root = root.rstrip("/") or "/sdcard"
        self.folders = folders
        self.extensions = {e.lower().lstrip(".") for e in extensions}
        # Deleted files, and how many of them Android was asked to drop from its media index.
        self.deleted = 0
        self.rescanned = 0

    def _full(self, item: MediaItem) -> str:
        return posixpath.join(self.root, item.path)

    async def list_media(self) -> list[MediaItem]:
        items: list[MediaItem] = []
        for folder in self.folders:
            top = shlex.quote(posixpath.join(self.root, folder.strip("/")))
            try:
                out = await self.adb.shell(self.serial, f"if [ -d {top} ]; then find {top} -type f "
                                                        f"-exec stat -c '%s %Y %n' {{}} + 2>/dev/null; fi")
            except AdbError as exc:
                raise SourceError(f"listing {folder} on the phone failed: {exc}") from exc
            items.extend(parse_listing(out, self.root, self.extensions))
        return items

    async def download(self, item: MediaItem, dest: Path, on_bytes: Callable[[int], None]) -> int:
        size = item.size or 0
        offset = dest.stat().st_size if dest.exists() else 0
        if offset > size:
            dest.unlink()
            offset = 0
        if offset == size:
            return size
        path = shlex.quote(self._full(item))
        # tail -c +N starts at byte N (1-based): the rest of an interrupted copy.
        command = f"tail -c +{offset + 1} {path} 2>/dev/null" if offset else f"cat {path} 2>/dev/null"
        try:
            with open(dest, "ab" if offset else "wb") as fh:
                await self.adb.stream(self.serial, command, fh, on_bytes)
        except (AdbError, OSError) as exc:
            raise SourceError(f"reading {item.path} failed: {exc}") from exc
        return size

    async def delete(self, item: MediaItem) -> None:
        full = self._full(item)
        try:
            out = await self.adb.shell(self.serial, f"rm -f {shlex.quote(full)} && [ ! -e {shlex.quote(full)} ] && echo ferry-ok")
        except AdbError as exc:
            raise SourceError(f"deleting {item.path} failed: {exc}") from exc
        if "ferry-ok" not in out:
            raise SourceError(f"deleting {item.path} failed: {out.strip() or 'the phone refused'}")
        self.deleted += 1
        # The file is gone, but the Gallery reads Android's media index: rescanning the path drops its entry.
        uri = "file://" + quote(full)
        try:
            out = await self.adb.shell(self.serial, f"am broadcast -a {SCAN_ACTION} -d {shlex.quote(uri)} >/dev/null 2>&1 "
                                                    "&& echo ferry-ok", timeout=30)
        except AdbError:
            return
        if "ferry-ok" in out:
            self.rescanned += 1

    async def thumbnail(self, item: MediaItem) -> bytes:
        raise SourceError("no preview over ADB; decoded from the copy instead")
