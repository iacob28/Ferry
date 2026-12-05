"""Phones on USB (iPhone, Android): what they share, from detection to adoption and sessions.

A phone plugged in to charge must not be offloaded by surprise, so a new phone waits to be
adopted (unless "adopt automatically" is on), like a new USB drive. Each kind finds its phones
(`scan`) and opens one as a MediaSource (`open`); the rest lives here.
"""

from __future__ import annotations

import asyncio
from abc import abstractmethod
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from ..core.engine import DeviceInfo
from ..core.media import MediaSource
from ..core.session import Flow, Session
from ..core.settings import Device, Settings
from .base import Provider

POLL_SECONDS = 3
# Phone states. Only "ready" ones can sync; the others say what the user has to do on the phone.
#   checking: just plugged in; trust: tap "Trust" (iPhone); locked: unlock it; denied: "Don't Trust" was tapped;
#   unauthorized: allow USB debugging (Android); charging: switch USB to "File transfer" (Android);
#   unavailable: the host lacks what this phone needs (usbmuxd, adb, jmtpfs); error: see `error`.
READY = "ready"


class PhoneOptions(BaseModel):
    auto: bool = True  # sync an adopted phone as soon as it is plugged in
    # Sync phones nobody adopted yet. Off: a visitor's phone plugged in to charge stays untouched.
    auto_adopt: bool = False
    # Folders scanned for media, relative to the phone's shared storage.
    folders: list[str] = Field(default_factory=lambda: ["DCIM"])
    extensions: list[str] = Field(default_factory=list)


@dataclass
class Phone:
    id: str  # "iphone:<UDID>" / "android:<USB serial>": device id, store id and session id
    serial: str
    model: str
    name: str = ""  # the phone's own name ("Iacob's iPhone"), when it tells
    state: str = "checking"
    error: str = ""
    # How it is reached: "afc" (iPhone), "adb" or "mtp" (Android).
    transport: str = ""
    # Outcome of the last sync while plugged in: "" | "done" | "error" (with last_error).
    last: str = ""
    last_error: str = ""
    extra: dict = field(default_factory=dict)

    def public(self) -> dict:
        return {"id": self.id, "serial": self.serial, "model": self.model, "name": self.name, "state": self.state,
                "error": self.error, "transport": self.transport, "last": self.last, "last_error": self.last_error}


class PhoneProvider(Provider):
    options_model = PhoneOptions
    # {provider} in destination paths: "iPhone/2026/..." rather than the UI label.
    folder_label: str = ""

    def __init__(self, service):
        super().__init__(service)
        self.phones: dict[str, Phone] = {}
        self._handled: set[str] = set()
        self._manual: set[str] = set()

    # --- what each kind provides ------------------------------------------

    @abstractmethod
    async def scan(self, known: dict[str, Phone], settings: Settings) -> list[Phone]:
        """The phones plugged in now, with their state; `known` holds the previous pass's objects."""

    @abstractmethod
    def open(self, phone: Phone, settings: Settings, deleting: bool) -> AbstractAsyncContextManager[MediaSource]:
        """Opens the phone's media for one sync."""

    def wants_pairing(self, phone: Phone, settings: Settings) -> bool:
        """Whether to ask the phone for trust now: only for phones the user adopted or asked to sync."""
        return phone.id in self._manual or self.device_for(settings, phone) is not None or self.options(settings).auto_adopt

    # --- state -------------------------------------------------------------

    def describe(self) -> dict:
        return {**super().describe(), "folder_label": self.folder_label or self.label, "phones": True}

    def snapshot(self) -> dict:
        settings = self.service.settings
        phones = []
        for p in self.phones.values():
            device = self.device_for(settings, p)
            phones.append({**p.public(), "device": device.id if device else None, "adopt": device is None,
                           "syncing": p.id in self.service.sessions})
        return {f"{self.kind}_phones": phones}

    def device_for(self, settings: Settings, phone: Phone) -> Device | None:
        return settings.device(phone.id)

    def _device(self, phone: Phone, name: str = "") -> Device:
        return Device(id=phone.id, provider=self.kind, name=name or phone.name or phone.model, config={
            "serial": phone.serial, "model": phone.model, "transport": phone.transport, "icon": self.icon})

    # --- manual control ----------------------------------------------------

    def request_sync(self, mode: str, device: str | None) -> int:
        if mode not in ("usb", "all", self.kind):
            return 0
        settings = self.service.settings
        requested = 0
        for phone in self.phones.values():
            if device is not None and device != phone.id:
                continue
            if phone.id in self.service.sessions:
                continue
            if device is None and self.device_for(settings, phone) is None:
                continue  # "Sync all" leaves phones nobody adopted alone; syncing one by id adopts it.
            # Not ready yet (waiting for Trust, say): the request stands until it is.
            self._handled.discard(phone.id)
            self._manual.add(phone.id)
            requested += 1
        return requested

    async def new_device(self, name: str, config: dict) -> Device:
        phone = self.phones.get(config.get("phone", ""))
        if phone is None:
            raise ValueError("that phone is not connected; plug it in first")
        # Adopting opens its settings; it syncs when the user presses Sync (or on the next plug-in).
        self._handled.add(phone.id)
        return self._device(phone, name)

    # --- watcher -----------------------------------------------------------

    async def watch(self) -> None:
        while True:
            try:
                await self._poll()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.service.log("error", f"{self.label} watcher: {exc}")
            await asyncio.sleep(POLL_SECONDS)

    async def _poll(self) -> None:
        service = self.service
        settings = service.settings
        opts = self.options(settings)
        found = {p.id: p for p in await self.scan(dict(self.phones), settings)}
        changed = False
        for pid in [p for p in self.phones if p not in found]:
            phone = self.phones.pop(pid)
            self._handled.discard(pid)
            self._manual.discard(pid)
            service.log("info", f"{phone.name or phone.model} disconnected")
            changed = True
        for pid, phone in found.items():
            before = self.phones.get(pid)
            if before is None or before.state != phone.state:
                changed = True
                self._log_state(phone, settings)
            self.phones[pid] = phone
        auto = self.auto_sync(settings) and opts.auto
        for phone in self.phones.values():
            if phone.state != READY or phone.id in self._handled or phone.id in service.sessions:
                continue
            if not service.has_capacity(settings):
                break
            device = self.device_for(settings, phone)
            manual = phone.id in self._manual
            if device is None and (manual or (auto and opts.auto_adopt)):
                device = self._device(phone)
                service.settings_store.update(lambda s, d=device: s.devices.append(d) if not s.device(d.id) else None)
                service.log("info", f"{device.name} added as a device")
            if device is None or not (manual or (auto and device.enabled)):
                continue
            self._handled.add(phone.id)
            self._manual.discard(phone.id)
            service.start_session(Session(phone.id, "usb", phone.serial, device.name or phone.model,
                                          provider=self.kind, device=device.id), self._offload(phone))
            changed = True
        if changed:
            service.publish_status()

    def _log_state(self, phone: Phone, settings: Settings) -> None:
        who = phone.name or phone.model
        if phone.state == READY:
            adopt = self.device_for(settings, phone) is None
            self.service.log("info", f"{who} connected over USB ({phone.transport})"
                             + ("; adopt it in Devices to sync it" if adopt else ""))
        elif phone.state == "error":
            self.service.log("error", f"{who}: {phone.error}")
        elif phone.error:
            self.service.log("warning", f"{who}: {phone.error}")

    def _offload(self, phone: Phone) -> Flow:
        async def flow(session: Session):
            service = self.service
            settings = service.settings
            device = settings.device(session.device)
            deleting = self.can_delete and settings.effective(self.kind, session.device).delete_after_sync
            service.identify(session, phone.serial[:12], phone.model)
            session.camera = (device.name if device else "") or phone.name or phone.model
            # The model recorded at adoption: ADB and MTP name some phones differently.
            model = (device.config.get("model") if device else "") or phone.model
            info = DeviceInfo(self.kind, self.folder_label or self.label, phone.id, model, device.name if device else "")
            try:
                async with self.open(phone, settings, deleting) as source:
                    result = await service.engine(service.settings, session).run(source, info)
                phone.last, phone.last_error = "done", ""
                return session.camera, result
            except BaseException as exc:
                phone.last = "error"
                phone.last_error = "" if isinstance(exc, asyncio.CancelledError) else str(exc)
                raise

        return flow
