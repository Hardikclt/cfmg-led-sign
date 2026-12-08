"""Run the add-on or standalone service without listening for inbound traffic."""

import argparse
import asyncio
import json
import logging
import signal
import sqlite3
from dataclasses import asdict
from pathlib import Path

import aiohttp
import discord

from .config import ConfigError, DiscordSettings, Settings, load_settings
from .controller import HuiduController
from .discord_bot import create_bot
from .mqtt import run_mqtt
from .native_c08l import NativeC08LController
from .sdk1 import Sdk1Controller
from .service import SignService
from .storage import Storage, StorageError

LOG = logging.getLogger("cfmg_sign")


async def _report_discovery(service: SignService, *, follow: bool = False) -> None:
    previous = None
    while True:
        status = asdict(await service.status())
        del status["last_upload"]
        status["capabilities"] = sorted(status["capabilities"])
        if status != previous:
            # Visible in the HAOS app log even at WARNING log level.
            LOG.warning("Controller discovery: %s", json.dumps(status, ensure_ascii=True))
        if not follow:
            return
        previous = status
        await asyncio.sleep(30)


async def _discord(settings: DiscordSettings, service: SignService) -> None:
    delay = 2
    while True:
        try:
            async with create_bot(settings, service) as bot:
                await bot.start(settings.token, reconnect=True)
            return
        except (discord.LoginFailure, discord.PrivilegedIntentsRequired, discord.Forbidden):
            LOG.error("Discord setup failed. Verify the token, Message Content intent, and guild access.")
            return
        except (aiohttp.ClientError, discord.HTTPException, discord.GatewayNotFound, OSError, TimeoutError):
            LOG.warning("Discord connection failed. Retrying in %s seconds.", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


def _create_controller(settings: Settings, *, probe_only: bool) -> HuiduController | Sdk1Controller:
    if settings.controller_protocol == "sdk1":
        return Sdk1Controller(
            settings.sign_ip, settings.sign_port, timeout=settings.connection_timeout, retries=settings.connection_retries
        )
    controller_type = NativeC08LController if settings.controller_protocol == "c08l_native" else HuiduController
    return controller_type(
        settings.sign_ip,
        settings.sign_port,
        timeout=settings.connection_timeout,
        retries=settings.connection_retries,
        write_enabled=settings.writes_enabled and not probe_only,
        expected_model=settings.expected_model,
        expected_firmware=settings.expected_firmware,
        expected_device_id=settings.expected_device_id,
    )


async def _run(settings: Settings, data_dir: Path, probe_only: bool) -> int:
    controller = _create_controller(settings, probe_only=probe_only)
    storage = Storage(data_dir, settings.history_retention)
    try:
        service = SignService(controller, storage, settings.resize_mode)
        if probe_only:
            await _report_discovery(service)
            return 0

        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGTERM, stopped.set)
        except NotImplementedError:
            pass
        tasks = [
            asyncio.create_task(
                _report_discovery(service, follow=not settings.discord and not settings.mqtt),
                name="controller discovery",
            )
        ]
        if settings.discord:
            tasks.append(asyncio.create_task(_discord(settings.discord, service), name="Discord"))
        if settings.mqtt:
            tasks.append(asyncio.create_task(run_mqtt(settings.mqtt, service), name="MQTT"))
        stop_task = asyncio.create_task(stopped.wait())
        try:
            while tasks:
                completed, _ = await asyncio.wait([*tasks, stop_task], return_when=asyncio.FIRST_COMPLETED)
                if stop_task in completed:
                    break
                for task in completed:
                    tasks.remove(task)
                    task.result()
            await stop_task
        finally:
            stop_task.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(stop_task, *tasks, return_exceptions=True)
        return 0
    finally:
        storage.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--options", type=Path, default=Path("/data/options.json"))
    parser.add_argument("--data-dir", type=Path, default=Path("/data"))
    parser.add_argument("--probe-only", action="store_true", help="Run discovery once without starting integrations.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = load_settings(args.options)
        # Library debug logs can contain HTTP bodies and Gateway events.
        for name in ("discord", "aiohttp", "paho"):
            logging.getLogger(name).setLevel(logging.WARNING)
        LOG.setLevel(settings.log_level)
        return asyncio.run(_run(settings, args.data_dir, args.probe_only))
    except (ConfigError, StorageError) as exc:
        LOG.error("%s", exc)
        return 2
    except (OSError, sqlite3.Error):
        LOG.error("The application could not open its data directory or audit database.")
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
