import asyncio
import hashlib
import random
import struct
import unittest
import zlib
from xml.etree import ElementTree as ET

from cfmg_sign.controller import ControllerError, HuiduController, TransferUncertain, UnsupportedOperation
from cfmg_sign.discovery import query_udp_identity

SESSION = "1234567890abcdef1234567890abcdef"
MODEL = "HD-MOCK"
DEVICE_ID = "MOCK-D00-12345"
FIRMWARE = "7.10.99.9"


def png_image() -> bytes:
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    rgb = random.Random(2)
    rows = b"".join(b"\0" + rgb.randbytes(960) for _ in range(160))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 320, 160, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


class MockController:
    def __init__(self):
        self.frames = []
        self.commands = []
        self.width = 320
        self.firmware = FIRMWARE
        self.manual = True
        self.schedule = False
        self.file_end_result = 0
        self.file_offset = 0
        self.file_size = 0
        self.file_type = None
        self.file_name = None
        self.file_checksum = None
        self.file_data = bytearray()
        self.program_ack = "success"
        self.brightness_reply = "kSuccess"
        self.bad_device_info_offset = False
        self.empty_device_info = False

    async def connection(self, reader, writer):
        try:
            while True:
                length, frame = struct.unpack("<HH", await reader.readexactly(4))
                payload = await reader.readexactly(length - 4)
                self.frames.append(frame)
                if frame == 0x2001:
                    self.reply(writer, 0x2002, struct.pack("<IH", 0x01000005, 0))
                elif frame == 0x2003:
                    _, offset = struct.unpack_from("<II", payload)
                    assert offset == 0
                    root = ET.fromstring(payload[8:])
                    command = root.find("in")
                    self.commands.append(command)
                    method = command.get("method")
                    assert root.get("guid") == ("##GUID" if method == "GetIFVersion" else SESSION)
                    if method == "AddProgram" and self.program_ack == "lost":
                        return
                    self.xml_reply(writer, method)
                elif frame == 0x8001:
                    checksum, self.file_size, self.file_type = struct.unpack_from("<33sQH", payload)
                    self.file_checksum = checksum.rstrip(b"\0").decode()
                    self.file_name = payload[43:].rstrip(b"\0").decode()
                    self.reply(writer, 0x8002, struct.pack("<HQ", 0, self.file_offset))
                elif frame == 0x8003:
                    self.file_data.extend(payload)
                    self.reply(writer, 0x8004, struct.pack("<H", 0))
                elif frame == 0x8005:
                    self.reply(writer, 0x8006, struct.pack("<H", self.file_end_result))
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    @staticmethod
    def reply(writer, command, payload):
        writer.write(struct.pack("<HH", len(payload) + 4, command) + payload)

    def xml_reply(self, writer, method):
        result = "kSuccess"
        if method == "GetIFVersion":
            content = '<version value="1000000"/>'
        elif method == "GetDeviceInfo":
            content = (
                f'<device id="{DEVICE_ID}" model="{MODEL}"/>'
                f'<version app="{self.firmware}"/><screen width="{self.width}" height="160"/>'
            )
        elif method == "GetLuminancePloy":
            result = self.brightness_reply
            mode = "default" if self.manual else "sensor"
            content = f'<mode value="{mode}"/><default value="55"/><sensor min="5" max="92" time="15"/>'
        elif method == "GetSwitchTime":
            schedule = str(self.schedule).lower()
            content = f'<open enable="true"/><ploy enable="{schedule}"/>'
        elif method == "GetHttpApiEnable":
            content = '<func enable="false"/>'
        else:
            content = ""

        guid = SESSION
        if method == "AddProgram" and self.program_ack == "wrong_method":
            method = "GetDeviceInfo"
        elif method == "AddProgram" and self.program_ack == "wrong_session":
            guid = "different-session"
        elif method == "AddProgram" and self.program_ack == "rejected":
            result = "kInvalidParam"
        elif method == "AddProgram" and self.program_ack == "missing_media":
            content = '<files><file name="cfmg.png" result="kFileNotFound"/></files>'

        if method == "GetDeviceInfo" and self.empty_device_info:
            xml = f'<sdk guid="{guid}"><out method="{method}"/></sdk>'.encode()
        else:
            xml = f'<sdk guid="{guid}"><out method="{method}" result="{result}">{content}</out></sdk>'.encode()
        pivot = len(xml) // 2
        self.reply(writer, 0x2004, struct.pack("<II", len(xml), 0) + xml[:pivot])
        offset = pivot + 1 if method == "GetDeviceInfo" and self.bad_device_info_offset else pivot
        self.reply(writer, 0x2004, struct.pack("<II", len(xml), offset) + xml[pivot:])

    @property
    def methods(self):
        return [command.get("method") for command in self.commands]


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mock = MockController()
        self.server = await asyncio.start_server(self.mock.connection, "127.0.0.1", 0)
        self.addAsyncCleanup(self.server.wait_closed)
        self.addCleanup(self.server.close)
        self.port = self.server.sockets[0].getsockname()[1]

    def controller(self, write_enabled=True, **kwargs):
        options = {"expected_model": MODEL, "expected_firmware": FIRMWARE, "expected_device_id": DEVICE_ID}
        options.update(kwargs)
        return HuiduController("127.0.0.1", self.port, timeout=1, retries=0, write_enabled=write_enabled, **options)

    async def test_discovery_uses_only_allowlisted_read_operations(self):
        controller = self.controller(write_enabled=False)
        status = await controller.status()
        self.assertTrue(status.online)
        self.assertEqual((status.model, status.firmware, status.device_id), (MODEL, FIRMWARE, DEVICE_ID))
        self.assertEqual((status.width, status.height, status.brightness, status.powered), (320, 160, 55, None))
        self.assertIn("1000000", status.protocol)
        self.assertEqual(status.capabilities, frozenset())
        self.assertEqual(self.mock.methods, ["GetIFVersion", "GetDeviceInfo", "GetLuminancePloy", "GetSwitchTime"])
        self.assertEqual(self.mock.frames, [0x2001, 0x2003, 0x2003, 0x2003, 0x2003])
        with self.assertRaises(UnsupportedOperation):
            await controller.upload_png(png_image())
        self.assertEqual(len(self.mock.frames), 5)

    async def test_write_gate_checks_approved_identity_firmware_and_size(self):
        async def assert_denied(**options):
            with self.assertRaises(UnsupportedOperation):
                await self.controller(**options).upload_png(png_image())

        await assert_denied(expected_model="another model")
        await assert_denied(expected_firmware="another firmware")
        await assert_denied(expected_device_id="another device")
        await assert_denied(expected_device_id=None)
        await assert_denied(expected_firmware=None)
        self.mock.width = 300
        await assert_denied()
        self.assertEqual(set(self.mock.frames), {0x2001, 0x2003})
        self.assertEqual(set(self.mock.methods), {"GetIFVersion", "GetDeviceInfo"})

    async def test_rejects_malformed_reply_fragments(self):
        self.mock.bad_device_info_offset = True
        status = await self.controller().status()
        self.assertFalse(status.online)
        self.assertIn("inconsistent SDK reply fragments", status.error)
        self.assertEqual(self.mock.methods, ["GetIFVersion", "GetDeviceInfo"])

    async def test_empty_identity_reports_protocol_but_cannot_enable_writes(self):
        self.mock.empty_device_info = True
        controller = self.controller()
        status = await controller.status()
        self.assertTrue(status.online)
        self.assertIn("interface 1000000", status.protocol)
        self.assertIsNone(status.model)
        self.assertIsNone(status.firmware)
        self.assertIn("without a result or data", status.error)
        self.assertEqual(status.read_queries, ("GetIFVersion", "GetHttpApiEnable", "GetLuminancePloy", "GetSwitchTime"))
        self.assertIs(status.http_sdk_enabled, False)
        self.assertEqual(status.capabilities, set())
        with self.assertRaises(UnsupportedOperation):
            await controller.upload_png(png_image())
        self.assertNotIn(0x8001, self.mock.frames)

    async def test_upload_waits_for_media_and_program_acknowledgements(self):
        png = png_image()
        self.mock.file_offset = 97
        await self.controller().upload_png(png)
        self.assertEqual(self.mock.file_size, len(png))
        self.assertEqual(self.mock.file_type, 0)
        self.assertEqual(self.mock.file_checksum, hashlib.md5(png, usedforsecurity=False).hexdigest())
        self.assertEqual(self.mock.file_data, png[97:])
        self.assertEqual(self.mock.methods, ["GetIFVersion", "GetDeviceInfo", "AddProgram"])
        program = self.mock.commands[-1]
        area = program.find("screen/program/area")
        self.assertEqual(area.find("rectangle").attrib, {"x": "0", "y": "0", "width": "320", "height": "160"})
        self.assertEqual(area.find("resources/image/file").get("name"), self.mock.file_name)
        self.assertEqual(self.mock.frames[-2:], [0x8005, 0x2003])

    async def test_rejected_media_is_never_activated(self):
        self.mock.file_end_result = 9
        with self.assertRaisesRegex(ControllerError, "media completion"):
            await self.controller().upload_png(png_image())
        self.assertNotIn("AddProgram", self.mock.methods)

    async def test_rejected_program_is_distinct_from_media_success(self):
        self.mock.program_ack = "rejected"
        with self.assertRaisesRegex(ControllerError, "rejected AddProgram"):
            await self.controller().upload_png(png_image())
        self.assertEqual(self.mock.frames[-2:], [0x8005, 0x2003])

    async def test_program_ack_must_match_command_and_session(self):
        for malformed in ("wrong_method", "wrong_session", "lost", "missing_media"):
            with self.subTest(malformed=malformed):
                self.mock.program_ack = malformed
                with self.assertRaises(TransferUncertain):
                    await self.controller().upload_png(png_image())
        self.assertEqual(self.mock.methods.count("AddProgram"), 4)

    async def test_brightness_preserves_existing_policy(self):
        controller = self.controller()
        await controller.set_brightness(67)
        change = self.mock.commands[-1]
        self.assertEqual(change.get("method"), "SetLuminancePloy")
        self.assertEqual(change.find("default").get("value"), "67")
        self.assertEqual(change.find("sensor").attrib, {"min": "5", "max": "92", "time": "15"})
        self.mock.manual = False
        with self.assertRaises(UnsupportedOperation):
            await controller.set_brightness(80)
        with self.assertRaises(UnsupportedOperation):
            await controller.set_brightness(0)
        self.assertEqual(self.mock.methods.count("SetLuminancePloy"), 1)

    async def test_optional_capabilities_depend_on_readback(self):
        self.mock.brightness_reply = "kUnsupportMethod"
        self.mock.schedule = True
        controller = self.controller()
        status = await controller.status()
        self.assertTrue(status.online)
        self.assertIsNone(status.brightness)
        self.assertIsNone(status.powered)
        self.assertEqual(status.capabilities, {"power", "upload"})
        await controller.set_power(False)
        self.assertEqual(self.mock.methods[-2:], ["GetSwitchTime", "CloseScreen"])


class UdpIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_targeted_udp_identity(self):
        requests = []
        response = struct.pack("<IH15sI", 0x01000005, 0x1002, DEVICE_ID.encode(), 7)

        class Peer(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                requests.append(data)
                self.transport.sendto(response, addr)

        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(Peer, local_addr=("127.0.0.1", 0))
        self.addCleanup(transport.close)
        port = transport.get_extra_info("sockname")[1]
        result = await query_udp_identity("127.0.0.1", port, 1.0)
        self.assertEqual(requests, [struct.pack("<IH", 0x01000005, 0x1001)])
        self.assertEqual(result, {"device_id": DEVICE_ID, "config_change_counter": 7})


if __name__ == "__main__":
    unittest.main()
