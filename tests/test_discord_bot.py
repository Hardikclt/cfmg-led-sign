import tempfile
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
from discord import app_commands
from PIL import Image

from cfmg_sign.config import DiscordSettings
from cfmg_sign.discord_bot import create_bot
from cfmg_sign.images import MAX_FILE_BYTES
from cfmg_sign.service import SignError, SignService
from cfmg_sign.storage import Storage


class DiscordBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = DiscordSettings(
            token="example", guild_id=111, channel_id=222, role_ids=frozenset({333}),
            default_brightness=35, watch_images=True,
        )
        self.service = SimpleNamespace(upload_image=AsyncMock())
        self.bot = create_bot(self.settings, self.service)
        self.bot.tree.sign_command_id = 777
        self.user = Mock(spec=discord.Member, id=444, bot=False)
        self.user.roles = [SimpleNamespace(id=111), SimpleNamespace(id=333)]
        self.attachment = SimpleNamespace(size=3, read=AsyncMock(return_value=b"raw"))
        self.message = SimpleNamespace(
            id=555,
            guild=SimpleNamespace(id=111),
            channel=SimpleNamespace(id=222, send=AsyncMock()),
            author=self.user,
            attachments=[self.attachment],
            webhook_id=None,
            to_reference=Mock(),
        )

    async def asyncTearDown(self):
        await self.bot.close()

    async def test_registration_upserts_only_sign_and_preserves_other_guild_commands(self):
        self.assertEqual(self.bot.tree.get_commands(), [])
        group = self.bot.tree.get_command("sign", guild=discord.Object(id=111))
        self.assertEqual(
            {command.name for command in group.commands},
            {"status", "acknowledge", "preview", "clear", "restore", "brightness", "history", "text", "off", "on", "help"},
        )
        catalog = {"anyone": {"id": "555", "name": "anyone"}, "wishlist": {"id": "666", "name": "wishlist"}}

        async def request(route, *, json):
            self.assertEqual(route.method, "POST")
            self.assertTrue(route.url.endswith("/applications/444/guilds/111/commands"))
            self.assertEqual(json["name"], "sign")
            catalog["sign"] = {"id": "888", **json}
            return catalog["sign"]

        self.bot._connection.application_id = 444
        self.bot.http.request = AsyncMock(side_effect=request)
        await self.bot.setup_hook()
        self.bot.http.request.assert_awaited_once()
        self.assertEqual(catalog["anyone"], {"id": "555", "name": "anyone"})
        self.assertEqual(catalog["wishlist"], {"id": "666", "name": "wishlist"})
        self.assertEqual(self.bot.tree.sign_command_id, 888)

    async def test_slash_only_mode_does_not_request_message_intents_or_handle_attachments(self):
        self.service.preview_image = AsyncMock(return_value=None)
        bot = create_bot(replace(self.settings, watch_images=False), self.service)
        try:
            self.assertTrue(bot.intents.guilds)
            self.assertFalse(bot.intents.guild_messages)
            self.assertFalse(bot.intents.message_content)
            await bot.on_message(self.message)
            bot.tree.sign_command_id = 777
            group = bot.tree.get_command("sign", guild=discord.Object(id=111))
            preview = self._interaction(
                command=group.get_command("preview"),
                command_failed=False,
                guild=discord.Object(id=111),
                _state=bot._connection,
                data={"type": 1, "name": "sign", "guild_id": "111", "options": [{"name": "preview", "type": 1}]},
            )
            await bot.tree._call(preview)
        finally:
            await bot.close()
        preview.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        preview.edit_original_response.assert_awaited_once_with(content="There are no acknowledged uploads yet.")
        self.attachment.read.assert_not_awaited()
        self.service.upload_image.assert_not_awaited()
        self.message.channel.send.assert_not_awaited()
        self.assertTrue(self.bot.intents.guild_messages)
        self.assertTrue(self.bot.intents.message_content)

    async def test_rejects_unauthorized_messages_before_download(self):
        for change, value in (
            ("guild", SimpleNamespace(id=999)),
            ("guild", None),
            ("channel", SimpleNamespace(id=999)),
            ("author", Mock(spec=discord.Member, id=444, bot=True, roles=self.user.roles)),
            ("author", Mock(spec=discord.Member, id=444, bot=False, roles=[SimpleNamespace(id=111)])),
            ("webhook_id", 999),
        ):
            with self.subTest(field=change, value=value):
                message = SimpleNamespace(**{**vars(self.message), change: value})
                await self.bot.on_message(message)
        self.attachment.read.assert_not_awaited()
        self.service.upload_image.assert_not_awaited()
        self.message.channel.send.assert_not_awaited()

    async def test_rejects_multiple_or_oversized_attachments(self):
        self.message.attachments.append(self.attachment)
        await self.bot.on_message(self.message)
        self.assertIn("one image", self.message.channel.send.call_args.args[0])
        self.message.attachments.pop()
        self.attachment.size = MAX_FILE_BYTES + 1
        await self.bot.on_message(self.message)
        self.assertIn("MiB", self.message.channel.send.call_args.args[0])
        self.attachment.read.assert_not_awaited()
        self.service.upload_image.assert_not_awaited()

    async def test_acknowledged_upload_replies_with_processed_preview(self):
        with tempfile.TemporaryDirectory() as temp:
            image_path = Path(temp) / "local-preview.png"
            image_path.write_bytes(b"processed")
            self.service.upload_image.return_value = SimpleNamespace(id=1, image_path=image_path)
            await self.bot.on_message(self.message)
        self.service.upload_image.assert_awaited_once_with(b"raw", "Discord user 444")
        reply = self.message.channel.send.call_args
        self.assertIn("acknowledged", reply.args[0])
        self.assertEqual(reply.kwargs["file"].fp.getvalue(), b"processed")
        self.message.to_reference.assert_called_once_with(fail_if_not_exists=False)

    async def test_reports_service_error_without_confirmation(self):
        self.service.upload_image.side_effect = SignError("Controller rejected the transfer.")
        await self.bot.on_message(self.message)
        self.assertEqual(self.message.channel.send.call_args.args[0], "Controller rejected the transfer.")

    async def test_png_attachment_to_controller_acknowledgement_and_reply(self):
        async def acknowledge(_):
            self.message.channel.send.assert_not_awaited()

        controller = SimpleNamespace(upload_png=AsyncMock(side_effect=acknowledge))
        with BytesIO() as encoded:
            Image.new("RGB", (160, 160), "red").save(encoded, format="PNG")
            self.attachment.read.return_value = encoded.getvalue()
            self.attachment.size = encoded.tell()

        with tempfile.TemporaryDirectory() as temp:
            storage = Storage(Path(temp), retention=3)
            try:
                service = SignService(controller, storage)
                self.bot.service = service
                await self.bot.on_message(self.message)
                record, saved = await service.preview_image()
            finally:
                storage.close()

        controller.upload_png.assert_awaited_once_with(saved)
        self.assertEqual(record.actor, "Discord user 444")
        self.assertEqual(self.message.channel.send.call_args.kwargs["file"].fp.getvalue(), saved)
        with Image.open(BytesIO(saved)) as processed:
            self.assertEqual(processed.size, (320, 160))
            self.assertEqual(processed.getpixel((0, 0)), (0, 0, 0))
            self.assertEqual(processed.getpixel((80, 0)), (255, 0, 0))

    async def test_interaction_gate_checks_the_role_and_defers_privately(self):
        interaction = self._interaction()
        response = interaction.response
        self.assertTrue(await self.bot.tree.interaction_check(interaction))
        response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        response.defer.reset_mock()
        self.user.roles = [SimpleNamespace(id=111)]
        self.assertFalse(await self.bot.tree.interaction_check(interaction))
        response.defer.assert_not_awaited()
        self.assertTrue(response.send_message.call_args.kwargs["ephemeral"])

    async def test_sign_check_requires_authorized_role_and_sign_channel(self):
        self.service.acknowledge = AsyncMock()
        group = self.bot.tree.get_command("sign", guild=self.bot.guild)
        payload = {
            "type": 1, "name": "sign", "guild_id": "111", "options": [
                {"name": "acknowledge", "type": 1, "options": [{"name": "operation_id", "type": 4, "value": 7}]},
            ],
        }
        fields = {
            "command": group.get_command("acknowledge"), "command_failed": False,
            "guild": self.bot.guild, "_state": self.bot._connection, "data": payload,
        }
        without_role = Mock(spec=discord.Member, id=444, bot=False, roles=[SimpleNamespace(id=111)])
        for overrides in ({"channel_id": 999}, {"user": without_role}):
            interaction = self._interaction(**fields, **overrides)
            await self.bot.tree._call(interaction)
            interaction.response.defer.assert_not_awaited()
            interaction.response.send_message.assert_awaited_once()
        self.service.acknowledge.assert_not_awaited()

        authorized = self._interaction(**fields)
        await self.bot.tree._call(authorized)
        self.service.acknowledge.assert_awaited_once_with(7, "Discord user 444")
        authorized.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        authorized.edit_original_response.assert_awaited_once_with(
            content="Physical check recorded for operation 7. The write pause has been cleared."
        )

    async def test_rejected_slash_action_replaces_the_deferred_response(self):
        interaction = self._interaction(response_done=True)
        error = app_commands.CommandInvokeError(interaction.command, SignError("Power is unavailable."))
        await self.bot.tree.on_error(interaction, error)
        interaction.edit_original_response.assert_awaited_once_with(content="Power is unavailable.")

    async def test_unrelated_interactions_leave_responses_to_their_own_client(self):
        for changes in (
            {"command_id": 555, "command": None},
            {"command_id": 555, "command": None, "channel_id": 999},
            {"command_id": 555},
            {"command": None},
            {"guild_id": 999},
            {"type": discord.InteractionType.autocomplete},
        ):
            with self.subTest(changes=changes):
                interaction = self._interaction(**changes)
                await self.bot.tree._call(interaction)
                await self.bot.tree.on_error(interaction, app_commands.AppCommandError("unrelated"))
                interaction.response.defer.assert_not_awaited()
                interaction.response.send_message.assert_not_awaited()
                interaction.edit_original_response.assert_not_awaited()

    async def test_command_not_found_never_replies(self):
        interaction = self._interaction()
        await self.bot.tree.on_error(interaction, app_commands.CommandNotFound("unknown", []))
        interaction.response.send_message.assert_not_awaited()
        interaction.edit_original_response.assert_not_awaited()

    def _interaction(self, *, response_done=False, **changes):
        group = self.bot.tree.get_command("sign", guild=discord.Object(id=111))
        fields = {
            "type": discord.InteractionType.application_command,
            "command_id": 777,
            "command": group.get_command("off"),
            "guild_id": 111,
            "channel_id": 222,
            "user": self.user,
            "response": SimpleNamespace(
                is_done=lambda: response_done, send_message=AsyncMock(), defer=AsyncMock()
            ),
            "edit_original_response": AsyncMock(),
        }
        return SimpleNamespace(**{**fields, **changes})
