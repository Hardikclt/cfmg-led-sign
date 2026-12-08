"""Discord Gateway entry point for the sign service."""

import asyncio
import logging
from io import BytesIO

import discord
from discord import app_commands

from .config import DiscordSettings
from .images import MAX_FILE_BYTES, MAX_TEXT_LENGTH
from .service import SignError, SignService, Status

LOGGER = logging.getLogger(__name__)
ATTACHMENT_TIMEOUT = 20


def _authorized(
    settings: DiscordSettings,
    guild_id: int | None,
    channel_id: int | None,
    user: discord.Member | discord.User,
) -> bool:
    if guild_id != settings.guild_id or channel_id != settings.channel_id:
        return False
    if not isinstance(user, discord.Member) or user.bot:
        return False
    return any(role.id != guild_id and role.id in settings.role_ids for role in user.roles)


def _actor(user: discord.Member | discord.User) -> str:
    return f"Discord user {user.id}"


def _image_file(data: bytes) -> discord.File:
    return discord.File(BytesIO(data), filename="sign-preview.png")


def _format_status(status: Status) -> str:
    lines = [f"**Controller {'online' if status.online else 'offline'}**"]
    if status.model:
        lines.append(f"Model · {status.model}")
    if status.hardware and status.hardware != status.model:
        lines.append(f"Hardware · {status.hardware}")
    if status.firmware:
        lines.append(f"Firmware · {status.firmware}")
    if status.protocol:
        lines.append(f"Protocol · {status.protocol}")
    if status.http_sdk_enabled is not None:
        lines.append(f"HTTP SDK · {'enabled' if status.http_sdk_enabled else 'disabled'}")
    if status.width is not None and status.height is not None:
        lines.append(f"Resolution · {status.width} × {status.height}")
    if status.brightness is not None:
        lines.append(f"Brightness · {status.brightness}%")
    if status.powered is not None:
        lines.append(f"Display · {'on' if status.powered else 'off'}")
    if status.last_upload:
        lines.append(f"Last acknowledged upload · {status.last_upload.timestamp}")
    if status.detail:
        lines.append(status.detail)
    if status.error and status.error != status.detail:
        lines.append(status.error)
    return "\n".join(lines)[:2000]


class _SignCommandTree(app_commands.CommandTree):
    def __init__(self, client: discord.Client, settings: DiscordSettings):
        super().__init__(client, fallback_to_global=False)
        self.settings = settings
        self.sign_command_id: int | None = None

    def _owns_interaction(self, interaction: discord.Interaction) -> bool:
        return (
            interaction.type is discord.InteractionType.application_command
            and interaction.guild_id == self.settings.guild_id
            and self.sign_command_id is not None
            and interaction.command_id == self.sign_command_id
            and isinstance(interaction.command, app_commands.Command)
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # This check runs before discord.py looks up the command. Leave other
        # commands on the same Discord application to their own clients.
        if not self._owns_interaction(interaction):
            return False
        if not _authorized(
            self.settings, interaction.guild_id, interaction.channel_id, interaction.user
        ):
            await interaction.response.send_message(
                "Use this command in the sign-control channel with an authorized role.",
                ephemeral=True,
            )
            return False
        await interaction.response.defer(ephemeral=True, thinking=True)
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.CommandNotFound) or not self._owns_interaction(interaction):
            return
        original = error.original if isinstance(error, app_commands.CommandInvokeError) else error
        if isinstance(original, SignError):
            message = str(original)
        else:
            LOGGER.warning("Discord slash command failed (%s)", type(original).__name__)
            message = "The sign command failed. Check the add-on logs and try again."
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(content=message)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException as exc:
            LOGGER.warning("Discord could not deliver the command response (code %s)", exc.code)


class _SignCommands(app_commands.Group):
    def __init__(self, service: SignService, settings: DiscordSettings):
        super().__init__(name="sign", description="Control the CFMG LED sign")
        self.service = service
        self.default_brightness = settings.default_brightness
        self.watch_images = settings.watch_images

    @app_commands.command(description="Check the controller and the latest upload")
    async def status(self, interaction: discord.Interaction) -> None:
        status = await self.service.status()
        await interaction.edit_original_response(content=_format_status(status))

    @app_commands.command(description="Confirm that you checked the sign after an uncertain operation")
    @app_commands.describe(operation_id="The operation ID from /sign status after checking the physical sign")
    async def acknowledge(
        self, interaction: discord.Interaction, operation_id: app_commands.Range[int, 1]
    ) -> None:
        await self.service.acknowledge(operation_id, _actor(interaction.user))
        await interaction.edit_original_response(
            content=f"Physical check recorded for operation {operation_id}. The write pause has been cleared."
        )

    @app_commands.command(description="Show the locally saved, last acknowledged upload")
    async def preview(self, interaction: discord.Interaction) -> None:
        preview = await self.service.preview_image()
        if preview is None:
            await interaction.edit_original_response(content="There are no acknowledged uploads yet.")
            return
        record, image = preview
        await interaction.edit_original_response(
            content=f"Local copy of the last acknowledged upload · {record.timestamp}",
            attachments=[_image_file(image)],
        )

    @app_commands.command(description="Display a black image if uploads are supported")
    async def clear(self, interaction: discord.Interaction) -> None:
        await self.service.clear(_actor(interaction.user))
        await interaction.edit_original_response(content="The controller acknowledged the black image.")

    @app_commands.command(description="Restore the previous saved image")
    async def restore(self, interaction: discord.Interaction) -> None:
        await self.service.restore(_actor(interaction.user))
        await interaction.edit_original_response(content="The controller acknowledged the restored image.")

    @app_commands.command(description="Set display brightness if supported")
    @app_commands.describe(percent="Brightness from 0 to 100. Leave blank to use the configured default.")
    async def brightness(
        self, interaction: discord.Interaction, percent: app_commands.Range[int, 0, 100] | None = None
    ) -> None:
        value = self.default_brightness if percent is None else percent
        await self.service.set_brightness(value, _actor(interaction.user))
        await interaction.edit_original_response(
            content=f"The controller acknowledged the brightness setting of {value}%."
        )

    @app_commands.command(description="List recent acknowledged image uploads")
    async def history(self, interaction: discord.Interaction) -> None:
        rows = await self.service.history()
        if not rows:
            await interaction.edit_original_response(content="There are no acknowledged uploads yet.")
            return
        content = "\n".join(f"{row.timestamp} · {row.operation} · {row.actor}" for row in rows)
        await interaction.edit_original_response(content=content[:2000])

    @app_commands.command(description="Display a short text announcement if uploads are supported")
    @app_commands.describe(announcement="Text to show on the sign")
    async def text(
        self, interaction: discord.Interaction, announcement: app_commands.Range[str, 1, MAX_TEXT_LENGTH]
    ) -> None:
        await self.service.show_text(announcement, _actor(interaction.user))
        await interaction.edit_original_response(content="The controller acknowledged the text image.")

    @app_commands.command(description="Turn off the display if supported")
    async def off(self, interaction: discord.Interaction) -> None:
        await self.service.set_power(False, _actor(interaction.user))
        await interaction.edit_original_response(content="The controller acknowledged display off.")

    @app_commands.command(description="Turn on the display if supported")
    async def on(self, interaction: discord.Interaction) -> None:
        await self.service.set_power(True, _actor(interaction.user))
        await interaction.edit_original_response(content="The controller acknowledged display on.")

    @app_commands.command(description="Show the image workflow and available commands")
    async def help(self, interaction: discord.Interaction) -> None:
        status = await self.service.status()
        lines = ["`/sign status`, `/sign preview`, `/sign history` and `/sign help`"]
        if status.unresolved_operation_id is not None:
            lines.append(
                "Writes paused. After checking the physical sign, run "
                f"`/sign acknowledge operation_id:{status.unresolved_operation_id}`."
            )
        for capability, action in (
            ("upload", "`/sign clear`, `/sign restore` and `/sign text`"),
            ("brightness", "`/sign brightness`"),
            ("power", "`/sign off` and `/sign on`"),
        ):
            availability = "" if capability in status.capabilities else "Currently unavailable · "
            lines.append(f"{availability}{action}")
        if self.watch_images and "upload" in status.capabilities:
            lines.append("Post one PNG, JPEG or WebP image in this channel to display it.")
        await interaction.edit_original_response(content="\n".join(lines))


class _SignBot(discord.Client):
    def __init__(self, settings: DiscordSettings, service: SignService):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = settings.watch_images
        intents.message_content = settings.watch_images
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none(), max_messages=None)
        self.settings = settings
        self.service = service
        self.tree = _SignCommandTree(self, settings)
        self.guild = discord.Object(id=settings.guild_id)
        self.tree.add_command(_SignCommands(service, settings), guild=self.guild)
        self._attachment_lock = asyncio.Lock()

    async def setup_hook(self) -> None:
        command = self.tree.get_command("sign", guild=self.guild)
        if command is None or self.application_id is None:
            raise RuntimeError("The /sign command or Discord application is not initialized.")
        # Discord's single-command POST updates /sign without replacing this
        # application's other guild commands.
        registered = await self.http.upsert_guild_command(
            self.application_id, self.guild.id, payload=command.to_dict(self.tree)
        )
        self.tree.sign_command_id = int(registered["id"])
        LOGGER.info("Registered Discord sign commands in guild %s", self.guild.id)

    async def on_message(self, message: discord.Message) -> None:
        if not self.settings.watch_images or not message.attachments or message.webhook_id is not None:
            return
        guild_id = message.guild.id if message.guild else None
        if not _authorized(self.settings, guild_id, message.channel.id, message.author):
            return

        # Stage a single Discord attachment at a time. The service also serializes
        # uploads and controls across Discord and Home Assistant.
        async with self._attachment_lock:
            reply, preview = await self._process_attachment(message)
        try:
            await message.channel.send(
                reply,
                reference=message.to_reference(fail_if_not_exists=False),
                file=preview if preview is not None else discord.utils.MISSING,
            )
        except discord.HTTPException as exc:
            LOGGER.warning("Discord could not reply to message %s (code %s)", message.id, exc.code)

    async def _process_attachment(self, message: discord.Message) -> tuple[str, discord.File | None]:
        if len(message.attachments) != 1:
            return "Please post one image per message.", None
        attachment = message.attachments[0]
        if attachment.size > MAX_FILE_BYTES or attachment.size <= 0:
            return f"Please post a nonempty image no larger than {MAX_FILE_BYTES // (1024 * 1024)} MiB.", None
        try:
            async with asyncio.timeout(ATTACHMENT_TIMEOUT):
                raw = await attachment.read()
        except (discord.HTTPException, TimeoutError, OSError) as exc:
            LOGGER.warning("Discord attachment download failed for message %s (%s)", message.id, type(exc).__name__)
            return "Could not download the image from Discord. Please post it again.", None
        try:
            record = await self.service.upload_image(raw, _actor(message.author))
        except SignError as exc:
            return str(exc), None

        try:
            preview = _image_file(record.image_path.read_bytes())
        except OSError:
            LOGGER.warning("Acknowledged upload %s has no readable preview", record.id)
            return "The controller acknowledged the image. Its local preview is unavailable.", None
        return "The controller acknowledged this image.", preview


def create_bot(settings: DiscordSettings, service: SignService) -> discord.Client:
    # Keep payloads and Discord interaction credentials out of verbose logs.
    logging.getLogger("discord").setLevel(logging.WARNING)
    return _SignBot(settings, service)
