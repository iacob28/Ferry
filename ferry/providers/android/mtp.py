"""Android phones in File transfer (MTP) mode, mounted with jmtpfs and read like a USB drive.

Deleting through MTP goes through Android's own media provider, so the Gallery forgets the
file straight away: no rescan is needed on this path.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from ... import netutil
from ..usbstorage.source import FolderSource
from .usb import UsbDevice


def available() -> bool:
    return shutil.which("jmtpfs") is not None


async def mount(device: UsbDevice, target: Path, writable: bool) -> None:
    target.mkdir(parents=True, exist_ok=True)
    if os.path.ismount(target):
        return
    # jmtpfs <mountpoint> -device=<bus>,<dev> [-o ro], as its usage line has it.
    args = ["jmtpfs", str(target), f"-device={device.busnum},{device.devnum}"]
    if not writable:
        args += ["-o", "ro"]
    await netutil.run(*args, timeout=60)


async def unmount(target: Path) -> None:
    if os.path.ismount(target):
        tool = "fusermount" if shutil.which("fusermount") else "umount"
        await netutil.run(tool, *(["-u"] if tool == "fusermount" else []), str(target), check=False, timeout=30)
    try:
        target.rmdir()
    except OSError:
        pass


class MtpSource(FolderSource):
    """The folders to sync inside each storage the phone offers ("Internal shared storage", an SD card)."""

    def __init__(self, root: Path, folders: tuple[str, ...], extensions: tuple[str, ...]):
        super().__init__(root, "mtp", extensions)
        self.folders = folders

    def media_dirs(self) -> list[Path]:
        storages = sorted(p for p in self.root.iterdir() if p.is_dir())
        return [s / f.strip("/") for s in storages for f in self.folders]

    async def list_media(self):
        items = []
        for folder in await asyncio.to_thread(self.media_dirs):
            if await asyncio.to_thread(folder.is_dir):
                self.media_dir = folder
                items.extend(await asyncio.to_thread(self._scan))
        return items
