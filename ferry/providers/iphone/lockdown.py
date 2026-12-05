"""The parts of pymobiledevice3 Ferry uses: list iPhones on usbmuxd, pair, open AFC.

Kept behind this module so the rest of the provider (and its tests) never import the library.
pymobiledevice3 is the optional "iphone" extra, included in the Docker image.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator

try:
    from pymobiledevice3 import usbmux
    from pymobiledevice3.exceptions import (ConnectionFailedToUsbmuxdError, NotTrustedError, PairingDialogResponsePendingError,
                                            PasswordRequiredError, UserDeniedPairingError)
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.afc import AfcService

    AVAILABLE = True
except ImportError:  # pragma: no cover - depends on the install
    AVAILABLE = False

USBMUXD_SOCKET = Path("/var/run/usbmuxd")
# How long one attempt waits for "Trust This Computer?"; the watcher asks again on its next pass.
PAIR_TIMEOUT = 3


class MuxUnavailable(Exception):
    """usbmuxd is not running (or pymobiledevice3 is not installed)."""


class TrustPending(Exception):
    """The phone shows "Trust This Computer?" and nobody answered yet."""


class Locked(Exception):
    """The phone must be unlocked (to pair, or after a restart)."""


class Denied(Exception):
    """"Don't Trust" was tapped; unplug and plug in again to be asked again."""


@dataclass
class PhoneInfo:
    udid: str
    model: str  # "iPhone 15 Pro", or the product type ("iPhone16,1") when the table lacks it
    name: str  # "Iacob's iPhone"; empty until paired
    ios: str
    paired: bool


async def list_udids() -> list[str]:
    """UDIDs of the iPhones and iPads usbmuxd sees on USB (Wi-Fi sync entries are left out)."""
    if not AVAILABLE:
        raise MuxUnavailable("iPhone support is not installed (pip install 'ferry-offload[iphone]')")
    try:
        devices = await usbmux.list_devices()
    except (ConnectionFailedToUsbmuxdError, OSError) as exc:
        raise MuxUnavailable(f"usbmuxd is not running: {exc}") from exc
    return sorted({d.serial for d in devices if d.is_usb})


@asynccontextmanager
async def lockdown(udid: str, records: Path, pair: bool) -> AsyncIterator[object]:
    """A lockdown session; with pair, asks for trust if the phone does not trust this server yet."""
    try:
        client = await create_using_usbmux(serial=udid, autopair=pair, pair_timeout=PAIR_TIMEOUT,
                                           pairing_records_cache_folder=records)
    except PairingDialogResponsePendingError as exc:
        raise TrustPending("unlock the iPhone and tap Trust") from exc
    except PasswordRequiredError as exc:
        raise Locked("unlock the iPhone") from exc
    except (UserDeniedPairingError, NotTrustedError) as exc:
        raise Denied("Don't Trust was tapped; unplug the iPhone and plug it in again") from exc
    try:
        yield client
    finally:
        await client.close()


def info(client) -> PhoneInfo:
    values = client.all_values
    return PhoneInfo(udid=values.get("UniqueDeviceID") or client.identifier,
                     model=client.display_name or values.get("ProductType") or "iPhone",
                     name=values.get("DeviceName") or "", ios=values.get("ProductVersion") or "",
                     paired=bool(client.paired))


@asynccontextmanager
async def afc(client) -> AsyncIterator[object]:
    """The phone's media folder (/var/mobile/Media: DCIM and friends) over AFC."""
    try:
        async with AfcService(client) as service:
            yield service
    except PasswordRequiredError as exc:
        raise Locked("unlock the iPhone (once after each restart)") from exc
