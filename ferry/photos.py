"""Synology Photos albums: every device gets an album holding the files Ferry offloaded from it.

Ferry writes the files (SMB, SFTP, ...); Synology Photos indexes them a little later. Then the
album is filled through the Photos web API (the one its web app uses). Files not indexed yet are
picked up on a later pass.
"""

from __future__ import annotations

import json
import posixpath
import time
from dataclasses import dataclass, field

import httpx

from .core.settings import Credential, DestinationConfig, template_fields
from .core.store import Store

# A file Photos has still not indexed this long after the upload never will be (not a photo or video).
INDEX_GRACE = 24 * 3600
PAGE = 1000
ADD_BATCH = 100
# SYNO.API.Auth error codes.
AUTH_ERRORS = {400: "wrong account or password", 401: "the account is disabled", 402: "permission denied",
               403: "the account uses 2-step verification, which Ferry cannot answer", 407: "the address is blocked"}
FOLDER_NOT_FOUND = 642
NO_PERSONAL_SPACE = 602


class PhotosError(Exception):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def album_name(cfg: DestinationConfig, provider: str, device: str, model: str) -> str:
    fields = template_fields(0, provider, device, model)
    return cfg.photos_album.format_map(fields).strip()


def photos_root(cfg: DestinationConfig) -> str:
    """The destination's root as a folder of the Photos space ("/" or "/Ferry")."""
    if cfg.photos_root.strip():
        parts = [p for p in cfg.photos_root.replace("\\", "/").split("/") if p]
        return "/" + "/".join(parts)
    where = f"{cfg.share}/{cfg.base_path}" if cfg.type == "smb" else cfg.path if cfg.type == "local" else cfg.base_path
    parts = [p for p in where.replace("\\", "/").split("/") if p]
    # Shared Space is the "photo" share; Personal Space is the "Photos" folder of the user's home.
    anchor = "photo" if cfg.photos_space == "shared" else "Photos"
    if anchor in parts:
        parts = parts[len(parts) - parts[::-1].index(anchor):]
    return "/" + "/".join(parts)


class SynologyPhotos:
    """A logged-in session with the Photos web API (async context manager)."""

    def __init__(self, url: str, username: str, password: str, space: str = "shared", insecure: bool = False,
                 transport: httpx.AsyncBaseTransport | None = None):
        if not url:
            raise PhotosError("no Synology Photos address is set")
        if not username:
            raise PhotosError("Synology Photos needs an account")
        self.url = url.rstrip("/")
        self.username = username
        self.password = password
        # Shared Space folders live under SYNO.FotoTeam, Personal Space under SYNO.Foto; albums are personal.
        self.browse = "SYNO.FotoTeam.Browse" if space == "shared" else "SYNO.Foto.Browse"
        self._client = httpx.AsyncClient(base_url=f"{self.url}/webapi/", verify=not insecure, timeout=30,
                                         transport=transport)
        self._sid = ""

    async def __aenter__(self) -> SynologyPhotos:
        try:
            await self.login()
        except BaseException:
            await self._client.aclose()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            if self._sid:
                await self._request({"api": "SYNO.API.Auth", "version": "6", "method": "logout"})
        except (PhotosError, httpx.HTTPError):
            pass
        finally:
            await self._client.aclose()

    async def _request(self, form: dict) -> dict:
        if self._sid:
            form = {**form, "_sid": self._sid}
        try:
            response = await self._client.post("entry.cgi", data=form)
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPError as exc:
            raise PhotosError(f"cannot reach Synology Photos at {self.url}: {exc}") from exc
        except ValueError:
            raise PhotosError(f"{self.url} did not answer like DSM") from None
        if not body.get("success"):
            code = (body.get("error") or {}).get("code")
            raise PhotosError(f"{form['api']}.{form['method']} failed (DSM error {code})", code)
        return body.get("data") or {}

    async def login(self) -> None:
        try:
            data = await self._request({"api": "SYNO.API.Auth", "version": "6", "method": "login",
                                        "account": self.username, "passwd": self.password, "format": "sid"})
        except PhotosError as exc:
            if exc.code in AUTH_ERRORS:
                raise PhotosError(f"cannot log in to {self.url} as {self.username}: {AUTH_ERRORS[exc.code]}",
                                  exc.code) from None
            raise
        self._sid = data["sid"]

    async def call(self, api: str, method: str, version: int, **params) -> dict:
        # These APIs take JSON values (strings quoted, lists as arrays).
        form = {"api": api, "method": method, "version": str(version), **{k: json.dumps(v) for k, v in params.items()}}
        return await self._request(form)

    async def folder_id(self, path: str) -> int | None:
        """Id of a folder of the space ("/GoPro/2026"), or None while Photos has not indexed it."""
        try:
            data = await self.call(f"{self.browse}.Folder", "get", 2, **({"name": path} if path != "/" else {}))
        except PhotosError as exc:
            if exc.code == FOLDER_NOT_FOUND:
                return None
            if exc.code == NO_PERSONAL_SPACE:
                raise PhotosError(f"{self.username} has no Personal Space in Synology Photos", exc.code) from None
            raise
        return data["folder"]["id"]

    async def items(self, folder_id: int) -> dict[str, int]:
        """File name -> item id of the photos and videos directly in a folder."""
        found: dict[str, int] = {}
        offset = 0
        while True:
            data = await self.call(f"{self.browse}.Item", "list", 4, folder_id=folder_id, offset=offset, limit=PAGE)
            page = data.get("list", [])
            found.update((item["filename"], item["id"]) for item in page)
            if len(page) < PAGE:
                return found
            offset += PAGE

    async def album_id(self, name: str) -> int | None:
        offset = 0
        while True:
            data = await self.call("SYNO.Foto.Browse.Album", "list", 4, offset=offset, limit=PAGE)
            page = data.get("list", [])
            for album in page:
                if album.get("name") == name and album.get("type", "normal") == "normal":
                    return album["id"]
            if len(page) < PAGE:
                return None
            offset += PAGE

    async def create_album(self, name: str, item_ids: list[int]) -> int:
        data = await self.call("SYNO.Foto.Browse.NormalAlbum", "create", 1, name=name, item=item_ids)
        return data["album"]["id"]

    async def add_items(self, album_id: int, item_ids: list[int]) -> None:
        for start in range(0, len(item_ids), ADD_BATCH):
            await self.call("SYNO.Foto.Browse.NormalAlbum", "add_item", 1, id=album_id,
                            item=item_ids[start:start + ADD_BATCH])


@dataclass
class AlbumResult:
    added: int = 0
    # Files Photos has not indexed yet; worth another pass.
    waiting: int = 0
    # Files Photos never indexed (not media); no longer waited for.
    skipped: list[str] = field(default_factory=list)


def connect(cfg: DestinationConfig, credential: Credential | None,
            transport: httpx.AsyncBaseTransport | None = None) -> SynologyPhotos:
    return SynologyPhotos(cfg.photos_url, credential.username if credential else "",
                          credential.password if credential else "", cfg.photos_space, cfg.photos_insecure, transport)


async def fill_album(photos: SynologyPhotos, store: Store, cfg: DestinationConfig, camera: str, album: str,
                     include_unassigned: bool, now: float | None = None) -> AlbumResult:
    """Adds the device's files that Photos has indexed to the album, creating it on the first file."""
    now = time.time() if now is None else now
    result = AlbumResult()
    pending = store.album_pending(camera, cfg.id, album, include_unassigned)
    if not pending:
        return result
    root = photos_root(cfg)
    by_folder: dict[str, list[tuple[str, int]]] = {}
    for dest, synced_at in pending:
        by_folder.setdefault(posixpath.join(root, posixpath.dirname(dest)).rstrip("/") or "/", []).append((dest, synced_at))

    found: dict[str, int] = {}
    for folder, files in by_folder.items():
        folder_id = await photos.folder_id(folder)
        items = await photos.items(folder_id) if folder_id is not None else {}
        for dest, synced_at in files:
            item_id = items.get(posixpath.basename(dest))
            if item_id is not None:
                found[dest] = item_id
            elif now - synced_at > INDEX_GRACE:
                result.skipped.append(dest)
            else:
                result.waiting += 1

    if found:
        album_id = await photos.album_id(album)
        ids = list(dict.fromkeys(found.values()))
        if album_id is None:
            album_id = await photos.create_album(album, ids[:ADD_BATCH])
            ids = ids[ADD_BATCH:]
        if ids:
            await photos.add_items(album_id, ids)
        result.added = len(found)
    store.mark_in_album(cfg.id, album, {**found, **dict.fromkeys(result.skipped)})
    return result


async def check(cfg: DestinationConfig, credential: Credential | None,
                transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Logs in and finds the destination's root folder; says what it found."""
    root = photos_root(cfg)
    async with connect(cfg, credential, transport) as client:
        found = await client.folder_id(root)
    space = "Shared Space" if cfg.photos_space == "shared" else "Personal Space"
    if found is None:
        return f"logged in to Synology Photos; {root} is not in its {space} yet (it appears once indexed)"
    return f"Synology Photos sees {root} in its {space}"
