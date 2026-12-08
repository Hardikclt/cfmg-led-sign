"""Huidu SDK 2.0 TCP transport and CFMG's allowlisted controller operations."""

import asyncio
import hashlib
import re
import struct
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from xml.etree import ElementTree as ET

SIGN_SIZE = (320, 160)
MAX_PNG_BYTES = 1024 * 1024
_TRANSPORT_VERSION = 0x01000005
_SDK_VERSION = "1000000"
_CHUNK_BYTES = 8000
_MAX_FRAME_BYTES = 9 * 1024
_MAX_XML_BYTES = 128 * 1024
_FRAME = struct.Struct("<HH")
_XML_FRAGMENT = struct.Struct("<II")
_READ_METHODS = frozenset({"GetIFVersion", "GetDeviceInfo", "GetLuminancePloy", "GetSwitchTime", "GetHttpApiEnable"})
_WRITE_METHODS = frozenset({"AddProgram", "SetLuminancePloy", "OpenScreen", "CloseScreen"})
_PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"


class ControllerError(Exception):
    """An operation could not be completed with a verified controller response."""


class ControllerUnavailable(ControllerError):
    """The controller could not be reached or the connection was interrupted."""


class UnsupportedOperation(ControllerError):
    """The operation is unavailable for this controller or its current settings."""


class TransferUncertain(ControllerError):
    """A change may have been applied before its acknowledgement was lost."""


class _ProtocolError(ControllerError):
    pass


class _Rejected(ControllerError):
    pass


@dataclass(frozen=True)
class ControllerStatus:
    online: bool
    model: str | None = None
    firmware: str | None = None
    protocol: str | None = None
    width: int | None = None
    height: int | None = None
    brightness: int | None = None
    powered: bool | None = None
    error: str | None = None
    detail: str | None = None
    capabilities: frozenset[str] = frozenset()
    device_id: str | None = None
    read_queries: tuple[str, ...] = ()
    http_sdk_enabled: bool | None = None
    hardware: str | None = None
    current_program_name: str | None = None


def _attr(element: ET.Element, tag: str, name: str) -> str | None:
    child = element.find(tag)
    return child.get(name) if child is not None else None


def _integer(value: str | None, minimum: int, maximum: int) -> int | None:
    if value and re.fullmatch(r"[0-9]{1,5}", value):
        number = int(value)
        if minimum <= number <= maximum:
            return number
    return None


def _boolean(value: str | None) -> bool | None:
    return {"true": True, "false": False, "1": True, "0": False}.get((value or "").lower())


class _SdkSession:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, timeout: float):
        self.reader = reader
        self.writer = writer
        self.timeout = timeout
        self.guid = "##GUID"
        self.can_write = False

    async def _send(self, command: int, payload: bytes = b"") -> None:
        try:
            self.writer.write(_FRAME.pack(_FRAME.size + len(payload), command) + payload)
            await asyncio.wait_for(self.writer.drain(), self.timeout)
        except (TimeoutError, OSError) as exc:
            raise ControllerUnavailable("Could not send a request to the controller.") from exc

    async def _receive(self, expected: int, *, file_content_sent: bool = False) -> bytes:
        _, payload = await self._receive_one_of((expected,), file_content_sent=file_content_sent)
        return payload

    async def _receive_one_of(
        self, expected: tuple[int, ...], *, file_content_sent: bool = False,
    ) -> tuple[int, bytes]:
        try:
            async with asyncio.timeout(self.timeout):
                for _ in range(256):
                    length, command = _FRAME.unpack(await self.reader.readexactly(_FRAME.size))
                    if not _FRAME.size <= length <= _MAX_FRAME_BYTES:
                        raise _ProtocolError("Controller returned an invalid TCP frame size.")
                    payload = await self.reader.readexactly(length - _FRAME.size)
                    if command in expected:
                        return command, payload
                    if command == 0x2000 and len(payload) == 2:
                        code = struct.unpack("<H", payload)[0]
                        raise _Rejected(f"Controller rejected the request (error {code}).")
                    if file_content_sent and command == 0x8004:
                        _require_file_status(payload, "media data")
                        continue
                    if not payload and command in (0x005F, 0x2005):
                        await self._send(command + 1)
                        continue
                    if not payload and command in (0x0060, 0x2006):
                        continue
                    raise _ProtocolError(f"Controller returned an unexpected TCP frame (0x{command:04x}).")
        except (TimeoutError, OSError, asyncio.IncompleteReadError) as exc:
            raise ControllerUnavailable("Controller did not return a complete reply before the connection ended.") from exc
        raise _ProtocolError("Controller sent too many frames without the expected reply.")

    async def identity(self) -> ControllerStatus:
        await self._send(0x2001, struct.pack("<I", _TRANSPORT_VERSION))
        version_reply = await self._receive(0x2002)
        if len(version_reply) not in (4, 6):
            raise _ProtocolError("Controller returned an invalid transport version reply.")
        transport = struct.unpack_from("<I", version_reply)[0]
        if len(version_reply) == 6 and struct.unpack_from("<H", version_reply, 4)[0] != 0:
            raise _Rejected("Controller declined the requested transport version.")
        version = await self.command("GetIFVersion", ET.Element("version", value=_SDK_VERSION))
        sdk_version = _attr(version, "version", "value")
        protocol = f"Huidu SDK 2.0 TCP (transport 0x{transport:08x}, interface {sdk_version or 'unreported'})"
        negotiated = ControllerStatus(online=True, protocol=protocol, read_queries=("GetIFVersion",))
        try:
            info = await self.command("GetDeviceInfo")
        except (_Rejected, UnsupportedOperation) as exc:
            return replace(negotiated, error=str(exc))
        return replace(
            negotiated,
            model=_attr(info, "device", "model"),
            firmware=_attr(info, "version", "app"),
            hardware=_attr(info, "version", "hardware"),
            width=_integer(_attr(info, "screen", "width"), 1, 65535),
            height=_integer(_attr(info, "screen", "height"), 1, 65535),
            device_id=_attr(info, "device", "id"),
            read_queries=("GetIFVersion", "GetDeviceInfo"),
        )

    async def command(self, method: str, *children: ET.Element) -> ET.Element:
        if method not in _READ_METHODS and not (self.can_write and method in _WRITE_METHODS):
            raise UnsupportedOperation("This controller operation is disabled.")
        root = ET.Element("sdk", guid=self.guid)
        ET.SubElement(root, "in", method=method).extend(children)
        xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        payload = _XML_FRAGMENT.pack(len(xml), 0) + xml
        await self._send(0x2003, payload)

        try:
            async with asyncio.timeout(self.timeout):
                return await self._command_reply(method)
        except TimeoutError as exc:
            raise ControllerUnavailable("Controller did not finish sending the SDK reply.") from exc

    async def _command_reply(self, method: str) -> ET.Element:
        data = bytearray()
        total = None
        while total is None or len(data) < total:
            payload = await self._receive(0x2004)
            if len(payload) <= _XML_FRAGMENT.size:
                raise _ProtocolError("Controller returned an empty SDK reply fragment.")
            length, offset = _XML_FRAGMENT.unpack_from(payload)
            fragment = payload[_XML_FRAGMENT.size:]
            if (
                not 1 <= length <= _MAX_XML_BYTES
                or offset != len(data)
                or (total is not None and length != total)
                or offset + len(fragment) > length
            ):
                raise _ProtocolError("Controller returned inconsistent SDK reply fragments.")
            total = length
            data.extend(fragment)

        try:
            xml = data.decode("utf-8-sig")
            if "<!" in xml:
                raise ValueError("Unexpected XML declaration")
            root = ET.fromstring(xml)
        except (ET.ParseError, ValueError) as exc:
            raise _ProtocolError("Controller returned invalid SDK XML.") from exc

        replies = root.findall("out")
        if root.tag != "sdk" or len(replies) != 1 or replies[0].get("method") != method:
            raise _ProtocolError(f"Controller reply did not acknowledge {method}.")
        reply = replies[0]
        guid = root.get("guid", "")
        if method != "GetIFVersion" and guid != self.guid:
            raise _ProtocolError(f"Controller returned a mismatched SDK session for {method}.")
        result = reply.get("result")
        if (
            result is None and method in _READ_METHODS and method != "GetIFVersion"
            and len(reply) == 0 and not (reply.text or "").strip()
        ):
            raise UnsupportedOperation(f"Controller replied to {method} without a result or data.")
        if not result or not re.fullmatch(r"k[A-Za-z0-9]{1,64}", result):
            raise _ProtocolError(f"Controller returned an invalid result for {method}.")
        if result in {"kUnsupportMethod", "kUnsupportedMethod", "kInvalidMethod", "kUnsupportDevice"}:
            raise UnsupportedOperation(f"Controller does not support {method} ({result}).")
        if result != "kSuccess":
            raise _Rejected(f"Controller rejected {method} ({result}).")
        if method == "GetIFVersion":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", guid):
                raise _ProtocolError("Controller did not assign an SDK session.")
            self.guid = guid
        return reply

    async def push_png(self, png: bytes) -> str:
        if not self.can_write:
            raise UnsupportedOperation("Controller media upload is disabled.")
        checksum = hashlib.md5(png, usedforsecurity=False).hexdigest()
        filename = f"cfmg-{checksum}.png"
        start = struct.pack("<33sQH", checksum.encode("ascii"), len(png), 0) + filename.encode("ascii") + b"\0"
        await self._send(0x8001, start)
        reply = await self._receive(0x8002)
        if len(reply) not in (6, 10):
            raise _ProtocolError("Controller returned an invalid media start acknowledgement.")
        _require_file_status(reply, "media start")
        offset = int.from_bytes(reply[2:], "little")
        if offset > len(png):
            raise _ProtocolError("Controller returned an invalid media resume offset.")
        for start in range(offset, len(png), _CHUNK_BYTES):
            await self._send(0x8003, png[start:start + _CHUNK_BYTES])
        await self._send(0x8005)
        reply = await self._receive(0x8006, file_content_sent=True)
        _require_file_status(reply, "media completion", finished=True)
        return filename


def _require_file_status(payload: bytes, stage: str, *, finished: bool = False) -> None:
    if len(payload) < 2:
        raise _ProtocolError(f"Controller returned an incomplete {stage} acknowledgement.")
    code = struct.unpack_from("<H", payload)[0]
    if code != 0 and not (finished and code == 1):
        raise _Rejected(f"Controller rejected {stage} (error {code}).")


def _program(filename: str, timestamp: int) -> ET.Element:
    screen = ET.Element("screen", timeStamps=str(timestamp))
    program = ET.SubElement(screen, "program", type="normal", id="0", guid=str(uuid.uuid4()), name="CFMG Sign")
    ET.SubElement(program, "playControl", count="1", disabled="false")
    area = ET.SubElement(program, "area", guid=str(uuid.uuid4()), name="Full screen", alpha="255")
    ET.SubElement(area, "rectangle", x="0", y="0", width=str(SIGN_SIZE[0]), height=str(SIGN_SIZE[1]))
    resources = ET.SubElement(area, "resources")
    image = ET.SubElement(resources, "image", guid=str(uuid.uuid4()), name="CFMG Image", fit="stretch")
    ET.SubElement(image, "effect", attrib={"in": "0", "inSpeed": "4", "out": "0", "outSpeed": "4", "duration": "30"})
    ET.SubElement(image, "file", name=filename)
    return screen


class HuiduController:
    def __init__(
        self,
        host: str,
        port: int = 10001,
        *,
        timeout: float = 5.0,
        retries: int = 1,
        write_enabled: bool = False,
        expected_model: str | None = None,
        expected_firmware: str | None = None,
        expected_device_id: str | None = None,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.retries = retries
        self.write_enabled = write_enabled
        self.expected_model = expected_model
        self.expected_firmware = expected_firmware
        self.expected_device_id = expected_device_id
        self._connection_lock = asyncio.Lock()
        self._program_timestamp = 0

    async def _open(self) -> tuple[_SdkSession, ControllerStatus]:
        for attempt in range(self.retries + 1):
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout)
            except (TimeoutError, OSError) as exc:
                if attempt == self.retries:
                    raise ControllerUnavailable("Could not open a TCP connection to the sign controller.") from exc
            else:
                session = _SdkSession(reader, writer, self.timeout)
                try:
                    info = await session.identity()
                except ControllerUnavailable:
                    writer.close()
                    if attempt == self.retries:
                        raise
                except BaseException:
                    writer.close()
                    raise
                else:
                    return session, info
            await asyncio.sleep(min(0.25 * (attempt + 1), 1.0))
        raise ControllerUnavailable("Controller connection retries exhausted.")

    def _write_block(self, info: ControllerStatus) -> str | None:
        if not self.write_enabled:
            return "Controller changes are disabled."
        if not self.expected_model or not self.expected_firmware or not self.expected_device_id:
            return "Set the approved controller model, firmware, and device ID before enabling changes."
        if info.model != self.expected_model or info.firmware != self.expected_firmware:
            return "Controller model or firmware differs from the approved values."
        if info.device_id != self.expected_device_id:
            return "Controller device ID differs from the approved value."
        if (info.width, info.height) != SIGN_SIZE:
            return "Controller resolution differs from the approved 320 × 160 display."
        return None

    @asynccontextmanager
    async def _connection(self, *, writing: bool = False):
        if writing and not self.write_enabled:
            raise UnsupportedOperation("Controller changes are disabled.")
        async with self._connection_lock:
            session, info = await self._open()
            try:
                blocked = self._write_block(info)
                if writing:
                    if blocked:
                        raise UnsupportedOperation(blocked)
                    session.can_write = True
                yield session, info, blocked
            finally:
                session.writer.close()

    async def status(self) -> ControllerStatus:
        try:
            async with self._connection() as (session, info, blocked):
                queries = list(info.read_queries)
                capabilities = {"upload"} if not blocked else set()
                notes = [blocked] if blocked else []
                brightness = http_sdk_enabled = None
                error = info.error
                methods = ("GetLuminancePloy", "GetSwitchTime")
                if info.error:
                    methods = ("GetHttpApiEnable", *methods)
                for method in methods:
                    try:
                        reply = await session.command(method)
                    except (_Rejected, UnsupportedOperation) as exc:
                        notes.append(str(exc))
                        continue
                    except ControllerError as exc:
                        error = error or str(exc)
                        break
                    queries.append(method)
                    if method == "GetLuminancePloy":
                        if _attr(reply, "mode", "value") == "default":
                            brightness = _integer(_attr(reply, "default", "value"), 0, 100)
                            if brightness is not None and not blocked:
                                capabilities.add("brightness")
                        else:
                            notes.append("Manual brightness requires a fixed brightness policy.")
                    elif method == "GetSwitchTime":
                        # <open enable> is a fixed configuration field, so powered stays unknown.
                        if _boolean(_attr(reply, "open", "enable")) is not None and not blocked:
                            capabilities.add("power")
                    else:
                        http_sdk_enabled = _boolean(_attr(reply, "func", "enable"))
                return replace(
                    info, brightness=brightness, error=error, detail=" ".join(notes) or None,
                    capabilities=frozenset(capabilities), read_queries=tuple(queries), http_sdk_enabled=http_sdk_enabled,
                )
        except ControllerError as exc:
            return ControllerStatus(online=False, error=str(exc))

    async def upload_png(self, png: bytes) -> None:
        if (
            not 24 <= len(png) <= MAX_PNG_BYTES
            or not png.startswith(_PNG_HEADER)
            or struct.unpack_from(">II", png, 16) != SIGN_SIZE
        ):
            raise ControllerError("Controller upload requires a 320 × 160 PNG within 1 MiB.")
        async with self._connection(writing=True) as (session, _, _):
            # A distinct media name keeps the currently active program's file intact.
            filename = await session.push_png(png)
            self._program_timestamp = max(int(time.time()), self._program_timestamp + 1)
            reply = await self._apply(session, "AddProgram", _program(filename, self._program_timestamp))
            if reply.findall("files/file"):
                raise TransferUncertain("Controller acknowledged the program but reported unresolved media references.")

    async def set_brightness(self, percent: int) -> None:
        if type(percent) is not int or not 0 <= percent <= 100:
            raise ControllerError("Brightness must be a whole percentage from 0 to 100.")
        if percent == 0:
            raise UnsupportedOperation("The SDK's manual brightness range is 1–100%. Use display off to blank the sign.")
        async with self._connection(writing=True) as (session, _, _):
            original = await session.command("GetLuminancePloy")
            if _attr(original, "mode", "value") != "default":
                raise UnsupportedOperation("Controller uses a scheduled or sensor brightness policy.")
            if _integer(_attr(original, "default", "value"), 0, 100) is None:
                raise UnsupportedOperation("Controller did not return its current manual brightness.")
            policy = [ET.Element("mode", value="default"), ET.Element("default", value=str(percent))]
            for tag in ("sensor", "ploy"):
                child = original.find(tag)
                if child is not None:
                    policy.append(child)
            await self._apply(session, "SetLuminancePloy", *policy)

    async def set_power(self, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise ControllerError("Display power requires on or off.")
        async with self._connection(writing=True) as (session, _, _):
            state = await session.command("GetSwitchTime")
            if _boolean(_attr(state, "open", "enable")) is None:
                raise UnsupportedOperation("Controller did not return its screen switch settings.")
            await self._apply(session, "OpenScreen" if enabled else "CloseScreen")

    @staticmethod
    async def _apply(session: _SdkSession, method: str, *children: ET.Element) -> ET.Element:
        try:
            return await session.command(method, *children)
        except (ControllerUnavailable, _ProtocolError) as exc:
            raise TransferUncertain(
                f"The controller may have applied {method}, but its acknowledgement could not be verified."
            ) from exc
