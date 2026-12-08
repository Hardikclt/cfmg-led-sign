import asyncio
import json
import sqlite3

import pytest

from cfmg_sign.config import ConfigError, load_settings
from cfmg_sign.controller import ControllerError, ControllerStatus, TransferUncertain
from cfmg_sign.images import black_image, text_image
from cfmg_sign.service import SignError, SignService
from cfmg_sign.storage import Storage, StorageError


class Controller:
    def __init__(self):
        self.active = None
        self.error = None
        self.calls = []

    async def status(self):
        return ControllerStatus(online=True, capabilities=frozenset({"upload", "brightness", "power"}))

    async def upload_png(self, png):
        assert self.active is None
        self.active = png
        try:
            await asyncio.sleep(0)
            self.calls.append(png)
            if self.error:
                raise self.error
        finally:
            self.active = None

    async def set_brightness(self, percent):
        self.calls.append(percent)

    async def set_power(self, enabled):
        self.calls.append(enabled)


def test_shared_service_serializes_and_preserves_history(tmp_path):
    async def run():
        storage = Storage(tmp_path, 2)
        controller = Controller()
        service = SignService(controller, storage)
        try:
            await asyncio.gather(
                service.upload_image(black_image(), "Discord user 1"),
                service.show_text("Open", "Home Assistant"),
                service.set_power(True, "Home Assistant"),
            )
            old = await service.history()
            assert len(old) == 2
            previous = old[1].image_path.read_bytes()
            restored = await service.restore("Discord user 1")
            assert restored.image_path.read_bytes() == controller.calls[-1] == previous
            assert not old[1].image_path.exists()
            assert (await service.status()).last_upload == restored
            assert await service.preview_image() == (restored, previous)
        finally:
            storage.close()

    asyncio.run(run())


def test_lost_ack_pauses_writes_and_preserves_previous_preview(tmp_path):
    async def run():
        storage = Storage(tmp_path, 25)
        controller = Controller()
        service = SignService(controller, storage)
        try:
            await service.clear("operator")
            accepted = await service.clear("operator")
            controller.error = TransferUncertain("Program acknowledgement missing.")
            failed, queued = await asyncio.gather(
                service.clear("operator"), service.set_power(False, "Home Assistant"),
                return_exceptions=True,
            )
            status = await service.status()
            incident = status.unresolved_operation_id
            assert incident == accepted.id + 1
            assert isinstance(failed, SignError) and "acknowledgement missing" in str(failed)
            assert isinstance(queued, SignError) and f"operation_id:{incident}" in str(queued)
            assert f"operation_id:{incident}" in status.error
            assert "Program acknowledgement missing." in status.error
            assert not status.capabilities
            assert await service.preview() == accepted
            for operation, arguments in (
                (service.upload_image, (black_image(),)), (service.clear, ()), (service.restore, ()),
                (service.show_text, ("Try later",)), (service.set_brightness, (30,)), (service.set_power, (True,)),
            ):
                with pytest.raises(SignError, match=f"operation_id:{incident}"):
                    await operation(*arguments, "operator")
            assert len(controller.calls) == 3

            await service.acknowledge(incident, "Discord user 444")
            assert len(controller.calls) == 3
            assert await service.preview() == accepted
            assert (await service.status()).error is None
            audit = storage.db.execute("SELECT outcome, actor, target, completed FROM audit ORDER BY id").fetchall()
            assert [row["outcome"] for row in audit] == [
                "accepted", "accepted", "uncertain", "checked",
            ]
            assert (audit[-1]["actor"], audit[-1]["target"]) == ("Discord user 444", str(incident))
            assert audit[-1]["completed"]

            with pytest.raises(SignError, match="no uncertain sign operation"):
                await service.acknowledge(incident, "operator")
            with pytest.raises(SignError, match="acknowledgement missing"):
                await service.clear("operator")
            newer = (await service.status()).unresolved_operation_id
            assert newer > incident
            with pytest.raises(SignError, match=f"operation_id:{newer}"):
                await service.acknowledge(incident, "operator")
            assert (await service.status()).unresolved_operation_id == newer
        finally:
            storage.close()

    asyncio.run(run())


def test_storage_reopens_after_interruption_without_republishing(tmp_path):
    storage = Storage(tmp_path, 25)
    with pytest.raises(StorageError):
        Storage(tmp_path, 25)
    accepted_id = storage.begin("clear", "operator", black_image())
    storage.finish(accepted_id, "accepted")
    pending = storage.begin("upload", "operator", text_image("Test"))
    storage.close()
    reopened = Storage(tmp_path, 25)
    try:
        assert reopened.db.execute("SELECT outcome FROM audit WHERE id=?", (pending,)).fetchone()[0] == "uncertain"
        assert reopened.history(10)[0].id == accepted_id
        assert len(list(reopened.image_directory.glob("*.png"))) == 1

        async def inspect():
            controller = Controller()
            service = SignService(controller, reopened)
            with pytest.raises(SignError, match=f"operation_id:{pending}"):
                await service.set_power(True, "Home Assistant")
            await service.acknowledge(pending, "operator")
            assert controller.calls == []

        asyncio.run(inspect())
    finally:
        reopened.close()

    reopened = Storage(tmp_path, 25)
    try:
        assert reopened.unresolved_operation_id() is None
        assert reopened.history(10)[0].id == accepted_id
        controller = Controller()
        service = SignService(controller, reopened)
        asyncio.run(service.set_power(True, "Home Assistant"))
        assert controller.calls == [True]
    finally:
        reopened.close()


def test_unrecorded_controller_response_blocks_writes_until_checked(tmp_path, monkeypatch):
    async def run():
        storage = Storage(tmp_path, 25)
        controller = Controller()
        service = SignService(controller, storage)
        try:
            def fail_record(*args, **kwargs):
                raise sqlite3.OperationalError("Local storage unavailable.")

            with monkeypatch.context() as patch:
                patch.setattr(storage, "finish", fail_record)
                with pytest.raises(SignError, match="history could not be saved"):
                    await service.clear("operator")
            incident = (await service.status()).unresolved_operation_id
            assert incident is not None
            with pytest.raises(SignError, match=f"operation_id:{incident}"):
                await service.set_power(True, "Home Assistant")
            assert len(controller.calls) == 1

            await service.acknowledge(incident, "operator")
            outcome = storage.db.execute("SELECT outcome FROM audit WHERE id=?", (incident,)).fetchone()[0]
            assert outcome == "uncertain"
            assert await service.preview() is None
            controller.error = ControllerError("Operation was declined.")
            with pytest.raises(SignError, match="was declined"):
                await service.clear("operator")
            assert (await service.status()).unresolved_operation_id is None
            await service.set_power(True, "Home Assistant")
            assert controller.calls[-1] is True
        finally:
            storage.close()

    asyncio.run(run())


def test_options_require_complete_identity_and_hide_token(tmp_path):
    path = tmp_path / "options.json"
    options = {
        "sign_ip": "10.10.0.42",
        "writes_enabled": True, "expected_model": "HD-C16", "expected_firmware": "1",
        "discord_token": "test-token", "discord_guild_id": "1", "discord_channel_id": "2",
        "discord_role_ids": ["3"],
    }
    path.write_text(json.dumps(options))
    with pytest.raises(ConfigError, match="device ID"):
        load_settings(path)
    options["expected_device_id"] = "test-card"
    path.write_text(json.dumps(options))
    settings = load_settings(path)
    assert settings.discord.role_ids == frozenset({3})
    assert not settings.discord.watch_images
    assert "test-token" not in repr(settings)
    options["discord_watch_images"] = True
    path.write_text(json.dumps(options))
    assert load_settings(path).discord.watch_images


def test_sdk1_defaults_to_native_port_and_rejects_writes(tmp_path):
    path = tmp_path / "options.json"
    options = {
        "sign_ip": "10.10.0.42",
        "controller_protocol": "sdk1", "expected_model": "C08L",
        "expected_firmware": "7.11.5.0", "expected_device_id": "test-card",
    }
    path.write_text(json.dumps(options))
    settings = load_settings(path)
    assert settings.controller_protocol == "sdk1"
    assert settings.sign_port == 9527
    assert not settings.writes_enabled

    options["writes_enabled"] = True
    path.write_text(json.dumps(options))
    with pytest.raises(ConfigError, match="SDK 1.0"):
        load_settings(path)


def test_native_settings_default_to_discovery_on_port_9527(tmp_path):
    path = tmp_path / "options.json"
    path.write_text(json.dumps({"sign_ip": "10.10.0.42", "controller_protocol": "c08l_native"}))
    settings = load_settings(path)
    assert settings.controller_protocol == "c08l_native"
    assert settings.sign_port == 9527
    assert not settings.writes_enabled

    path.write_text(json.dumps({"sign_ip": "10.10.0.42"}))
    settings = load_settings(path)
    assert settings.controller_protocol == "sdk2"
    assert settings.sign_port == 10001


@pytest.mark.parametrize("missing", ["expected_model", "expected_firmware", "expected_device_id"])
def test_native_writes_require_complete_controller_identity(tmp_path, missing):
    path = tmp_path / "options.json"
    options = {
        "sign_ip": "10.10.0.42",
        "controller_protocol": "c08l_native", "writes_enabled": True,
        "expected_model": "C08L", "expected_firmware": "7.11.5.0", "expected_device_id": "test-card",
    }
    del options[missing]
    path.write_text(json.dumps(options))
    with pytest.raises(ConfigError, match="model, firmware, and device ID"):
        load_settings(path)
