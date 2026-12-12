"""iPhones and iPads on USB, through usbmuxd and AFC (the same access the Photos import of a PC gets).

Read only: AFC can remove a file from DCIM, but the Photos library would keep an entry for it
(an empty thumbnail, a broken iCloud upload), so this provider never deletes.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

from pydantic import Field

from ...core.settings import Settings
from ..phone import READY, Phone, PhoneOptions, PhoneProvider
from . import lockdown
from .source import AfcSource

IPHONE_EXTENSIONS = ("heic", "jpg", "jpeg", "png", "dng", "mov", "mp4")
# Between two attempts at a phone that is not ready (each attempt may show the Trust prompt).
RETRY_SECONDS = 5
# Phones in these states are not asked again until they are unplugged.
STICKY = {READY, "denied"}

GENERIC_NAMES = {"iphone", "ipad", "ipod"}

class IphoneOptions(PhoneOptions):
    extensions: list[str] = Field(default_factory=lambda: list(IPHONE_EXTENSIONS))
    # Start Ferry's own usbmuxd when none is running (in Docker: unless the host's socket is mounted).
    start_usbmuxd: bool = True


class IphoneProvider(PhoneProvider):
    kind = "iphone"
    label = "iPhone & iPad"
    folder_label = "iPhone"
    icon = "ph-device-mobile-camera"
    options_model = IphoneOptions
    can_delete = False
    notes = ("note_iphone_trust", "note_iphone_icloud", "note_iphone_delete", "note_iphone_formats")

    def __init__(self, service):
        super().__init__(service)
        self.records = service.data_dir / "lockdown"
        # Why no iPhone can be seen at all (usbmuxd missing, ...), for the Devices page.
        self.unavailable = ""
        self._usbmuxd: asyncio.subprocess.Process | None = None

    def snapshot(self) -> dict:
        return {**super().snapshot(), "iphone_unavailable": self.unavailable}

    async def watch(self) -> None:
        try:
            await super().watch()
        finally:
            if self._usbmuxd is not None and self._usbmuxd.returncode is None:
                self._usbmuxd.terminate()

    async def _ensure_usbmuxd(self, opts: IphoneOptions) -> None:
        if not opts.start_usbmuxd or sys.platform != "linux" or lockdown.USBMUXD_SOCKET.exists():
            return
        if self._usbmuxd is not None and self._usbmuxd.returncode is None:
            return
        binary = shutil.which("usbmuxd")
        if binary is None:
            return
        self._usbmuxd = await asyncio.create_subprocess_exec(binary, "--foreground", stdout=asyncio.subprocess.DEVNULL,
                                                             stderr=asyncio.subprocess.DEVNULL)
        self.service.log("info", "started usbmuxd for iPhone access")
        for _ in range(20):  # It needs a moment to create its socket.
            if lockdown.USBMUXD_SOCKET.exists():
                break
            await asyncio.sleep(0.25)

    async def scan(self, known: dict[str, Phone], settings: Settings) -> list[Phone]:
        await self._ensure_usbmuxd(self.options(settings))
        try:
            udids = await lockdown.list_udids()
        except lockdown.MuxUnavailable as exc:
            self.unavailable = str(exc)
            return []
        self.unavailable = ""
        phones = []
        now = time.monotonic()
        for udid in udids:
            pid = f"{self.kind}:{udid}"
            phone = known.get(pid) or Phone(pid, udid, "iPhone", transport="afc")
            phones.append(phone)
            if phone.state in STICKY or pid in self.service.sessions or now < phone.extra.get("retry", 0):
                continue
            phone.extra["retry"] = now + RETRY_SECONDS
            await self._probe(phone, settings)
        return phones

    async def _probe(self, phone: Phone, settings: Settings) -> None:
        pair = self.wants_pairing(phone, settings)
        try:
            async with lockdown.lockdown(phone.serial, self.records, pair) as client:
                found = lockdown.info(client)
        except lockdown.TrustPending as exc:
            phone.state, phone.error = "trust", str(exc)
        except lockdown.Locked as exc:
            phone.state, phone.error = "locked", str(exc)
        except lockdown.Denied as exc:
            phone.state, phone.error = "denied", str(exc)
        except Exception as exc:
            phone.state, phone.error = "error", f"cannot talk to the iPhone: {exc}"
        else:
            phone.model = found.model
            # "iPhone" is iOS's default name (and what it reports before trust): the model says more.
            if found.name and found.name.lower() not in GENERIC_NAMES:
                phone.name = found.name
            # Not paired and not adopted: shown with Adopt, and only then asked for trust.
            phone.state, phone.error = (READY, "") if found.paired else ("unpaired", "")

    @asynccontextmanager
    async def open(self, phone: Phone, settings: Settings, deleting: bool) -> AsyncIterator[AfcSource]:
        opts = self.options(settings)
        async with lockdown.lockdown(phone.serial, self.records, pair=False) as client:
            async with lockdown.afc(client) as afc:
                yield AfcSource(afc, tuple(opts.folders), tuple(opts.extensions))
