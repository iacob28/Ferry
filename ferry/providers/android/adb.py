"""The adb command line: list phones, run shell commands, stream files off a phone."""

from __future__ import annotations

import asyncio
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable

CHUNK = 1 << 20


class AdbError(Exception):
    pass


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    # "device" (authorized), "unauthorized" (waiting for "Allow USB debugging?"), "offline", ...
    state: str
    model: str = ""


def parse_devices(text: str) -> dict[str, AdbDevice]:
    """`adb devices -l`: "1A2B3C  device usb:1-1 product:husky model:Pixel_8_Pro device:husky transport_id:1"."""
    found = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or line.startswith(("List of", "*")):
            continue
        props = dict(p.split(":", 1) for p in parts[2:] if ":" in p)
        found[parts[0]] = AdbDevice(parts[0], parts[1], props.get("model", "").replace("_", " "))
    return found


class Adb:
    def __init__(self, home: Path, binary: str | None = None):
        self.binary = binary or shutil.which("adb")
        self.home = home
        # The adb server keeps its key (the one the phone is asked to allow) under home, i.e. in the data folder.
        self.env = {**os.environ, "HOME": str(home), "ANDROID_USER_HOME": str(home / ".android")}

    @property
    def available(self) -> bool:
        return self.binary is not None

    async def _spawn(self, *args: str) -> asyncio.subprocess.Process:
        if self.binary is None:
            raise AdbError("adb is not installed")
        # adb refuses to start its server when it cannot create its key folder.
        (self.home / ".android").mkdir(parents=True, exist_ok=True)
        return await asyncio.create_subprocess_exec(self.binary, *args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE, env=self.env)

    async def run(self, *args: str, timeout: float = 60) -> str:
        proc = await self._spawn(*args)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise AdbError(f"adb {args[-1][:60]} timed out") from None
        if proc.returncode != 0:
            raise AdbError((err or out).decode(errors="replace").strip() or f"adb exited {proc.returncode}")
        return out.decode(errors="replace")

    async def devices(self) -> dict[str, AdbDevice]:
        return parse_devices(await self.run("devices", "-l", timeout=20))

    async def shell(self, serial: str, command: str, timeout: float = 300) -> str:
        return await self.run("-s", serial, "shell", command, timeout=timeout)

    async def stream(self, serial: str, command: str, out: BinaryIO, on_bytes: Callable[[int], None]) -> None:
        """Runs command with a binary-clean stdout (exec-out) and writes that into out."""
        proc = await self._spawn("-s", serial, "exec-out", command)
        try:
            while chunk := await proc.stdout.read(CHUNK):
                out.write(chunk)
                on_bytes(len(chunk))
            err = await proc.stderr.read()
            await proc.wait()
        except BaseException:
            proc.kill()
            await proc.wait()
            raise
        if proc.returncode != 0:
            raise AdbError(err.decode(errors="replace").strip() or f"adb exited {proc.returncode}")
