"""An iPhone's camera roll over AFC, read only."""

from __future__ import annotations

import asyncio
import calendar
import posixpath
import time
from pathlib import Path
from typing import Callable

from ...core.media import MediaItem, SourceError
from ...core.names import time_from_name
from ...thumbs import EXIF_SCAN, ThumbnailError, exif_thumbnail

CHUNK = 1 << 20
MAX_DEPTH = 3
# AFC answers several requests at once; stat this many entries in parallel while listing.
STAT_BATCH = 32

DELETE_REFUSED = ("iPhone photos are never deleted over USB: the Photos library would keep entries for files "
                  "that are gone. Delete them in the Photos app after checking the destination.")


def _epoch(value) -> float:
    return value.timestamp() if hasattr(value, "timestamp") else float(value)


def wall_clock(epoch: float) -> int:
    """iOS stores UTC; shift into the server's timezone, like every other source's wall-clock times."""
    return calendar.timegm(time.localtime(epoch))


class AfcSource:
    """MediaSource over an open AFC service (paths relative to /var/mobile/Media)."""

    def __init__(self, afc, folders: tuple[str, ...] = ("DCIM",), extensions: tuple[str, ...] = ()):
        self.afc = afc
        self.folders = folders
        self.extensions = {e.lower().lstrip(".") for e in extensions}

    async def _stat_all(self, paths: list[str]) -> list[dict | None]:
        async def one(path: str) -> dict | None:
            try:
                return await self.afc.stat(path)
            except OSError:
                return None  # deleted while listing

        out: list[dict | None] = []
        for i in range(0, len(paths), STAT_BATCH):
            out.extend(await asyncio.gather(*(one(p) for p in paths[i:i + STAT_BATCH])))
        return out

    async def _walk(self, top: str, depth: int, items: list[MediaItem]) -> None:
        names = sorted(n for n in await self.afc.listdir(top) if n not in (".", "..", "") and not n.startswith("."))
        paths = [posixpath.join(top, n) for n in names]
        for name, path, st in zip(names, paths, await self._stat_all(paths)):
            if st is None:
                continue
            if st.get("st_ifmt") == "S_IFDIR":
                if depth < MAX_DEPTH:
                    await self._walk(path, depth + 1, items)
                continue
            if st.get("st_ifmt", "S_IFREG") != "S_IFREG" or name.rsplit(".", 1)[-1].lower() not in self.extensions:
                continue
            created = time_from_name(name) or wall_clock(_epoch(st.get("st_birthtime") or st["st_mtime"]))
            items.append(MediaItem(path, name, created, int(st["st_size"])))

    async def list_media(self) -> list[MediaItem]:
        items: list[MediaItem] = []
        try:
            for folder in self.folders:
                folder = folder.strip("/")
                if await self.afc.exists(folder):
                    await self._walk(folder, 1, items)
        except SourceError:
            raise
        except Exception as exc:  # The phone was unplugged or locked mid-listing.
            raise SourceError(f"listing the iPhone failed: {exc}") from exc
        return items

    async def download(self, item: MediaItem, dest: Path, on_bytes: Callable[[int], None]) -> int:
        size = item.size or 0
        offset = dest.stat().st_size if dest.exists() else 0
        if offset > size:
            dest.unlink()
            offset = 0
        if offset == size:
            return size
        try:
            handle = await self.afc.fopen(item.path, "r")
            try:
                if offset:
                    await self.afc.fseek(handle, offset)
                with open(dest, "ab" if offset else "wb") as fh:
                    while chunk := await self.afc.fread(handle, CHUNK):
                        fh.write(chunk)
                        on_bytes(len(chunk))
            finally:
                await self.afc.fclose(handle)
        except Exception as exc:
            raise SourceError(f"reading {item.path} failed: {exc}") from exc
        return size

    async def delete(self, item: MediaItem) -> None:
        # Never reached through the engine (the provider cannot delete); refused here too, on purpose.
        raise SourceError(DELETE_REFUSED)

    async def thumbnail(self, item: MediaItem) -> bytes:
        if item.name.rsplit(".", 1)[-1].lower() not in ("jpg", "jpeg"):
            raise SourceError("no preview on the phone; decoded from the copy instead")
        try:
            handle = await self.afc.fopen(item.path, "r")
            try:
                head = await self.afc.fread(handle, EXIF_SCAN)
            finally:
                await self.afc.fclose(handle)
            return exif_thumbnail(head)
        except ThumbnailError as exc:
            raise SourceError(str(exc)) from exc
        except Exception as exc:
            raise SourceError(f"no thumbnail: {exc}") from exc
