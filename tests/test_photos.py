import json
import time
from urllib.parse import parse_qsl

import httpx
import pytest

from ferry import photos
from ferry.core.engine import DeviceInfo, SyncEngine
from ferry.core.media import MediaItem
from ferry.core.service import SyncService
from ferry.core.settings import DestinationConfig, Settings, SettingsStore
from ferry.core.store import Store
from ferry.destinations import LocalDestination

HERO = DeviceInfo("gopro", "GoPro", "C344", "HERO9 Black", "Helmet cam")
DAY = 1758902400  # 2025-09-26


class FakePhotos:
    """The parts of the Synology Photos web API Ferry uses, with Shared Space folders and personal albums."""

    def __init__(self, password="secret", auth_error=None):
        self.password = password
        self.auth_error = auth_error
        self.folders = {"/": 1}
        self.items: dict[int, dict[str, int]] = {}
        self.albums: dict[int, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.next_id = 100

    def index(self, path: str, *names: str) -> None:
        """What Synology Photos does a while after files land in a folder."""
        parts = path.strip("/").split("/")
        for i in range(1, len(parts) + 1):
            self.folders.setdefault("/" + "/".join(parts[:i]), self._id())
        folder = self.items.setdefault(self.folders[path], {})
        for name in names:
            folder[name] = self._id()

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def album(self, name):
        return next((a for a in self.albums.values() if a["name"] == name), None)

    def handler(self, request: httpx.Request) -> httpx.Response:
        form = dict(parse_qsl(request.content.decode()))
        api, method = form["api"], form["method"]
        self.calls.append((api, method))
        if api == "SYNO.API.Auth":
            if method == "logout":
                return ok({})
            if self.auth_error:
                return fail(self.auth_error)
            return ok({"sid": "SID"}) if form["passwd"] == self.password else fail(400)
        assert form.get("_sid") == "SID"
        args = {k: json.loads(v) for k, v in form.items() if k not in ("api", "method", "version", "_sid")}
        if (api, method) == ("SYNO.FotoTeam.Browse.Folder", "get"):
            path = args.get("name", "/")
            return ok({"folder": {"id": self.folders[path], "name": path}}) if path in self.folders else fail(642)
        if (api, method) == ("SYNO.FotoTeam.Browse.Item", "list"):
            files = sorted(self.items.get(args["folder_id"], {}).items())
            page = files[args["offset"]: args["offset"] + args["limit"]]
            return ok({"list": [{"id": i, "filename": n, "folder_id": args["folder_id"]} for n, i in page]})
        if (api, method) == ("SYNO.Foto.Browse.Album", "list"):
            albums = list(self.albums.values())[args["offset"]: args["offset"] + args["limit"]]
            return ok({"list": [{"id": a["id"], "name": a["name"], "type": "normal"} for a in albums]})
        if (api, method) == ("SYNO.Foto.Browse.NormalAlbum", "create"):
            album = {"id": self._id(), "name": args["name"], "items": list(args.get("item", []))}
            self.albums[album["id"]] = album
            return ok({"album": {"id": album["id"], "name": album["name"]}})
        if (api, method) == ("SYNO.Foto.Browse.NormalAlbum", "add_item"):
            self.albums[args["id"]]["items"] += [i for i in args["item"] if i not in self.albums[args["id"]]["items"]]
            return ok({"error_list": []})
        return fail(103)


def ok(data):
    return httpx.Response(200, json={"success": True, "data": data})


def fail(code):
    return httpx.Response(200, json={"success": False, "error": {"code": code}})


def nas(**photos_cfg) -> DestinationConfig:
    return DestinationConfig(id="nas", type="smb", host="nas", share="photo", credentials="me",
                             photos_url="https://nas:5001", **photos_cfg)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


def synced(store, *dests, camera="C344", dest_id="nas", at=None):
    for dest in dests:
        store.mark_synced(camera, f"100GOPRO/{dest.rsplit('/', 1)[-1]}", DAY, 1, dest, dest_id=dest_id)
    if at is not None:
        with store._lock:
            store._db.execute("UPDATE files SET synced_at = ?", (at,))
            store._db.commit()


def client(fake, cfg=None):
    return photos.SynologyPhotos("https://nas:5001", "iacob", "secret", (cfg or nas()).photos_space,
                                 transport=httpx.MockTransport(fake.handler))


# --- settings ----------------------------------------------------------------


@pytest.mark.parametrize("cfg, root", [
    (DestinationConfig(id="d", type="smb", share="photo"), "/"),
    (DestinationConfig(id="d", type="smb", share="photo", base_path="Ferry/Cams"), "/Ferry/Cams"),
    (DestinationConfig(id="d", type="sftp", base_path="/volume1/photo/Ferry"), "/Ferry"),
    (DestinationConfig(id="d", type="local", path="/mnt/photo"), "/"),
    (DestinationConfig(id="d", type="smb", share="homes", base_path="iacob/Photos/GoPro", photos_space="personal"), "/GoPro"),
    (DestinationConfig(id="d", type="smb", share="home", base_path="Photos", photos_space="personal"), "/"),
    (DestinationConfig(id="d", type="smb", share="photo", base_path="x", photos_root="Imports/Ferry/"), "/Imports/Ferry"),
])
def test_photos_root(cfg, root):
    assert photos.photos_root(cfg) == root


def test_album_template_is_validated():
    assert photos.album_name(nas(photos_album="{provider} {device}"), "GoPro", "Helmet cam", "HERO9") == "GoPro Helmet cam"
    with pytest.raises(ValueError, match="placeholder"):
        nas(photos_album="{date}")
    with pytest.raises(ValueError, match="empty"):
        nas(photos_album="  ")


def test_photos_credentials_must_exist():
    with pytest.raises(ValueError, match="unknown credentials 'nobody'"):
        Settings(destinations=[nas(photos_credentials="nobody")], credentials=[{"id": "me"}])


# --- filling albums ----------------------------------------------------------


async def test_album_is_created_with_indexed_files_and_waits_for_the_rest(store):
    fake = FakePhotos()
    synced(store, "GoPro/2025/2025-09-26/GX01.MP4", "GoPro/2025/2025-09-26/GX02.MP4", "GoPro/2025/2025-09-27/GX03.MP4")
    fake.index("/GoPro/2025/2025-09-26", "GX01.MP4", "GX02.MP4", "OTHER.JPG")

    async with client(fake) as c:
        result = await photos.fill_album(c, store, nas(), "C344", "Helmet cam", False)

    assert (result.added, result.waiting, result.skipped) == (2, 1, [])
    album = fake.album("Helmet cam")
    items = fake.items[fake.folders["/GoPro/2025/2025-09-26"]]
    assert album["items"] == [items["GX01.MP4"], items["GX02.MP4"]]  # only this device's files

    # Indexed later: the next pass adds it to the same album, without repeating the others.
    fake.index("/GoPro/2025/2025-09-27", "GX03.MP4")
    async with client(fake) as c:
        result = await photos.fill_album(c, store, nas(), "C344", "Helmet cam", False)
    assert (result.added, result.waiting) == (1, 0)
    assert len(fake.albums) == 1 and len(album["items"]) == 3
    assert ("SYNO.Foto.Browse.NormalAlbum", "add_item") in fake.calls

    fake.calls.clear()
    async with client(fake) as c:
        assert await photos.fill_album(c, store, nas(), "C344", "Helmet cam", False) == photos.AlbumResult()
    assert ("SYNO.FotoTeam.Browse.Folder", "get") not in fake.calls  # nothing left to look up


async def test_files_never_indexed_stop_being_waited_for(store):
    fake = FakePhotos()
    old = time.time() - photos.INDEX_GRACE - 60
    synced(store, "GoPro/2025/2025-09-26/GX01.MP4", "GoPro/2025/2025-09-26/GX01.THM", at=old)
    fake.index("/GoPro/2025/2025-09-26", "GX01.MP4")

    async with client(fake) as c:
        result = await photos.fill_album(c, store, nas(), "C344", "Helmet cam", False)

    assert (result.added, result.waiting, result.skipped) == (1, 0, ["GoPro/2025/2025-09-26/GX01.THM"])
    assert store.album_pending("C344", "nas", "Helmet cam", False) == []


async def test_no_album_until_a_file_is_indexed(store):
    fake = FakePhotos()
    synced(store, "GoPro/2025/2025-09-26/GX01.MP4")
    async with client(fake) as c:
        result = await photos.fill_album(c, store, nas(), "C344", "Helmet cam", False)
    assert result.waiting == 1 and fake.albums == {}


async def test_existing_album_is_reused_and_other_devices_and_destinations_are_left_out(store):
    fake = FakePhotos()
    fake.albums[5] = {"id": 5, "name": "Helmet cam", "items": []}
    synced(store, "GoPro/a/GX01.MP4")
    synced(store, "GoPro/a/GX02.MP4", camera="OTHER")
    synced(store, "GoPro/a/GX03.MP4", dest_id="cloud")
    synced(store, "GoPro/a/GX04.MP4", dest_id=None)  # synced before destinations existed
    fake.index("/Ferry/GoPro/a", "GX01.MP4", "GX02.MP4", "GX03.MP4", "GX04.MP4")
    items = fake.items[fake.folders["/Ferry/GoPro/a"]]

    async with client(fake) as c:
        await photos.fill_album(c, store, nas(base_path="Ferry"), "C344", "Helmet cam", False)
    assert fake.albums[5]["items"] == [items["GX01.MP4"]]

    async with client(fake) as c:
        await photos.fill_album(c, store, nas(base_path="Ferry"), "C344", "Helmet cam", True)
    assert fake.albums[5]["items"] == [items["GX01.MP4"], items["GX04.MP4"]]
    assert len(fake.albums) == 1


async def test_large_albums_are_filled_in_batches(store):
    fake = FakePhotos()
    names = [f"G{i:04}.JPG" for i in range(photos.ADD_BATCH * 2 + 5)]
    synced(store, *[f"GoPro/a/{n}" for n in names])
    fake.index("/GoPro/a", *names)
    async with client(fake) as c:
        result = await photos.fill_album(c, store, nas(), "C344", "Helmet cam", False)
    assert result.added == len(names)
    assert len(fake.album("Helmet cam")["items"]) == len(names)
    assert fake.calls.count(("SYNO.Foto.Browse.NormalAlbum", "add_item")) == 2


@pytest.mark.parametrize("code, message", [(400, "wrong account or password"), (403, "2-step verification")])
async def test_login_errors_are_explained(code, message):
    fake = FakePhotos(auth_error=code)
    with pytest.raises(photos.PhotosError, match=message):
        async with client(fake):
            pass


async def test_check_reports_the_root_folder():
    fake = FakePhotos()
    cred = Settings(credentials=[{"id": "me", "username": "iacob", "password": "secret"}]).credential("me")
    transport = httpx.MockTransport(fake.handler)
    assert "not in its Shared Space yet" in await photos.check(nas(base_path="Ferry"), cred, transport)
    fake.index("/Ferry")
    assert await photos.check(nas(base_path="Ferry"), cred, transport) == "Synology Photos sees /Ferry in its Shared Space"


# --- after a sync --------------------------------------------------------------


class OneFile:
    async def list_media(self):
        return [MediaItem("100GOPRO/GX01.MP4", "GX01.MP4", DAY, 3)]

    async def download(self, media, dest, on_bytes):
        dest.write_bytes(b"abc")
        on_bytes(3)
        return 3

    async def thumbnail(self, item):
        return b""


async def test_engine_reports_finished_runs(tmp_path, store):
    finished = []
    cfg = DestinationConfig(id="lib", type="local", path=str(tmp_path / "lib"))
    settings = Settings(destinations=[cfg], defaults={"destination": "lib"})
    (tmp_path / "staging").mkdir()
    engine = SyncEngine(store, settings.effective("gopro"), LocalDestination(cfg), tmp_path / "staging",
                        lambda *a: None, lambda p: None, on_finished=finished.append)
    await engine.run(OneFile(), HERO)
    assert finished == [HERO]


async def test_service_fills_the_device_album(tmp_path, store):
    fake = FakePhotos()
    settings_store = SettingsStore(tmp_path / "settings.json")
    settings_store.save(Settings(destinations=[nas(photos_album="{provider} {device}")],
                                 credentials=[{"id": "me", "username": "iacob", "password": "secret"}],
                                 defaults={"destination": "nas"}))
    service = SyncService(settings_store, store, tmp_path, providers=[])
    synced(store, "GoPro/2025/2025-09-26/GX01.MP4", dest_id=None)
    fake.index("/GoPro/2025/2025-09-26", "GX01.MP4")

    assert await service.album_pass("nas", HERO, httpx.MockTransport(fake.handler)) == 0
    assert fake.album("GoPro Helmet cam")["items"] == [fake.items[fake.folders["/GoPro/2025/2025-09-26"]]["GX01.MP4"]]


async def test_destinations_without_photos_schedule_nothing(tmp_path, store):
    settings_store = SettingsStore(tmp_path / "settings.json")
    settings_store.save(Settings(destinations=[DestinationConfig(id="nas", type="smb", host="nas", share="photo")]))
    service = SyncService(settings_store, store, tmp_path, providers=[])
    service.schedule_album("nas", HERO)
    assert service.album_tasks == {}
