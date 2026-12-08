import asyncio
import struct
import unittest
from argparse import Namespace
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree as ET

from cfmg_sign.controller import ControllerError, UnsupportedOperation
from cfmg_sign.discovery import _discover
from cfmg_sign.sdk1 import Sdk1Controller, _close_writer

HEADER = struct.Struct("<HH")
ZERO_STATUS = struct.pack("<H", 0)
VERSION = struct.pack("<I", 0x01000009)
PROGRAM_NAME_FIELD = '<programName value="Fixture café"/>'.encode()
DEVICE_INFO = (
    b'<sdk guid="##GUID"><out method="GetDeviceInfo" result="kSuccess">'
    b'<device id="MOCK-01-00001" model="MockBox" name="BoxPlayer"/>'
    b'<version app="7.11.5.0" hardware="HD-MOCK-V1.X"/>'
    b'<screen width="320" height="160"/>'
    b'</out></sdk>'
)
SCREEN_INFO = (
    b'<sdk guid="##GUID"><out method="GetScreenInfo" result="kSuccess">'
    b'<index value="0"/><width value="320"/><height value="160"/>'
    + PROGRAM_NAME_FIELD
    + b'</out></sdk>'
)


class Sdk1ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_socket_close_aborts_transport(self):
        async def stalled():
            await asyncio.Event().wait()

        writer = Mock(wait_closed=AsyncMock(side_effect=stalled))
        await asyncio.wait_for(_close_writer(writer, timeout=0.01), timeout=0.5)
        writer.close.assert_called_once_with()
        writer.wait_closed.assert_awaited_once_with()
        writer.transport.abort.assert_called_once_with()

    async def asyncSetUp(self):
        self.acknowledgement = ZERO_STATUS
        self.connections = 0
        self.request_xml = None
        self.request_methods = []
        self.screen_fragments = (SCREEN_INFO,)
        self.split_tcp = False
        self.finished = asyncio.Event()
        self.fixture_error = None
        self.server = await asyncio.start_server(self._controller, "127.0.0.1", 0)
        self.addAsyncCleanup(self.server.wait_closed)
        self.addCleanup(self.server.close)
        port = self.server.sockets[0].getsockname()[1]
        self.client = Sdk1Controller("127.0.0.1", port, timeout=1.0, retries=0)

    async def _controller(self, reader, writer):
        self.connections += 1

        async def receive(command, expected_payload=None):
            size, received_command = HEADER.unpack(await reader.readexactly(HEADER.size))
            self.assertGreaterEqual(size, HEADER.size)
            self.assertEqual(received_command, command)
            payload = await reader.readexactly(size - HEADER.size)
            if expected_payload is not None:
                self.assertEqual(payload, expected_payload)
            return payload

        async def send(command, payload):
            header = HEADER.pack(HEADER.size + len(payload), command)
            packet = header + payload
            if self.split_tcp and command == 0x0202:
                writer.write(packet[:2])
                await writer.drain()
                await asyncio.sleep(0.001)
                packet = packet[2:]
            writer.write(packet)
            await writer.drain()

        try:
            await receive(0x000B, VERSION)
            await send(0x000C, VERSION)
            await receive(0x0300, b"")
            await send(0x0301, b"\0" * 4)
            await receive(0x040A, b"")
            await send(0x040B, b"\0")

            await receive(0x0200, struct.pack("<I", 0))
            await send(0x0201, self.acknowledgement)
            if self.acknowledgement != ZERO_STATUS:
                self.assertEqual(await reader.read(), b"")
                return

            data = await receive(0x0202)
            self.assertEqual(data[:2], struct.pack("<H", 0))
            self.request_xml = ET.fromstring(data[2:])
            requests = [element.get("method") for element in self.request_xml]
            self.assertIn(requests, (["GetDeviceInfo"], ["GetScreenInfo"]))
            self.request_methods.extend(requests)
            await send(0x0203, ZERO_STATUS)
            await receive(0x0204, struct.pack("<H", 0))
            await send(0x0205, ZERO_STATUS)

            await send(0x0200, struct.pack("<I", 1))
            await receive(0x0201, ZERO_STATUS)
            fragments = self.screen_fragments if requests == ["GetScreenInfo"] else (DEVICE_INFO,)
            for fragment in fragments:
                await send(0x0202, struct.pack("<H", 1) + fragment)
                await receive(0x0203, ZERO_STATUS)
            await send(0x0204, struct.pack("<H", 1))
            await receive(0x0205, ZERO_STATUS)
        except (AssertionError, asyncio.IncompleteReadError, ET.ParseError, OSError, struct.error) as exc:
            self.fixture_error = exc
        finally:
            writer.close()
            await writer.wait_closed()
            self.finished.set()

    async def _assert_exchange_finished(self):
        await asyncio.wait_for(self.finished.wait(), 2.0)
        if self.fixture_error is not None:
            raise self.fixture_error

    async def test_status_uses_only_get_device_info_and_reports_identity(self):
        status = await self.client.status()
        await self._assert_exchange_finished()

        self.assertTrue(status.online)
        self.assertIn("SDK 1.0", status.protocol)
        self.assertIsNone(status.error)
        self.assertEqual(status.model, "MockBox")
        self.assertEqual(status.hardware, "HD-MOCK-V1.X")
        self.assertEqual(status.device_id, "MOCK-01-00001")
        self.assertEqual(status.firmware, "7.11.5.0")
        self.assertEqual((status.width, status.height), (320, 160))
        self.assertEqual(status.read_queries, ("GetDeviceInfo",))
        self.assertIsNone(status.current_program_name)
        self.assertEqual(status.capabilities, frozenset())
        self.assertEqual(self.request_xml.tag, "sdk")
        self.assertEqual(self.request_xml.get("guid"), "##GUID")
        self.assertEqual([child.attrib for child in self.request_xml], [{"method": "GetDeviceInfo"}])
        self.assertEqual([child.tag for child in self.request_xml], ["in"])

    async def test_current_program_parses_fragmented_sdk_and_tcp_reply(self):
        split = SCREEN_INFO.index("é".encode()) + 1
        self.screen_fragments = (SCREEN_INFO[:split], SCREEN_INFO[split:])
        self.split_tcp = True

        self.assertEqual(await self.client.current_program_name(), "Fixture café")
        await self._assert_exchange_finished()
        self.assertEqual(self.connections, 1)
        self.assertEqual([child.attrib for child in self.request_xml], [{"method": "GetScreenInfo"}])

    async def test_current_program_rejects_a_reply_to_a_different_method(self):
        self.screen_fragments = (DEVICE_INFO,)

        with self.assertRaisesRegex(ControllerError, "GetScreenInfo response"):
            await self.client.current_program_name()
        await self._assert_exchange_finished()

    async def test_current_program_requires_a_name_field_with_a_value(self):
        for field in (b"", b"<programName/>"):
            with self.subTest(field=field):
                self.finished.clear()
                self.screen_fragments = (SCREEN_INFO.replace(PROGRAM_NAME_FIELD, field),)
                with self.assertRaisesRegex(ControllerError, "invalid SDK 1.0 current program name field"):
                    await self.client.current_program_name()
                await self._assert_exchange_finished()

    async def test_current_program_accepts_explicit_empty_name(self):
        self.screen_fragments = (SCREEN_INFO.replace(PROGRAM_NAME_FIELD, b'<programName value=""/>'),)

        self.assertIsNone(await self.client.current_program_name())
        await self._assert_exchange_finished()

    async def test_opt_in_discovery_keeps_identity_when_program_read_fails(self):
        self.screen_fragments = (DEVICE_INFO,)
        arguments = Namespace(
            protocol="sdk1", host=self.client.host, port=self.client.port, timeout=1.0,
            current_program=True, udp_identity=False,
        )

        result, success = await _discover(arguments)

        self.assertFalse(success)
        self.assertTrue(result["online"])
        self.assertEqual(self.connections, 2)
        self.assertEqual(self.request_methods, ["GetDeviceInfo", "GetScreenInfo"])
        self.assertEqual(result["model"], "MockBox")
        self.assertEqual(result["read_queries"], ("GetDeviceInfo",))
        self.assertIsNone(result["error"])
        self.assertIsNone(result["current_program_name"])
        self.assertIn("GetScreenInfo response", result["current_program_error"])

    async def test_negative_transport_ack_never_yields_identity(self):
        self.acknowledgement = struct.pack("<H", 1)
        status = await self.client.status()
        await self._assert_exchange_finished()

        self.assertTrue(status.online)
        self.assertIn("SDK 1.0", status.protocol)
        self.assertIsNone(status.model)
        self.assertEqual(status.read_queries, ())
        self.assertEqual(status.capabilities, frozenset())
        self.assertTrue(status.error)
        self.assertIsNone(self.request_xml)

    async def test_writes_are_rejected_before_opening_a_socket(self):
        with self.assertRaises(UnsupportedOperation):
            await self.client.upload_png(b"image data")
        with self.assertRaises(UnsupportedOperation):
            await self.client.set_brightness(50)
        with self.assertRaises(UnsupportedOperation):
            await self.client.set_power(False)
        self.assertEqual(self.connections, 0)


if __name__ == "__main__":
    unittest.main()
