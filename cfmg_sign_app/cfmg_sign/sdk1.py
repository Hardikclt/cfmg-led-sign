"""Read-only SDK 1.0 queries for the HD-C08L interface."""

import asyncio
import struct
from dataclasses import replace
from xml.etree import ElementTree as ET

from .controller import (
    _MAX_XML_BYTES,
    ControllerError,
    ControllerStatus,
    ControllerUnavailable,
    UnsupportedOperation,
    _attr,
    _integer,
    _SdkSession,
)

SDK1_PORT = 9527
_TRANSPORT = 0x01000009
_PROTOCOL = f"Huidu SDK 1.0 TCP (transport 0x{_TRANSPORT:08x})"
_READ_ONLY = "SDK 1.0 supports read-only discovery in this app."
_ZERO_STATUS = b"\0\0"
_REQUEST_ID = b"\0\0"
_RESPONSE_ID = b"\x01\0"
_READ_METHODS = frozenset({"GetDeviceInfo", "GetScreenInfo"})


async def _close_writer(writer: asyncio.StreamWriter, timeout: float) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), min(timeout, 2.0))
    except (OSError, TimeoutError):
        writer.transport.abort()
    except asyncio.CancelledError:
        writer.transport.abort()
        raise


async def _exchange(session: _SdkSession, command: int, payload: bytes, expected: bytes) -> None:
    await session._send(command, payload)
    if await session._receive(command + 1) != expected:
        raise ControllerError(f"The controller declined SDK 1.0 handshake or transfer step 0x{command:04x}.")


async def _read_xml(session: _SdkSession, method: str) -> ET.Element:
    if method not in _READ_METHODS:
        raise UnsupportedOperation(_READ_ONLY)
    request = (
        "<?xml version='1.0' encoding='utf-8'?>\n"
        '<sdk guid="##GUID">\n'
        f'    <in method="{method}"/>\n'
        "</sdk>"
    ).encode("ascii")
    # SDK 1.0 carries read-only XML in its content channel.
    # The SDK's separate program/file commands are outside this adapter.
    await _exchange(session, 0x0200, _REQUEST_ID + b"\0\0", _ZERO_STATUS)
    await _exchange(session, 0x0202, _REQUEST_ID + request, _ZERO_STATUS)
    await _exchange(session, 0x0204, _REQUEST_ID, _ZERO_STATUS)

    if await session._receive(0x0200) != _RESPONSE_ID + b"\0\0":
        raise ControllerError("The controller returned an unexpected SDK 1.0 reply header.")
    await session._send(0x0201, _ZERO_STATUS)
    data = bytearray()
    while True:
        command, payload = await session._receive_one_of((0x0202, 0x0204))
        if command == 0x0204:
            if payload != _RESPONSE_ID or not data:
                raise ControllerError("The controller returned an unexpected SDK 1.0 completion frame.")
            await session._send(0x0205, _ZERO_STATUS)
            break
        if not payload.startswith(_RESPONSE_ID) or len(payload) <= len(_RESPONSE_ID):
            raise ControllerError("The controller returned an invalid SDK 1.0 content fragment.")
        data.extend(payload[len(_RESPONSE_ID):])
        if len(data) > _MAX_XML_BYTES:
            raise ControllerError("The controller's SDK 1.0 reply exceeded the XML size limit.")
        await session._send(0x0203, _ZERO_STATUS)

    try:
        xml = data.decode("utf-8-sig")
        if "<!" in xml:
            raise ValueError("Unexpected XML declaration")
        root = ET.fromstring(xml)
    except (ET.ParseError, ValueError) as exc:
        raise ControllerError("The controller returned invalid SDK 1.0 XML.") from exc
    replies = root.findall("out")
    if root.tag != "sdk" or len(replies) != 1 or replies[0].get("method") != method:
        raise ControllerError(f"The controller did not return an SDK 1.0 {method} response.")
    if replies[0].get("result") != "kSuccess":
        raise ControllerError(f"The controller did not acknowledge SDK 1.0 {method}.")
    return replies[0]


class Sdk1Controller:
    """Use a short-lived exclusive SDK 1.0 session for identity discovery."""

    def __init__(
        self, host: str, port: int = SDK1_PORT, *, timeout: float = 5.0, retries: int = 0,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.retries = retries
        self._lock = asyncio.Lock()

    async def status(self) -> ControllerStatus:
        async with self._lock:
            for attempt in range(self.retries + 1):
                try:
                    return await self._status_once()
                except ControllerUnavailable as exc:
                    if attempt == self.retries:
                        return ControllerStatus(online=False, detail=_READ_ONLY, error=str(exc))
                    await asyncio.sleep(min(0.25 * (attempt + 1), 1))
        raise ControllerUnavailable("SDK 1.0 discovery retries exhausted.")

    async def _status_once(self) -> ControllerStatus:
        status, info = await self._request_once("GetDeviceInfo")
        if info is None:
            return status
        hardware = _attr(info, "version", "hardware")
        model = _attr(info, "device", "model") or hardware
        firmware = _attr(info, "version", "app")
        device_id = _attr(info, "device", "id")
        width = _integer(_attr(info, "screen", "width"), 1, 65535)
        height = _integer(_attr(info, "screen", "height"), 1, 65535)
        return replace(
            status,
            model=model,
            hardware=hardware,
            firmware=firmware,
            device_id=device_id,
            width=width,
            height=height,
            read_queries=("GetDeviceInfo",),
            error=None if all((model, firmware, device_id, width, height)) else "SDK 1.0 identity is incomplete.",
        )

    async def current_program_name(self) -> str | None:
        """Read the controller-reported program name in a separate session."""
        async with self._lock:
            return await self._current_program_once()

    async def _current_program_once(self) -> str | None:
        status, info = await self._request_once("GetScreenInfo")
        if info is None:
            raise ControllerError(status.error or "SDK 1.0 GetScreenInfo did not complete.")
        names = info.findall("programName")
        if len(names) != 1 or "value" not in names[0].attrib:
            raise ControllerError("The controller returned an invalid SDK 1.0 current program name field.")
        return names[0].attrib["value"] or None

    async def _request_once(self, method: str) -> tuple[ControllerStatus, ET.Element | None]:
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout)
        except (TimeoutError, OSError) as exc:
            raise ControllerUnavailable("Could not connect to the sign's SDK 1.0 port.") from exc

        status = ControllerStatus(online=False, detail=_READ_ONLY)
        try:
            async with asyncio.timeout(self.timeout):
                session = _SdkSession(reader, writer, self.timeout)
                version = struct.pack("<I", _TRANSPORT)
                await _exchange(session, 0x000B, version, version)
                status = replace(status, online=True, protocol=_PROTOCOL)
                await _exchange(session, 0x0300, b"", b"\0\0\0\0")
                await _exchange(session, 0x040A, b"", b"\0")
                return status, await _read_xml(session, method)
        except (TimeoutError, ControllerUnavailable) as exc:
            message = "The SDK 1.0 session did not complete. Close HDPlayer or other SDK 1.0 clients and retry."
            if status.online:
                return replace(status, error=message), None
            raise ControllerUnavailable(message) from exc
        except ControllerError as exc:
            return replace(status, error=str(exc)), None
        finally:
            await _close_writer(writer, self.timeout)

    async def upload_png(self, png: bytes) -> None:
        raise UnsupportedOperation(_READ_ONLY)

    async def set_brightness(self, percent: int) -> None:
        raise UnsupportedOperation(_READ_ONLY)

    async def set_power(self, enabled: bool) -> None:
        raise UnsupportedOperation(_READ_ONLY)
