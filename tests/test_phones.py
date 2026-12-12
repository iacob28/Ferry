import shlex
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest

from ferry.core.media import MediaItem, SourceError
from ferry.core.service import SyncService
from ferry.core.session import Session
from ferry.core.settings import Device, Settings, SettingsStore
from ferry.core.store import Store
from ferry.providers.android import AndroidProvider
from ferry.providers.android import provider as android_provider
from ferry.providers.android.adb import Adb, AdbDevice, parse_devices
from ferry.providers.android.mtp import MtpSource
from ferry.providers.android.source import AdbSource, parse_listing
from ferry.providers.android.usb import usb_devices
from ferry.providers.iphone import IphoneProvider
from ferry.providers.iphone import lockdown
from ferry.providers.iphone import provider as iphone_provider
from ferry.providers.iphone.source import AfcSource
from ferry.providers.phone import READY, Phone, PhoneProvider

PXL = "PXL_20261020_143012123.jpg"  # 2026-10-20 14:30:12 wall clock
PXL_TIME = 1792506612
ROOT = "/storage/emulated/0"


def make_service(tmp_path, providers, delete=False):
    store = SettingsStore(tmp_path / "settings.json")
    store.save(Settings.model_validate({
        "destinations": [{"id": "nas", "type": "local", "path": str(tmp_path / "nas")}],
        "defaults": {"destination": "nas", "path": "{provider}", "folder_template": "{year}", "delete_after_sync": delete},
    }))
    return SyncService(store, Store(tmp_path / "state.db"), tmp_path, providers=providers)


def adopt(service, phone_id, kind, **sync):
    service.settings_store.update(lambda s: s.devices.append(Device(id=phone_id, provider=kind, name="Mine",
                                                                    config={"model": "Model X"}, sync=sync)))


# --- delete policy -----------------------------------------------------------------


def test_iphone_never_deletes_whatever_the_rules_say(tmp_path):
    service = make_service(tmp_path, [IphoneProvider, AndroidProvider], delete=True)
    adopt(service, "iphone:U1", "iphone", delete_after_sync=True)
    settings = service.settings
    iphone = service.engine(settings, Session("iphone:U1", "usb", "U1", "Mine", provider="iphone", device="iphone:U1"))
    android = service.engine(settings, Session("android:S1", "usb", "S1", "Pixel", provider="android"))
    assert iphone.policy.delete_after_sync is False
    assert android.policy.delete_after_sync is True
    described = {p["kind"]: p for p in service.snapshot()["providers"]}
    assert described["iphone"]["can_delete"] is False and "note_iphone_delete" in described["iphone"]["notes"]
    assert described["android"]["can_delete"] is True


def test_delete_after_sync_is_off_by_default():
    assert Settings().defaults.delete_after_sync is False
    assert Settings().effective("android").delete_after_sync is False


# --- shared phone flow ---------------------------------------------------------------


class FakeSource:
    def __init__(self, files):
        self.files = files
        self.deleted = []

    async def list_media(self):
        return [MediaItem(f"DCIM/{n}", n, PXL_TIME, len(d)) for n, d in self.files.items()]

    async def download(self, item, dest, on_bytes):
        dest.write_bytes(self.files[item.name])
        on_bytes(len(self.files[item.name]))
        return len(self.files[item.name])

    async def delete(self, item):
        self.deleted.append(item.path)

    async def thumbnail(self, item):
        raise SourceError("none")


class FakePhones(PhoneProvider):
    kind = "fakephone"
    label = "Fake phones"
    folder_label = "Fake"

    def __init__(self, service):
        super().__init__(service)
        self.present: list[Phone] = []
        self.source = FakeSource({"IMG_1.JPG": b"x" * 10})
        self.opened = []

    async def scan(self, known, settings):
        return [known.get(p.id, p) for p in self.present]

    @asynccontextmanager
    async def open(self, phone, settings, deleting):
        self.opened.append(deleting)
        yield self.source


async def run_sessions(service):
    for session in list(service.sessions.values()):
        await session.task


async def test_new_phone_waits_for_adoption_then_syncs(tmp_path):
    service = make_service(tmp_path, [FakePhones])
    fake = service.provider("fakephone")
    fake.present = [Phone("fakephone:P1", "P1", "Model X", state=READY, transport="adb")]
    await fake._poll()
    assert not service.sessions  # plugged in to charge: left alone
    assert fake.snapshot()["fakephone_phones"][0]["adopt"] is True
    assert service.request_sync("all", None).startswith("nothing to sync")  # "Sync all" skips it too

    assert fake.request_sync("usb", "fakephone:P1") == 1  # "Adopt and sync"
    await fake._poll()
    await run_sessions(service)
    assert service.settings.device("fakephone:P1").provider == "fakephone"
    assert (tmp_path / "nas" / "Fake" / "2026" / "IMG_1.JPG").read_bytes() == b"x" * 10
    assert fake.opened == [False] and fake.source.deleted == []
    assert fake.phones["fakephone:P1"].last == "done"

    # Still plugged in: not synced again until unplugged or asked.
    await fake._poll()
    assert not service.sessions
    fake.present = []
    await fake._poll()
    assert fake.phones == {}


async def test_adopted_phone_syncs_on_plug_in_and_deletes_when_asked(tmp_path):
    service = make_service(tmp_path, [FakePhones])
    adopt(service, "fakephone:P1", "fakephone", delete_after_sync=True)
    fake = service.provider("fakephone")
    fake.present = [Phone("fakephone:P1", "P1", "Model X", state="charging")]
    await fake._poll()
    assert not service.sessions  # not reachable yet
    fake.present[0].state = READY
    await fake._poll()
    await run_sessions(service)
    assert fake.opened == [True]
    assert fake.source.deleted == ["DCIM/IMG_1.JPG"]


# --- iPhone ------------------------------------------------------------------------------


class FakeLockdown:
    """Stands in for pymobiledevice3: a phone that trusts this server once `trusted` is set."""

    def __init__(self):
        self.udids = ["U1"]
        self.trusted = False
        self.prompt = None  # "pending" | "locked" | "denied" while asking for trust
        self.pair_calls = []
        self.device_name = None  # what iOS reports as DeviceName; None: a renamed phone once trusted

    async def list_udids(self):
        return self.udids

    @asynccontextmanager
    async def lockdown(self, udid, records, pair):
        self.pair_calls.append(pair)
        if pair and not self.trusted:
            error, message = {"pending": (lockdown.TrustPending, "unlock the iPhone and tap Trust"),
                              "locked": (lockdown.Locked, "unlock the iPhone"),
                              "denied": (lockdown.Denied, "Don't Trust was tapped")}[self.prompt]
            raise error(message)
        yield self

    def info(self, client):
        name = self.device_name if self.device_name is not None else "Iacob's iPhone" if self.trusted else ""
        return lockdown.PhoneInfo("U1", "iPhone 15 Pro", name, "18.1", self.trusted)


@pytest.fixture
def fake_lockdown(monkeypatch):
    fake = FakeLockdown()
    for name in ("list_udids", "lockdown", "info"):
        monkeypatch.setattr(lockdown, name, getattr(fake, name))
    monkeypatch.setattr(iphone_provider, "RETRY_SECONDS", 0)
    return fake


async def test_iphone_is_asked_for_trust_only_once_adopted(tmp_path, fake_lockdown):
    service = make_service(tmp_path, [IphoneProvider])
    iphone = service.provider("iphone")
    settings = service.settings
    [phone] = await iphone.scan({}, settings)
    assert (phone.id, phone.model, phone.state) == ("iphone:U1", "iPhone 15 Pro", "unpaired")
    assert fake_lockdown.pair_calls == [False]  # no Trust prompt for a phone nobody adopted

    adopt(service, "iphone:U1", "iphone")
    fake_lockdown.prompt = "pending"
    [phone] = await iphone.scan({phone.id: phone}, service.settings)
    assert phone.state == "trust" and "Trust" in phone.error
    fake_lockdown.prompt = "locked"
    [phone] = await iphone.scan({phone.id: phone}, service.settings)
    assert phone.state == "locked"
    fake_lockdown.trusted = True
    [phone] = await iphone.scan({phone.id: phone}, service.settings)
    assert (phone.state, phone.name) == (READY, "Iacob's iPhone")
    calls = len(fake_lockdown.pair_calls)
    await iphone.scan({phone.id: phone}, service.settings)
    assert len(fake_lockdown.pair_calls) == calls  # ready phones are not probed again


async def test_iphone_with_the_default_name_is_named_after_its_model(tmp_path, fake_lockdown):
    # iOS calls every phone "iPhone" until renamed (and before Trust): the NAS folder would read iPhone/iPhone.
    service = make_service(tmp_path, [IphoneProvider])
    iphone = service.provider("iphone")
    fake_lockdown.trusted, fake_lockdown.device_name = True, "iPhone"
    [phone] = await iphone.scan({}, service.settings)
    assert phone.name == ""
    iphone.phones[phone.id] = phone  # as the watcher keeps it
    device = await iphone.new_device("", {"phone": phone.id})
    assert device.name == "iPhone 15 Pro"


async def test_iphone_denied_stays_until_unplugged(tmp_path, fake_lockdown):
    service = make_service(tmp_path, [IphoneProvider])
    adopt(service, "iphone:U1", "iphone")
    iphone = service.provider("iphone")
    fake_lockdown.prompt = "denied"
    [phone] = await iphone.scan({}, service.settings)
    assert phone.state == "denied"
    fake_lockdown.trusted = True
    [phone] = await iphone.scan({phone.id: phone}, service.settings)
    assert phone.state == "denied"
    fake_lockdown.udids = []
    assert await iphone.scan({phone.id: phone}, service.settings) == []


async def test_iphone_without_usbmuxd_says_why(tmp_path, monkeypatch):
    async def missing():
        raise lockdown.MuxUnavailable("usbmuxd is not running")

    monkeypatch.setattr(lockdown, "list_udids", missing)
    service = make_service(tmp_path, [IphoneProvider])
    iphone = service.provider("iphone")
    await iphone._poll()
    assert iphone.snapshot()["iphone_unavailable"] == "usbmuxd is not running"


class FakeAfc:
    """An AFC service over a dict of files (paths relative to /var/mobile/Media)."""

    def __init__(self, files):
        self.files = files  # path -> (bytes, birth epoch)
        self.handles = {}

    def _dirs(self):
        dirs = set()
        for path in self.files:
            parts = path.split("/")
            dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))
        return dirs

    async def exists(self, path):
        return path in self.files or path in self._dirs()

    async def listdir(self, path):
        names = {p[len(path) + 1:].split("/")[0] for p in [*self.files, *self._dirs()] if p.startswith(path + "/")}
        return [".", "..", *sorted(names)]

    async def stat(self, path):
        if path in self._dirs():
            return {"st_ifmt": "S_IFDIR", "st_size": 0}
        data, born = self.files[path]
        when = datetime.fromtimestamp(born, tz=timezone.utc)
        return {"st_ifmt": "S_IFREG", "st_size": len(data), "st_mtime": when, "st_birthtime": when}

    async def fopen(self, path, mode):
        self.handles[len(self.handles) + 1] = [path, 0]
        return len(self.handles)

    async def fseek(self, handle, offset):
        self.handles[handle][1] = offset

    async def fread(self, handle, size):
        path, pos = self.handles[handle]
        chunk = self.files[path][0][pos:pos + size]
        self.handles[handle][1] = pos + len(chunk)
        return chunk

    async def fclose(self, handle):
        self.handles.pop(handle)


def iphone_roll():
    jpeg = b"\xff\xd8\xff\xe1" + b"\xff\xd8thumb\xff\xd9" + b"rest"
    return {
        "DCIM/100APPLE/IMG_0001.HEIC": (b"h" * 30, 1792506612),
        "DCIM/100APPLE/IMG_0001.MOV": (b"m" * 20, 1792506612),  # the Live Photo's video
        "DCIM/100APPLE/IMG_0001.AAE": (b"<plist/>", 1792506612),  # edits: not media
        "DCIM/100APPLE/.hidden.JPG": (b"j", 1792506612),
        "DCIM/101APPLE/IMG_0002.JPG": (jpeg, 1792500000),
        "PhotoData/Photos.sqlite": (b"db", 1792500000),  # outside DCIM: never listed
    }


async def test_afc_source_lists_resumes_and_refuses_to_delete(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    afc = FakeAfc(iphone_roll())
    src = AfcSource(afc, ("DCIM",), iphone_provider.IPHONE_EXTENSIONS)
    items = {i.name: i for i in await src.list_media()}
    assert set(items) == {"IMG_0001.HEIC", "IMG_0001.MOV", "IMG_0002.JPG"}
    heic = items["IMG_0001.HEIC"]
    assert (heic.path, heic.size) == ("DCIM/100APPLE/IMG_0001.HEIC", 30)

    staged = tmp_path / "staged.part"
    staged.write_bytes(b"h" * 12)  # an interrupted copy
    seen = []
    assert await src.download(heic, staged, seen.append) == 30
    assert staged.read_bytes() == b"h" * 30 and sum(seen) == 18
    assert await src.thumbnail(items["IMG_0002.JPG"]) == b"\xff\xd8thumb\xff\xd9"
    with pytest.raises(SourceError, match="never deleted"):
        await src.delete(heic)
    assert "DCIM/100APPLE/IMG_0001.HEIC" in afc.files


async def test_iphone_sync_with_delete_on_keeps_every_photo(tmp_path, fake_lockdown, monkeypatch):
    service = make_service(tmp_path, [IphoneProvider], delete=True)
    adopt(service, "iphone:U1", "iphone", delete_after_sync=True)
    fake_lockdown.trusted = True
    afc = FakeAfc(iphone_roll())

    @asynccontextmanager
    async def fake_afc(client):
        yield afc

    monkeypatch.setattr(lockdown, "afc", fake_afc)
    iphone = service.provider("iphone")
    await iphone._poll()
    await run_sessions(service)
    run = service.store.recent_runs()[0]
    assert (run["status"], run["files"]) == ("ok", 3)
    assert (tmp_path / "nas" / "iPhone" / "2026" / "IMG_0001.HEIC").exists()
    assert len(afc.files) == len(iphone_roll())
    assert any("never deleted from" in e["message"] for e in service.events.history)


# --- Android -----------------------------------------------------------------------------


def sysfs_device(root, name, vendor, product="", serial="", manufacturer="", interfaces=(), bus=1, dev=5):
    d = root / name
    d.mkdir(parents=True)
    for key, value in (("idVendor", vendor), ("idProduct", "4ee1"), ("serial", serial), ("product", product),
                       ("manufacturer", manufacturer), ("busnum", str(bus)), ("devnum", str(dev))):
        (d / key).write_text(value + "\n")
    for n, (cls, sub, proto, label) in enumerate(interfaces):
        i = d / f"{name}:1.{n}"
        i.mkdir()
        for key, value in (("bInterfaceClass", cls), ("bInterfaceSubClass", sub), ("bInterfaceProtocol", proto)):
            (i / key).write_text(value + "\n")
        if label:
            (i / "interface").write_text(label + "\n")
        (root / i.name).symlink_to(i)


def test_usb_devices_finds_phones_in_every_mode(tmp_path):
    sysfs_device(tmp_path, "1-1", "18d1", "Pixel 8", "PIX1", "Google", [("06", "01", "01", "MTP"), ("ff", "42", "01", "ADB Interface")])
    sysfs_device(tmp_path, "1-2", "04e8", "SAMSUNG_Android", "SAM1", "SAMSUNG")  # charging only
    sysfs_device(tmp_path, "1-3", "04e8", "Portable SSD T7", "T7", "Samsung", [("08", "06", "50", "")])
    sysfs_device(tmp_path, "1-4", "05ac", "iPhone", "UDID", "Apple Inc.", [("06", "01", "01", "PTP"), ("ff", "fe", "02", "")])
    sysfs_device(tmp_path, "1-5", "2717", "Redmi", "XI1", "Xiaomi", [("ff", "ff", "00", "MTP")])
    found = {d.serial: d for d in usb_devices(tmp_path)}
    assert set(found) == {"PIX1", "SAM1", "XI1"}
    assert found["PIX1"].adb and found["PIX1"].mtp and (found["PIX1"].busnum, found["PIX1"].devnum) == (1, 5)
    assert not found["SAM1"].mtp and not found["SAM1"].adb
    assert found["XI1"].mtp


def test_parse_adb_devices():
    text = ("List of devices attached\n"
            "PIX1           device usb:1-1 product:husky model:Pixel_8_Pro device:husky transport_id:1\n"
            "SAM1           unauthorized usb:1-2 transport_id:2\n\n")
    assert parse_devices(text) == {"PIX1": AdbDevice("PIX1", "device", "Pixel 8 Pro"),
                                   "SAM1": AdbDevice("SAM1", "unauthorized", "")}


async def test_adb_creates_its_key_folder(tmp_path):
    # On a fresh data folder adb would refuse to start its server ("Cannot mkdir .../.android").
    home = tmp_path / "data" / "android"
    adb = Adb(home, binary="/bin/echo")
    assert (await adb.run("devices")).strip() == "devices"
    assert (home / ".android").is_dir()


class FakeAdb:
    """adb against a dict of files on the phone (absolute paths)."""

    available = True

    def __init__(self, files=None, devices=None):
        self.files = dict(files or {})  # path -> (bytes, mtime)
        self.adb_devices = devices or {}
        self.commands = []
        self.broadcasts = []
        self.fail_broadcast = False

    async def devices(self):
        return self.adb_devices

    async def shell(self, serial, command, timeout=300):
        self.commands.append(command)
        words = shlex.split(command)
        if words[:2] == ["readlink", "-f"]:
            return ROOT + "\n"
        if words[0] == "if":
            top = words[3]
            return "".join(f"{len(d)} {t} {p}\n" for p, (d, t) in sorted(self.files.items()) if p.startswith(top + "/"))
        if words[0] == "rm":
            self.files.pop(words[2], None)
            return "ferry-ok\n"
        if words[:2] == ["am", "broadcast"]:
            self.broadcasts.append(words[5])
            return "" if self.fail_broadcast else "ferry-ok\n"
        raise AssertionError(command)

    async def stream(self, serial, command, out, on_bytes):
        self.commands.append(command)
        words = shlex.split(command)
        data = self.files[words[-2]][0] if words[0] == "cat" else self.files[words[3]][0][int(words[2][1:]) - 1:]
        out.write(data)
        on_bytes(len(data))


def android_files():
    return {
        f"{ROOT}/DCIM/Camera/{PXL}": (b"p" * 40, 1792500000),
        f"{ROOT}/DCIM/Camera/VID_20261020_143012.mp4": (b"v" * 25, 1792500000),
        f"{ROOT}/DCIM/Camera/.trashed-1793000000-PXL_old.jpg": (b"t", 1792500000),  # Android's recycle bin
        f"{ROOT}/DCIM/.thumbnails/1.jpg": (b"t", 1792500000),
        f"{ROOT}/DCIM/Camera/notes.txt": (b"n", 1792500000),
        f"{ROOT}/Pictures/Screenshots/Screenshot_20261020-143012.png": (b"s" * 5, 1792500000),
    }


def test_parse_listing_skips_hidden_and_other_files():
    text = (f"40 1792500000 {ROOT}/DCIM/Camera/{PXL}\n"
            f"1 1792500000 {ROOT}/DCIM/Camera/.trashed-1-x.jpg\n"
            f"3 1792500000 {ROOT}/DCIM/Camera/file with spaces.jpg\n"
            "garbage line\n")
    items = parse_listing(text, ROOT, {"jpg"})
    assert [(i.path, i.created, i.size) for i in items] == [(f"DCIM/Camera/{PXL}", PXL_TIME, 40),
                                                             ("DCIM/Camera/file with spaces.jpg", items[1].created, 3)]


async def test_adb_source_lists_resumes_deletes_and_rescans(tmp_path):
    adb = FakeAdb(android_files())
    src = AdbSource(adb, "PIX1", ROOT, ("DCIM",), android_provider.ANDROID_EXTENSIONS)
    items = {i.name: i for i in await src.list_media()}
    assert set(items) == {PXL, "VID_20261020_143012.mp4"}
    photo = items[PXL]
    assert (photo.path, photo.created, photo.size) == (f"DCIM/Camera/{PXL}", PXL_TIME, 40)

    staged = tmp_path / "staged.part"
    staged.write_bytes(b"p" * 15)
    seen = []
    assert await src.download(photo, staged, seen.append) == 40
    assert staged.read_bytes() == b"p" * 40 and sum(seen) == 25
    assert any(c.startswith("tail -c +16 ") for c in adb.commands)

    await src.delete(photo)
    assert f"{ROOT}/DCIM/Camera/{PXL}" not in adb.files
    assert adb.broadcasts == [f"file://{ROOT}/DCIM/Camera/{PXL}"]
    assert (src.deleted, src.rescanned) == (1, 1)


async def test_android_scan_picks_the_transport(tmp_path, monkeypatch):
    sysfs = tmp_path / "sys"
    sysfs_device(sysfs, "1-1", "18d1", "Pixel 8", "PIX1", "Google", [("06", "01", "01", "MTP"), ("ff", "42", "01", "ADB")])
    sysfs_device(sysfs, "1-2", "2717", "Redmi Note", "XI1", "Xiaomi", [("06", "01", "01", "MTP")])
    sysfs_device(sysfs, "1-3", "04e8", "SAMSUNG_Android", "SAM1", "SAMSUNG")
    sysfs_device(sysfs, "1-4", "2a70", "OnePlus", "OP1", "OnePlus", [("ff", "42", "01", "ADB")])
    monkeypatch.setattr(android_provider, "usb_devices", lambda: usb_devices(sysfs))
    service = make_service(tmp_path, [AndroidProvider])
    android = service.provider("android")
    android.adb = FakeAdb(devices={"PIX1": AdbDevice("PIX1", "device", "Pixel 8"),
                                   "OP1": AdbDevice("OP1", "unauthorized"),
                                   "EMU1": AdbDevice("EMU1", "device", "sdk gphone64")})
    android.tools = {"adb": True, "mtp": True}
    phones = {p.serial: p for p in await android.scan({}, service.settings)}
    assert {s: (p.transport, p.state) for s, p in phones.items()} == {
        "PIX1": ("adb", READY), "XI1": ("mtp", READY), "SAM1": ("", "charging"),
        "OP1": ("adb", "unauthorized"), "EMU1": ("adb", READY)}
    assert phones["XI1"].model == "Xiaomi Redmi Note"
    assert phones["SAM1"].model == "Samsung Android phone"
    assert "File transfer" in phones["SAM1"].error

    android.tools = {"adb": True, "mtp": False}
    phones = {p.serial: p for p in await android.scan({}, service.settings)}
    assert phones["XI1"].state == "unavailable" and "jmtpfs" in phones["XI1"].error


async def test_android_sync_deletes_and_asks_for_a_media_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(android_provider, "usb_devices", lambda: [])
    service = make_service(tmp_path, [AndroidProvider])
    adopt(service, "android:PIX1", "android", delete_after_sync=True)
    android = service.provider("android")
    android.adb = FakeAdb(android_files(), {"PIX1": AdbDevice("PIX1", "device", "Pixel 8")})
    await android._poll()
    await run_sessions(service)
    run = service.store.recent_runs()[0]
    assert (run["status"], run["files"]) == ("ok", 2)
    assert (tmp_path / "nas" / "Android" / "2026" / PXL).read_bytes() == b"p" * 40
    assert f"{ROOT}/DCIM/Camera/{PXL}" not in android.adb.files
    assert f"{ROOT}/Pictures/Screenshots/Screenshot_20261020-143012.png" in android.adb.files  # not a synced folder
    assert len(android.adb.broadcasts) == 2
    assert any("asked to rescan the 2 deleted" in e["message"] for e in service.events.history)


async def test_android_failed_media_scan_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(android_provider, "usb_devices", lambda: [])
    service = make_service(tmp_path, [AndroidProvider])
    adopt(service, "android:PIX1", "android", delete_after_sync=True)
    android = service.provider("android")
    android.adb = FakeAdb(android_files(), {"PIX1": AdbDevice("PIX1", "device", "Pixel 8")})
    android.adb.fail_broadcast = True
    await android._poll()
    await run_sessions(service)
    assert any("media scan failed for 2" in e["message"] for e in service.events.history)


async def test_mtp_source_reads_every_storage(tmp_path):
    for storage, name in (("Internal shared storage", PXL), ("SD card", "IMG_20261020_143012.jpg")):
        folder = tmp_path / storage / "DCIM" / "Camera"
        folder.mkdir(parents=True)
        (folder / name).write_bytes(b"j" * 7)
        (folder / ".pending-1-x.jpg").write_bytes(b"p")
    (tmp_path / "Internal shared storage" / "Download").mkdir()
    (tmp_path / "Internal shared storage" / "Download" / "other.jpg").write_bytes(b"o")
    src = MtpSource(tmp_path, ("DCIM",), ("jpg",))
    items = sorted(await src.list_media(), key=lambda i: i.path)
    assert [i.path for i in items] == [f"Internal shared storage/DCIM/Camera/{PXL}",
                                       "SD card/DCIM/Camera/IMG_20261020_143012.jpg"]
    assert items[0].created == PXL_TIME
    await src.delete(items[1])  # MTP deletes go through Android's media provider
    assert not (tmp_path / "SD card" / "DCIM" / "Camera" / "IMG_20261020_143012.jpg").exists()


@pytest.mark.parametrize("raised, expected", [
    ("PairingDialogResponsePendingError", lockdown.TrustPending),
    ("PasswordRequiredError", lockdown.Locked),
    ("UserDeniedPairingError", lockdown.Denied),
])
async def test_lockdown_maps_pymobiledevice3_errors(tmp_path, monkeypatch, raised, expected):
    exceptions = pytest.importorskip("pymobiledevice3.exceptions")

    async def create(**kwargs):
        assert kwargs["serial"] == "U1" and kwargs["pairing_records_cache_folder"] == tmp_path
        raise getattr(exceptions, raised)()

    monkeypatch.setattr(lockdown, "create_using_usbmux", create)
    with pytest.raises(expected):
        async with lockdown.lockdown("U1", tmp_path, pair=True):
            pass
