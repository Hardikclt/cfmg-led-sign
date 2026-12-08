"""Guarded single-image native publishing for the verified C08L profile."""

import asyncio
import hashlib
import platform
import re
import socket
import struct
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from getpass import getuser
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

from PIL import Image, PngImagePlugin

from .controller import (
    _FRAME,
    _MAX_FRAME_BYTES,
    ControllerError,
    ControllerStatus,
    ControllerUnavailable,
    TransferUncertain,
    UnsupportedOperation,
    _SdkSession,
)
from .images import MAX_PNG_BYTES, SIGN_SIZE
from .sdk1 import SDK1_PORT, Sdk1Controller, _close_writer

NATIVE_C08L_MODEL = "C08L"
NATIVE_C08L_HARDWARE = "HD-C08L-V1.X"
NATIVE_C08L_FIRMWARE = "7.11.5.0"
_VERSION = struct.pack("<I", 0x01000009)
_ADMIN_MODE = struct.pack("<II", 2, 0)
_ZERO = b"\0" * 4
_CHUNK_SIZE = _MAX_FRAME_BYTES - _FRAME.size
_CHUNK_WINDOW = 2
_MAX_INVENTORY_PAGES = 16
_PROGRAM_TEMPLATE = Path(__file__).with_name("c08l_program.xml")
_DIGEST = re.compile(rb"[0-9a-f]{32}")


def _digest(data: bytes) -> str:
    # The protocol uses MD5 to name files, not to authenticate them.
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


@dataclass(frozen=True)
class _Program:
    name: str
    assets: tuple[tuple[str, bytes], tuple[str, bytes]]


class _PendingNativeTransfer(ControllerError):
    """A safe operator-facing description that omits resume payload details."""


def _make_program(image: bytes, device_id: str) -> _Program:
    if not image or len(image) > MAX_PNG_BYTES:
        raise ControllerError("Expected a bounded 320 × 160 PNG for native publishing.")
    name = f"CFMG-{uuid4().hex[:12]}"
    info = PngImagePlugin.PngInfo()
    # Old native assets are preserved. A scene nonce gives repeated uploads a
    # different digest without changing the displayed pixels.
    info.add_text("CFMGScene", name)
    try:
        with Image.open(BytesIO(image), formats=("PNG",)) as source, BytesIO() as output:
            if source.size != SIGN_SIZE or source.mode != "RGB" or source.info.get("transparency") is not None:
                raise ControllerError("Native publishing needs an opaque 320 × 160 RGB PNG.")
            if getattr(source, "is_animated", False):
                raise ControllerError("Native publishing needs a still PNG.")
            converted = source.convert("RGBA")
            converted.info.clear()
            converted.save(output, format="PNG", pnginfo=info)
            photo = output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ControllerError("Could not build the native C08L image.") from exc

    photo_digest = _digest(photo)
    photo_name = f"{photo_digest}.png"
    try:
        project = ET.parse(_PROGRAM_TEMPLATE).getroot()
        project.find("List[@Name='communication']/ListItem").set("id", device_id)
        scene = project.find("Node")
        scene.find("Attribute[@Name='__NAME__']").text = name
        for node in scene.iter("Node"):
            node.find("Attribute[@Name='__GUID__']").text = "{" + str(uuid4()).upper() + "}"
        picture = scene.find("Node/Node")
        picture.find("Attribute[@Name='ConvertImage']").text = photo_name
        picture.find("Attribute[@Name='PreloadFilePath']").text = photo_name
        reference = picture.find("List[@Name='__FileList__']/ListItem")
        reference.set("MD5", photo_digest)
        reference.set("FileName", photo_name)
        boo = ET.tostring(project, encoding="utf-8", xml_declaration=True)
    except (OSError, ET.ParseError, AttributeError, TypeError) as exc:
        raise ControllerError("Could not build the native C08L program.") from exc
    return _Program(name, ((photo_name, photo), (f"{_digest(boo)}.boo", boo)))


def _client_info() -> bytes:
    def field(value: str) -> str:
        return "".join(char if char.isprintable() and char != "," else "_" for char in value)

    now = datetime.now(UTC)
    fields = [""] * 19
    fields[:4] = [platform.system(), "CFMGSign", field(getuser()), field(socket.gethostname())]
    fields[6] = "_"
    fields[7] = now.astimezone().strftime("%Y-%m-%d_%H:%M:%S")
    fields[17] = str(uuid4())
    fields[18] = now.strftime("%Y/%m/%d %H:%M:%S")
    return ",".join(fields).encode("utf-8") + b"\0"


def _inventory_page(payload: bytes) -> tuple[str, ...]:
    if payload == b"\0":
        return ()
    if not payload or not payload.endswith(b"\0"):
        raise ControllerError("The native controller returned an unterminated inventory.")
    entries = payload[:-1].split(b"\0")
    if any(_DIGEST.fullmatch(entry) is None for entry in entries) or len(set(entries)) != len(entries):
        raise ControllerError("The native controller returned an invalid inventory page.")
    return tuple(entry.decode("ascii") for entry in entries)


class _NativeTransfer:
    def __init__(self, session: _SdkSession):
        self.session = session
        self.may_have_changed = False

    async def _expect(self, opcode: int, data: bytes) -> None:
        if await self.session._receive(opcode) != data:
            raise ControllerError(f"The controller declined native transfer step 0x{opcode:04x}.")

    async def _exchange(self, command: int, payload: bytes, expected: bytes) -> None:
        await self.session._send(command, payload)
        await self._expect(command + 1, expected)

    async def _inventory(self) -> set[str]:
        result: set[str] = set()
        for _ in range(_MAX_INVENTORY_PAGES):
            await self.session._send(0x0011)
            page = _inventory_page(await self.session._receive(0x0012))
            if not page:
                return result
            if result.intersection(page):
                raise ControllerError("The native controller repeated an inventory page.")
            result.update(page)
        raise ControllerError("The native inventory did not terminate.")

    async def _file(self, name: str, data: bytes) -> None:
        await self._exchange(0x0017, name.encode("ascii") + b"\0", _ZERO)
        pending = 0
        for offset in range(0, len(data), _CHUNK_SIZE):
            if pending == _CHUNK_WINDOW:
                await self._expect(0x001A, _ZERO)
                pending -= 1
            await self.session._send(0x0019, data[offset:offset + _CHUNK_SIZE])
            pending += 1
        await self.session._send(0x001B)
        for _ in range(pending):
            await self._expect(0x001A, _ZERO)
        await self._expect(0x001C, _ZERO)

    async def publish(self, program: _Program) -> None:
        await self._exchange(0x000B, _VERSION, _VERSION)
        await self._exchange(0x0730, _ADMIN_MODE, b"\0\0")
        await self._exchange(0x0410, _client_info(), b"\0\0")
        # From the update-project request onward the controller may be changing
        # native project state, even before it acknowledges a file.
        self.may_have_changed = True
        await self._exchange(0x000D, b"", _ZERO)
        await self._exchange(0x040A, b"", b"\0")
        await self.session._send(0x000F, struct.pack("<II", sum(len(data) for _, data in program.assets), 0))
        accepted = await self.session._receive(0x0010)
        if len(accepted) != 4 or accepted == _ZERO:
            raise ControllerError("The native controller did not accept the transfer size.")
        inventory = await self._inventory()
        if any(name[:32] in inventory for name, _ in program.assets):
            raise ControllerError("A native asset digest already exists. Reusing a stored asset is unverified.")
        await self.session._send(0x0013)
        if await self.session._receive(0x0014) != b"\0" * 9:
            raise _PendingNativeTransfer("The controller reports a pending transfer or an invalid resume state.")

        # Do not send the 0x0015 file-removal command.
        for name, data in program.assets:
            await self._file(name, data)
        await self._exchange(0x001D, b"", b"")
        await self._exchange(0x001F, b"", b"")


class NativeC08LController(Sdk1Controller):
    """Publish images over the C08L native protocol and verify them by SDK 1.0."""

    def __init__(
        self,
        host: str,
        port: int = SDK1_PORT,
        *,
        timeout: float = 5.0,
        retries: int = 0,
        write_enabled: bool = False,
        expected_model: str | None = None,
        expected_firmware: str | None = None,
        expected_device_id: str | None = None,
    ):
        super().__init__(host, port, timeout=timeout, retries=retries)
        self.write_enabled = write_enabled
        self.expected_model = expected_model
        self.expected_firmware = expected_firmware
        self.expected_device_id = expected_device_id

    def _configuration_block(self) -> str | None:
        if not self.write_enabled:
            return "Native C08L writes are disabled."
        if (
            self.expected_model != NATIVE_C08L_MODEL
            or self.expected_firmware != NATIVE_C08L_FIRMWARE
            or not self.expected_device_id
        ):
            return "Native publishing requires the verified C08L model, firmware 7.11.5.0 and expected device ID."
        return None

    def _identity_matches(self, status: ControllerStatus) -> bool:
        return (
            status.online and not status.error and "GetDeviceInfo" in status.read_queries
            and status.model == self.expected_model and status.hardware == NATIVE_C08L_HARDWARE
            and status.firmware == self.expected_firmware and status.device_id == self.expected_device_id
            and (status.width, status.height) == SIGN_SIZE
        )

    async def status(self) -> ControllerStatus:
        status = await super().status()
        blocked = self._configuration_block()
        if blocked is None and not self._identity_matches(status):
            blocked = "Native C08L identity, firmware, or resolution did not match."
        if blocked is not None:
            return replace(status, detail=blocked)
        return replace(status, detail="Native C08L image publishing is enabled.", capabilities=frozenset({"upload"}))

    async def upload_png(self, png: bytes) -> None:
        blocked = self._configuration_block()
        if blocked is not None:
            raise UnsupportedOperation(blocked)

        async with self._lock:
            if not self._identity_matches(await self._status_once()):
                raise UnsupportedOperation("Native C08L identity, firmware, or resolution did not match.")
            program = await asyncio.to_thread(_make_program, png, self.expected_device_id)
            if await self._current_program_once() == program.name:
                raise ControllerError("The new native scene name is already active.")
            await self._publish_and_verify(program)

    async def _publish_and_verify(self, program: _Program) -> None:
        transfer = None
        try:
            async with asyncio.timeout(self.timeout):
                reader, writer = await asyncio.open_connection(self.host, self.port)
                transfer = _NativeTransfer(_SdkSession(reader, writer, self.timeout))
                try:
                    await transfer.publish(program)
                finally:
                    await _close_writer(writer, self.timeout)

            if not self._identity_matches(await self._status_once()):
                raise ControllerError("Post-transfer identity did not match the original controller.")
            if await self._current_program_once() != program.name:
                raise ControllerError("Fresh controller readback did not show the expected native scene.")
        except (ControllerError, TimeoutError, OSError) as exc:
            if transfer is not None and transfer.may_have_changed:
                message = "Native project update began but the scene was not verified. Check the sign before retrying."
                if isinstance(exc, _PendingNativeTransfer):
                    message = f"{exc} Resolve the pending transfer and check the sign before retrying."
                raise TransferUncertain(message) from exc
            if isinstance(exc, ControllerError):
                raise
            raise ControllerUnavailable("Could not start the native C08L project update.") from exc

    async def set_brightness(self, percent: int) -> None:
        raise UnsupportedOperation("Native C08L brightness control is unavailable.")

    async def set_power(self, enabled: bool) -> None:
        raise UnsupportedOperation("Native C08L power control is unavailable.")
