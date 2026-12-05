"""Android phones on the USB bus, from sysfs: with ADB, in File transfer (MTP) mode, or charging only."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

SYS_USB = Path("/sys/bus/usb/devices")
# Reached by other providers (or not phones at all): Apple (iphone), GoPro (gopro).
NOT_ANDROID = {"05ac", "2672"}
# Phone makers, to recognise a phone left in "charging only" mode (it then offers no interface at all).
ANDROID_VENDORS = {
    "18d1",  # Google
    "04e8",  # Samsung
    "22b8",  # Motorola
    "2717",  # Xiaomi
    "12d1",  # Huawei
    "2a70",  # OnePlus
    "22d9",  # OPPO / realme
    "2d95",  # vivo
    "0bb4",  # HTC
    "1004",  # LG
    "0fce",  # Sony
    "19d2",  # ZTE
    "0b05",  # ASUS
    "17ef",  # Lenovo
    "2ae5",  # Fairphone
    "2a45",  # Meizu
    "1949",  # Amazon
    "29a9",  # Nothing
    "0e8d",  # MediaTek reference phones
}
ADB_INTERFACE = ("ff", "42", "01")
MASS_STORAGE = "08"


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


@dataclass(frozen=True)
class UsbDevice:
    path: str  # sysfs name, e.g. "1-1.2"
    vendor: str
    product_id: str
    serial: str
    manufacturer: str
    product: str
    busnum: int
    devnum: int
    # (class, subclass, protocol, name) per interface of the active configuration
    interfaces: tuple[tuple[str, str, str, str], ...] = ()

    @property
    def adb(self) -> bool:
        return any(i[:3] == ADB_INTERFACE for i in self.interfaces)

    @property
    def mtp(self) -> bool:
        return any("MTP" in i[3].upper() for i in self.interfaces)

    @property
    def phone(self) -> bool:
        if self.vendor in NOT_ANDROID:
            return False
        if self.adb or self.mtp:
            return True
        # A known maker with nothing to offer: a phone charging (but not its USB sticks or SSDs).
        return self.vendor in ANDROID_VENDORS and not any(i[0] == MASS_STORAGE for i in self.interfaces)

    @property
    def id(self) -> str:
        return self.serial or f"usb-{self.path}"


def usb_devices(root: Path = SYS_USB) -> list[UsbDevice]:
    found = []
    if not root.is_dir():
        return found
    for dev in sorted(root.iterdir()):
        if ":" in dev.name or not (dev / "idVendor").exists():
            continue  # interfaces ("1-1:1.0") and root hubs without ids
        interfaces = []
        for iface in sorted(dev.glob(f"{dev.name}:*")):
            interfaces.append((_read(iface / "bInterfaceClass").lower(), _read(iface / "bInterfaceSubClass").lower(),
                               _read(iface / "bInterfaceProtocol").lower(), _read(iface / "interface")))
        try:
            busnum, devnum = int(_read(dev / "busnum") or 0), int(_read(dev / "devnum") or 0)
        except ValueError:
            busnum = devnum = 0
        found.append(UsbDevice(dev.name, _read(dev / "idVendor").lower(), _read(dev / "idProduct").lower(),
                               _read(dev / "serial"), _read(dev / "manufacturer"), _read(dev / "product"),
                               busnum, devnum, tuple(interfaces)))
    return [d for d in found if d.phone]
