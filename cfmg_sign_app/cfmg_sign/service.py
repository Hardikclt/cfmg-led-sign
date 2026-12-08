"""Shared sign operations for Discord and Home Assistant."""

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .controller import ControllerError, ControllerStatus, HuiduController, TransferUncertain
from .images import ImageError, black_image, process_image, text_image
from .sdk1 import Sdk1Controller
from .storage import Storage, UploadRecord

LOG = logging.getLogger(__name__)


class SignError(RuntimeError):
    """A user-facing error from a sign operation."""


def _write_pause(operation_id: int) -> str:
    return f"Sign writes are paused. Check the physical sign, then run /sign acknowledge operation_id:{operation_id}."


@dataclass(frozen=True)
class Status:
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
    last_upload: UploadRecord | None = None
    device_id: str | None = None
    http_sdk_enabled: bool | None = None
    hardware: str | None = None
    unresolved_operation_id: int | None = None


class SignService:
    def __init__(self, controller: HuiduController | Sdk1Controller, storage: Storage, resize_mode: str = "fit"):
        self.controller = controller
        self.storage = storage
        self.resize_mode = resize_mode
        self._lock = asyncio.Lock()

    async def status(self) -> Status:
        async with self._lock:
            last_upload = self._latest()
            unresolved = self.storage.unresolved_operation_id()
            try:
                status = await self.controller.status()
            except ControllerError as exc:
                status = ControllerStatus(online=False, error=str(exc))
            error = status.error or self.storage.last_error()
            if unresolved is not None:
                pause = _write_pause(unresolved)
                error = f"{pause} {error}" if error else pause
            return Status(
                online=status.online,
                model=status.model,
                firmware=status.firmware,
                protocol=status.protocol,
                width=status.width,
                height=status.height,
                brightness=status.brightness,
                powered=status.powered,
                error=error,
                detail=status.detail,
                capabilities=status.capabilities if unresolved is None else frozenset(),
                last_upload=last_upload,
                device_id=status.device_id,
                http_sdk_enabled=status.http_sdk_enabled,
                hardware=status.hardware,
                unresolved_operation_id=unresolved,
            )

    async def acknowledge(self, operation_id: int, actor: str) -> None:
        async with self._lock:
            try:
                if self.storage.record_sign_check(operation_id, actor):
                    return
                unresolved = self.storage.unresolved_operation_id()
            except sqlite3.Error as exc:
                raise SignError("Could not save the sign check. Sign writes remain paused.") from exc
            if unresolved is None:
                raise SignError("There is no uncertain sign operation awaiting inspection.")
            raise SignError(_write_pause(unresolved))

    async def upload_image(self, raw: bytes, actor: str, resize_mode: str | None = None) -> UploadRecord:
        try:
            png = await asyncio.to_thread(process_image, raw, resize_mode or self.resize_mode)
        except ImageError as exc:
            raise SignError(str(exc)) from exc
        async with self._lock:
            return await self._show(png, actor, "upload")

    async def clear(self, actor: str) -> UploadRecord:
        async with self._lock:
            return await self._show(black_image(), actor, "clear")

    async def restore(self, actor: str) -> UploadRecord:
        async with self._lock:
            history = self.storage.history(2)
            if len(history) < 2:
                raise SignError("There is no previous acknowledged image in local history.")
            return await self._show(self._read(history[1]), actor, "restore")

    async def show_text(self, text: str, actor: str) -> UploadRecord:
        try:
            png = await asyncio.to_thread(text_image, text)
        except ImageError as exc:
            raise SignError(str(exc)) from exc
        async with self._lock:
            return await self._show(png, actor, "text")

    async def _show(self, png: bytes, actor: str, operation: str) -> UploadRecord:
        record = await self._mutate(operation, actor, lambda: self.controller.upload_png(png), image=png)
        if record is None:
            raise SignError("The controller acknowledged the program, but its local image record is missing.")
        return record

    async def set_brightness(self, percent: int, actor: str) -> None:
        if type(percent) is not int or not 0 <= percent <= 100:
            raise SignError("Brightness must be a whole percentage from 0 to 100.")
        async with self._lock:
            await self._mutate(
                "brightness", actor, lambda: self.controller.set_brightness(percent), target=str(percent)
            )

    async def set_power(self, enabled: bool, actor: str) -> None:
        if type(enabled) is not bool:
            raise SignError("Choose on or off.")
        async with self._lock:
            await self._mutate(
                "power", actor, lambda: self.controller.set_power(enabled), target="on" if enabled else "off"
            )

    async def _mutate(
        self,
        operation: str,
        actor: str,
        send: Callable[[], Awaitable[None]],
        *,
        image: bytes | None = None,
        target: str | None = None,
    ) -> UploadRecord | None:
        try:
            unresolved = self.storage.unresolved_operation_id()
            if unresolved is not None:
                raise SignError(_write_pause(unresolved))
            operation_id = self.storage.begin(operation, actor, image, target)
        except (OSError, sqlite3.Error) as exc:
            raise SignError("Could not save the local audit entry. The sign command was not sent.") from exc
        try:
            await send()
        except TransferUncertain as exc:
            self._record_failure(operation_id, "uncertain", str(exc))
            raise SignError(f"{exc} {_write_pause(operation_id)}") from exc
        except ControllerError as exc:
            self._record_failure(operation_id, "failed", str(exc))
            raise SignError(str(exc)) from exc
        except asyncio.CancelledError:
            self._record_failure(operation_id, "uncertain", "Operation interrupted. Check the physical sign.")
            raise
        except Exception:
            self._record_failure(operation_id, "uncertain", "Unexpected error. Check the physical sign.")
            LOG.exception("Unexpected error during sign operation %s", operation_id)
            raise SignError(f"Unexpected error during the operation. {_write_pause(operation_id)}") from None
        try:
            return self.storage.finish(operation_id, "accepted")
        except (OSError, sqlite3.Error) as exc:
            raise SignError("The controller acknowledged the change, but local history could not be saved.") from exc

    def _record_failure(self, operation_id: int, outcome: str, error: str) -> None:
        try:
            self.storage.finish(operation_id, outcome, error)
        except (OSError, sqlite3.Error):
            LOG.error("Could not update audit entry %s following a sign error.", operation_id)

    def _latest(self) -> UploadRecord | None:
        return next(iter(self.storage.history(1)), None)

    @staticmethod
    def _read(record: UploadRecord) -> bytes:
        try:
            return record.image_path.read_bytes()
        except OSError as exc:
            raise SignError("The local image file is unavailable.") from exc

    async def preview(self) -> UploadRecord | None:
        async with self._lock:
            return self._latest()

    async def preview_image(self) -> tuple[UploadRecord, bytes] | None:
        async with self._lock:
            record = self._latest()
            return (record, self._read(record)) if record else None

    async def history(self, limit: int = 10) -> list[UploadRecord]:
        async with self._lock:
            return self.storage.history(max(0, limit))
