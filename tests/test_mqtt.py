import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from cfmg_sign.mqtt import (
    ACTOR,
    AVAILABILITY,
    BRIGHTNESS,
    CONTROLLER_AVAILABILITY,
    IMAGE,
    POWER,
    RESULT,
    STATE,
    MqttSettings,
    discovery_messages,
    execute_command,
    run_mqtt,
    state_payload,
)
from cfmg_sign.service import SignError, Status


class MqttDiscoveryTests(unittest.TestCase):
    def test_configuration_only_enables_verified_controls(self):
        messages = discovery_messages("ha", frozenset({"brightness"}))
        number = json.loads(messages["ha/number/cfmg_led_sign/brightness/config"])
        self.assertEqual(number["command_topic"], BRIGHTNESS)
        self.assertEqual(number["availability_mode"], "all")
        self.assertEqual(number["availability"], [{"topic": AVAILABILITY}, {"topic": CONTROLLER_AVAILABILITY}])
        self.assertFalse(number["retain"])
        self.assertFalse(number["optimistic"])
        self.assertEqual(number["min"], 1)
        self.assertEqual(messages["ha/switch/cfmg_led_sign/power/config"], "")
        timestamp = json.loads(messages["ha/sensor/cfmg_led_sign/last_upload/config"])
        self.assertEqual(timestamp["device_class"], "timestamp")
        self.assertEqual(timestamp["state_topic"], STATE)

    def test_offline_snapshot_preserves_last_upload_and_unknown_power(self):
        upload = SimpleNamespace(timestamp="2026-12-06T20:00:00+00:00", actor="Guild operator")
        payload = json.loads(state_payload(Status(online=False, last_upload=upload, error="Timeout")))
        self.assertEqual(payload["online"], "OFF")
        self.assertEqual(payload["problem"], "ON")
        self.assertEqual(payload["power"], "None")
        self.assertEqual(payload["last_upload"], upload.timestamp)
        self.assertEqual(payload["last_author"], upload.actor)


class MqttCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.settings = MqttSettings(host="private-broker", image_dir=self.directory, max_image_bytes=12)
        self.service = SimpleNamespace(
            set_brightness=AsyncMock(),
            set_power=AsyncMock(),
            upload_image=AsyncMock(return_value=SimpleNamespace(id=23)),
        )

    async def test_valid_controls_and_sign_rejection(self):
        available = frozenset({"brightness", "power"})
        self.assertTrue((await execute_command(self.settings, self.service, BRIGHTNESS, b"70", available))["ok"])
        self.service.set_brightness.assert_awaited_once_with(70, ACTOR)
        self.service.set_power.side_effect = SignError("Controller rejected the power command.")
        result = await execute_command(self.settings, self.service, POWER, b"OFF", available)
        self.service.set_power.assert_awaited_once_with(False, ACTOR)
        self.assertEqual(result, {"operation": "power", "ok": False, "error": "Controller rejected the power command."})

    async def test_invalid_and_unsupported_controls_do_not_reach_service(self):
        available = frozenset({"brightness"})
        for invalid in (b"101", b"-1", b"5.2", b"\xff"):
            with self.subTest(invalid=invalid):
                result = await execute_command(self.settings, self.service, BRIGHTNESS, invalid, available)
                self.assertFalse(result["ok"])
        self.assertFalse((await execute_command(self.settings, self.service, POWER, b"ON", available))["ok"])
        self.service.set_brightness.assert_not_awaited()
        self.service.set_power.assert_not_awaited()

    async def test_local_image_only_accepts_regular_bounded_file_by_basename(self):
        available = frozenset({"upload"})
        (self.directory / "event.PNG").write_bytes(b"image")
        (self.directory / "big.jpg").write_bytes(bytes(13))
        (self.directory / "folder.jpg").mkdir()
        (self.directory / "private.data").write_bytes(b"internal")
        os.link(self.directory / "private.data", self.directory / "link.jpg")
        for invalid in (b"../event.PNG", b"..\\event.PNG", b"C:\\event.PNG", b"big.jpg", b"folder.jpg", b"link.jpg"):
            with self.subTest(invalid=invalid):
                result = await execute_command(self.settings, self.service, IMAGE, invalid, available)
                self.assertFalse(result["ok"])
        self.service.upload_image.assert_not_awaited()

        result = await execute_command(self.settings, self.service, IMAGE, b"event.PNG", available)
        self.service.upload_image.assert_awaited_once_with(b"image", ACTOR)
        self.assertEqual(result, {"operation": "upload", "ok": True, "upload_id": 23})

    async def test_bridge_ignores_retained_commands_and_old_connections(self):
        client = Mock()
        client.is_connected.return_value = True
        client.loop_start.side_effect = lambda: client.on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
        self.service.status = AsyncMock(return_value=Status(online=True, capabilities=frozenset({"brightness"})))

        def deliver(payload, retain=False):
            client.on_message(client, None, SimpleNamespace(topic=BRIGHTNESS, payload=payload, retain=retain))

        with patch("cfmg_sign.mqtt.mqtt.Client", return_value=client):
            task = asyncio.create_task(run_mqtt(self.settings, self.service))
            try:
                await asyncio.sleep(0)
                subscriptions = client.subscribe.call_args.args[0]
                self.assertEqual({topic for topic, _ in subscriptions}, {BRIGHTNESS, POWER, IMAGE})
                self.assertTrue(all(options.retainAsPublished and options.retainHandling == 2 for _, options in subscriptions))
                deliver(b"30", retain=True)
                deliver(b"70")
                client.on_disconnect(client, None, None, None, None)
                client.on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
                deliver(b"40")

                async with asyncio.timeout(2):
                    while not any(call.args[0] == RESULT for call in client.publish.call_args_list):
                        await asyncio.sleep(0.01)
                self.service.set_brightness.assert_awaited_once_with(40, ACTOR)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(any(call.args == (AVAILABILITY, "offline") for call in client.publish.call_args_list))
        client.loop_stop.assert_called_once()
