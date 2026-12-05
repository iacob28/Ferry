"""Android phones on USB: over ADB when USB debugging is allowed, otherwise in File transfer (MTP) mode."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

from pydantic import Field

from ...core.media import MediaSource
from ...core.settings import Settings
from ..phone import READY, Phone, PhoneOptions, PhoneProvider
from . import mtp
from .adb import Adb, AdbError
from .source import AdbSource
from .usb import usb_devices

ANDROID_EXTENSIONS = ("jpg", "jpeg", "heic", "heif", "png", "dng", "webp", "mp4", "mov", "3gp")
# USB product strings that name the platform rather than the phone.
GENERIC_PRODUCTS = {"", "android", "mtp", "samsung_android", "android phone"}


class AndroidOptions(PhoneOptions):
    extensions: list[str] = Field(default_factory=lambda: list(ANDROID_EXTENSIONS))
    # Prefer ADB when the phone allows USB debugging: faster, resumable, and its deletes can be rescanned.
    use_adb: bool = True


def _model(product: str, adb_model: str, manufacturer: str) -> str:
    model = adb_model or ("" if product.lower() in GENERIC_PRODUCTS else product.replace("_", " "))
    if not model:
        return f"{manufacturer.title()} Android phone".strip() if manufacturer else "Android phone"
    if manufacturer and manufacturer.lower() not in model.lower() and not adb_model:
        return f"{manufacturer} {model}"
    return model


class AndroidProvider(PhoneProvider):
    kind = "android"
    label = "Android phones"
    folder_label = "Android"
    icon = "ph-device-mobile"
    options_model = AndroidOptions
    notes = ("note_android_modes", "note_android_adb", "note_android_delete", "note_android_host")

    def __init__(self, service):
        super().__init__(service)
        self.adb = Adb(service.data_dir / "android")
        self.mount_root = service.run_dir / "mtp"
        self.tools = {"adb": self.adb.available, "mtp": mtp.available()}

    def snapshot(self) -> dict:
        return {**super().snapshot(), "android_tools": self.tools}

    async def scan(self, known: dict[str, Phone], settings: Settings) -> list[Phone]:
        opts = self.options(settings)
        adb_devices = {}
        if opts.use_adb and self.adb.available:
            try:
                adb_devices = await self.adb.devices()
            except AdbError as exc:
                self.service.log("warning", f"adb: {exc}")
        phones = []
        seen_serials = set()
        for dev in await asyncio.to_thread(usb_devices):
            seen_serials.add(dev.serial)
            pid = f"{self.kind}:{dev.id}"
            phone = known.get(pid) or Phone(pid, dev.id, "Android phone")
            phones.append(phone)
            phone.extra["usb"] = dev
            if pid in self.service.sessions:
                continue  # Keep the transport a running sync uses.
            a = adb_devices.get(dev.serial)
            phone.model = _model(dev.product, a.model if a else "", dev.manufacturer)
            if a is not None and a.state == "device":
                phone.transport, phone.state, phone.error = "adb", READY, ""
            elif dev.mtp and self.tools["mtp"]:
                phone.transport, phone.state = "mtp", READY
                phone.error = ("USB debugging is not allowed on the phone; using File transfer"
                               if a is not None and a.state == "unauthorized" else "")
            elif dev.mtp:
                phone.transport, phone.state, phone.error = "mtp", "unavailable", "jmtpfs is not installed on the server"
            elif a is not None and a.state == "unauthorized":
                phone.transport, phone.state, phone.error = "adb", "unauthorized", "allow USB debugging on the phone"
            else:
                phone.transport, phone.state = "", "charging"
                phone.error = "on the phone, set USB to File transfer"
        # Phones adb sees but sysfs does not (a host without /sys, such as a Mac in development).
        for serial, a in adb_devices.items():
            if serial in seen_serials:
                continue
            pid = f"{self.kind}:{serial}"
            phone = known.get(pid) or Phone(pid, serial, a.model or "Android phone")
            phones.append(phone)
            if pid not in self.service.sessions:
                phone.model = a.model or phone.model
                phone.transport = "adb"
                phone.state, phone.error = ((READY, "") if a.state == "device"
                                            else ("unauthorized", "allow USB debugging on the phone"))
        return phones

    @asynccontextmanager
    async def open(self, phone: Phone, settings: Settings, deleting: bool) -> AsyncIterator[MediaSource]:
        opts = self.options(settings)
        folders, extensions = tuple(opts.folders), tuple(opts.extensions)
        who = phone.name or phone.model
        if phone.transport == "adb":
            try:
                root = (await self.adb.shell(phone.serial, "readlink -f /sdcard", timeout=20)).strip()
            except AdbError as exc:
                raise RuntimeError(f"the phone does not answer over ADB: {exc}") from exc
            source = AdbSource(self.adb, phone.serial, root or "/sdcard", folders, extensions)
            try:
                yield source
            finally:
                if source.deleted:
                    if source.rescanned == source.deleted:
                        self.service.log("info", f"{who}: Android was asked to rescan the {source.deleted} deleted "
                                                 "file(s), so the Gallery no longer lists them")
                    else:
                        self.service.log("warning", f"{who}: the media scan failed for {source.deleted - source.rescanned} "
                                                    "deleted file(s); the Gallery may list them until the phone restarts")
            return
        device = phone.extra.get("usb")
        if device is None:
            raise RuntimeError("the phone is no longer on USB")
        target = self.mount_root / phone.id.replace(":", "_").replace("/", "_")
        await mtp.mount(device, target, writable=deleting)
        try:
            yield mtp.MtpSource(target, folders, extensions)
        finally:
            await asyncio.shield(mtp.unmount(target))
