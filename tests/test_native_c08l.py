import asyncio
import hashlib
import re
import struct
from io import BytesIO
from random import Random
from xml.etree import ElementTree as ET

import pytest
from PIL import Image

from cfmg_sign.controller import ControllerError, TransferUncertain, UnsupportedOperation
from cfmg_sign.images import SIGN_SIZE
from cfmg_sign.native_c08l import (
    NATIVE_C08L_FIRMWARE,
    NATIVE_C08L_HARDWARE,
    NATIVE_C08L_MODEL,
    NativeC08LController,
    _make_program,
)

HEADER = struct.Struct("<HH")
VERSION = struct.pack("<I", 0x01000009)
ZERO = b"\0" * 4
LOOPBACK = "127.0.0.1"
DEVICE_ID = "SIMULATOR-01"


def png() -> bytes:
    with BytesIO() as output:
        # Enough entropy to exercise the native chunk window.
        pixels = Random(5).randbytes(SIGN_SIZE[0] * SIGN_SIZE[1] * 3)
        Image.frombytes("RGB", SIGN_SIZE, pixels).save(output, "PNG")
        return output.getvalue()


class LoopbackC08L:
    def __init__(self, fault=None):
        self.fault = fault
        self.scene = "Existing scene"
        self.inventory = {"1" * 32}
        self.assets: list[dict[str, bytes]] = []
        self.commands = []
        self.reads = []
        self.publish_sessions = 0
        self.errors = []
        self.handlers = set()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, LOOPBACK, 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()
        await self.server.wait_closed()
        if self.handlers:
            await asyncio.wait_for(asyncio.gather(*self.handlers), 2)
        assert not self.errors

    def controller(self, **overrides):
        options = {
            "timeout": 2, "retries": 2, "write_enabled": True, "expected_model": NATIVE_C08L_MODEL,
            "expected_firmware": NATIVE_C08L_FIRMWARE, "expected_device_id": DEVICE_ID,
        }
        return NativeC08LController(LOOPBACK, self.port, **(options | overrides))

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.handlers.add(task)

        async def read():
            size, opcode = HEADER.unpack(await reader.readexactly(HEADER.size))
            assert 4 <= size <= 9216
            data = await reader.readexactly(size - HEADER.size)
            self.commands.append(opcode)
            return opcode, data

        async def expect(opcode, payload=None):
            actual, data = await read()
            assert actual == opcode
            if payload is not None:
                assert data == payload
            return data

        async def reply(opcode, data=b""):
            writer.write(HEADER.pack(HEADER.size + len(data), opcode) + data)
            await writer.drain()

        try:
            await expect(0x000B, VERSION)
            await reply(0x000C, VERSION)
            command, payload = await read()
            if command == 0x0300:
                assert payload == b""
                await self.sdk_read(expect, reply)
            else:
                assert (command, payload) == (0x0730, struct.pack("<II", 2, 0))
                await self.native_write(read, expect, reply)
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass  # The client closes on any rejected response.
        except (AssertionError, ET.ParseError) as exc:
            self.errors.append(exc)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):
                pass
            self.handlers.discard(task)

    async def sdk_read(self, expect, reply):
        await reply(0x0301, ZERO)
        await expect(0x040A, b"")
        await reply(0x040B, b"\0")
        await expect(0x0200, ZERO)
        await reply(0x0201, b"\0\0")
        request = await expect(0x0202)
        assert request[:2] == b"\0\0"
        method = ET.fromstring(request[2:]).find("in").attrib["method"]
        self.reads.append(method)
        await reply(0x0203, b"\0\0")
        await expect(0x0204, b"\0\0")
        await reply(0x0205, b"\0\0")
        response = ET.Element("sdk", guid="##GUID")
        out = ET.SubElement(response, "out", method=method, result="kSuccess")
        if method == "GetDeviceInfo":
            device_id = "OTHER" if self.fault == "post_identity" and self.assets else DEVICE_ID
            ET.SubElement(out, "device", id=device_id, model=NATIVE_C08L_MODEL)
            ET.SubElement(out, "version", app=NATIVE_C08L_FIRMWARE, hardware=NATIVE_C08L_HARDWARE)
            ET.SubElement(out, "screen", width="320", height="160")
        else:
            assert method == "GetScreenInfo"
            ET.SubElement(out, "programName", value=self.scene)
        await reply(0x0200, b"\x01\0\0\0")
        await expect(0x0201, b"\0\0")
        await reply(0x0202, b"\x01\0" + ET.tostring(response))
        await expect(0x0203, b"\0\0")
        await reply(0x0204, b"\x01\0")
        await expect(0x0205, b"\0\0")

    async def native_write(self, read, expect, reply):
        self.publish_sessions += 1
        if self.fault == "admin":
            await reply(0x0731, b"\x01\0")
            return
        await reply(0x0731, b"\0\0")
        info = await expect(0x0410)
        assert info.endswith(b"\0") and len(info[:-1].split(b",")) == 19
        await reply(0x0411, b"\0\0")
        await expect(0x000D, b"")
        if self.fault == "update_project":
            await reply(0x000E, b"\x01\0\0\0")
            return
        await reply(0x000E, ZERO)
        await expect(0x040A, b"")
        await reply(0x040B, b"\0")
        size, reserved = struct.unpack("<II", await expect(0x000F))
        assert reserved == 0
        await reply(0x0010, b"\x01\0\0\0")
        await expect(0x0011, b"")
        await reply(0x0012, "\0".join(sorted(self.inventory)).encode("ascii") + b"\0")
        await expect(0x0011, b"")
        await reply(0x0012, b"\0")
        await expect(0x0013, b"")
        if self.fault == "resume":
            await reply(0x0014, struct.pack("<Q", 4096) + b"partial.png\0")
            return
        await reply(0x0014, b"\0" * 9)

        staged = {}
        for suffix in ("png", "boo"):
            filename = (await expect(0x0017)).rstrip(b"\0").decode("ascii")
            assert filename.endswith(f".{suffix}")
            assert filename[:32] not in self.inventory
            await reply(0x0018, ZERO)
            chunks = bytearray()
            while True:
                opcode, data = await read()
                if opcode == 0x001B:
                    assert not data
                    break
                assert opcode == 0x0019 and data
                if self.fault == "file":
                    await reply(0x001A, b"\x01\0\0\0")
                    return
                chunks.extend(data)
                await reply(0x001A, ZERO)
            assert hashlib.md5(chunks, usedforsecurity=False).hexdigest() == filename[:32]
            staged[filename] = bytes(chunks)
            await reply(0x001C, ZERO)
        assert sum(map(len, staged.values())) == size
        await expect(0x001D, b"")
        await reply(0x001E)
        await expect(0x001F, b"")
        project = ET.fromstring(staged[filename])
        name = project.find("Node/Attribute[@Name='__NAME__']").text
        self.assets.append(staged)
        self.inventory.update(asset_name[:32] for asset_name in staged)
        if self.fault != "old_scene":
            self.scene = name
        if self.fault != "lost_ack":
            await reply(0x0020)


def test_generic_program_uses_relative_content_addresses_and_preserves_pixels():
    original = png()
    first = _make_program(original, DEVICE_ID)
    second = _make_program(original, DEVICE_ID)
    assert first.name != second.name
    assert re.fullmatch(r"CFMG-[0-9a-f]{12}", first.name)
    assert len(first.name) <= 18
    assert first.assets[0][0] != second.assets[0][0]
    png_name, output = first.assets[0]
    _, boo = first.assets[1]
    with Image.open(BytesIO(original)) as before, Image.open(BytesIO(output)) as after:
        assert before.convert("RGBA").tobytes() == after.tobytes()
        assert after.info["CFMGScene"] == first.name
    root = ET.fromstring(boo)
    assert root.find("List[@Name='communication']/ListItem").get("id") == DEVICE_ID
    assert root.find("Node/Attribute[@Name='__NAME__']").text == first.name
    photo = root.find("Node/Node/Node")
    assert photo.find("Attribute[@Name='ConvertImage']").text == png_name
    assert photo.find("Attribute[@Name='PreloadFilePath']").text == png_name
    assert photo.find("List/ListItem").attrib == {"FileKey": "Photo", "MD5": png_name[:32], "FileName": png_name}


def test_native_uploads_repeat_without_removing_existing_files_and_verify_fresh_scene():
    async def run():
        async with LoopbackC08L() as device:
            controller = device.controller()
            assert (await controller.status()).capabilities == frozenset({"upload"})
            raw = png()
            await controller.upload_png(raw)
            first_scene = device.scene
            await controller.upload_png(raw)
            assert first_scene != device.scene
            assert device.publish_sessions == 2
            assert len(device.assets) == 2
            assert set(device.assets[0]).isdisjoint(device.assets[1])
            assert "1" * 32 in device.inventory
            assert 0x0015 not in device.commands
            assert device.commands.count(0x0019) > 6
            phases = ["GetDeviceInfo", "GetScreenInfo", "GetDeviceInfo", "GetScreenInfo"]
            assert device.reads == ["GetDeviceInfo", *phases, *phases]

    asyncio.run(run())


def test_native_rejects_disabled_writes_and_wrong_identity_before_native_session():
    async def run():
        async with LoopbackC08L() as device:
            controller = device.controller(write_enabled=False)
            with pytest.raises(UnsupportedOperation, match="disabled"):
                await controller.upload_png(png())
            assert device.commands == []
            controller = device.controller(expected_device_id="OTHER")
            assert not (await controller.status()).capabilities
            with pytest.raises(UnsupportedOperation, match="identity"):
                await controller.upload_png(png())
            assert device.publish_sessions == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    ("fault", "error", "no_command"),
    [
        ("admin", ControllerError, 0x000D),
        ("update_project", TransferUncertain, 0x0017),
        ("resume", TransferUncertain, 0x0017),
        ("file", TransferUncertain, 0x001D),
        ("lost_ack", TransferUncertain, None),
        ("old_scene", TransferUncertain, None),
        ("post_identity", TransferUncertain, None),
    ],
)
def test_native_failures_preserve_uncertainty_and_never_retry(fault, error, no_command):
    async def run():
        async with LoopbackC08L(fault=fault) as device:
            with pytest.raises(error) as caught:
                await device.controller().upload_png(png())
            assert type(caught.value) is error
            if fault == "resume":
                assert "pending transfer" in str(caught.value)
                assert "Resolve the pending transfer" in str(caught.value)
                assert "partial.png" not in str(caught.value)
            assert device.publish_sessions == 1
            assert 0x0015 not in device.commands
            if no_command is not None:
                assert no_command not in device.commands
            else:
                assert device.commands.count(0x001F) == 1
            if fault in {"post_identity", "lost_ack"}:
                assert device.reads.count("GetScreenInfo") == 1

    asyncio.run(run())
