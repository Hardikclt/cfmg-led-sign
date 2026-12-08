"""Publish Home Assistant discovery and accept local, non-retained controls."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Full, Queue
from typing import TYPE_CHECKING

import paho.mqtt.client as mqtt

from .service import SignError

if TYPE_CHECKING:
    from .service import SignService, Status

LOG = logging.getLogger(__name__)
DEVICE_ID = "cfmg_led_sign"
BASE = "cfmg/led-sign"
AVAILABILITY = f"{BASE}/availability"
CONTROLLER_AVAILABILITY = f"{BASE}/controller_availability"
STATE = f"{BASE}/state"
RESULT = f"{BASE}/command_result"
BRIGHTNESS = f"{BASE}/set/brightness"
POWER = f"{BASE}/set/power"
IMAGE = f"{BASE}/set/image"
COMMANDS = {BRIGHTNESS: "brightness", POWER: "power", IMAGE: "upload"}
ACTOR = "Home Assistant (MQTT)"
IMAGE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,109}\.(?:png|jpg|jpeg|webp)", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class MqttSettings:
    host: str
    port: int = 1883
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    tls: bool = False
    discovery_prefix: str = "homeassistant"
    interval: float = 30
    image_dir: Path = Path("/share/cfmg-led-sign")
    max_image_bytes: int = 8 * 1024 * 1024


def _read_local_image(settings: MqttSettings, filename: str) -> bytes:
    if not IMAGE_NAME.fullmatch(filename):
        raise ValueError("Use the basename of a PNG, JPEG or WebP in the sign share folder.")

    directory = settings.image_dir
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    try:
        if os.open in os.supports_dir_fd:
            # Open relative to the actual directory on Linux. Neither a swapped
            # folder symlink nor a file symlink can redirect the file open.
            folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                descriptor = os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            finally:
                os.close(folder)
        else:
            folder_info = directory.lstat()
            if folder_info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("The sign share folder must be a regular directory.")
            # Windows TEMP and similar parent paths may use short 8.3 names.
            candidate = directory.resolve(strict=True) / filename
            if candidate.resolve(strict=True) != candidate:
                raise ValueError("The image must be a regular file in the sign share folder.")
            descriptor = os.open(candidate, flags)
        with os.fdopen(descriptor, "rb") as image:
            info = os.fstat(image.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise ValueError("The image must be a regular file in the sign share folder.")
            if info.st_size > settings.max_image_bytes:
                raise ValueError("The image exceeds the upload size limit.")
            data = image.read(settings.max_image_bytes + 1)
    except OSError:
        raise ValueError("The image could not be opened in the sign share folder.") from None

    if not data or len(data) > settings.max_image_bytes:
        raise ValueError("The image is empty or exceeds the upload size limit.")
    return data


def discovery_messages(prefix: str, capabilities: frozenset[str]) -> dict[str, str]:
    """Return discovery payloads, plus retained tombstones for disabled controls."""

    entities = {
        "online": ("binary_sensor", "Controller connectivity", {"device_class": "connectivity"}),
        "problem": ("binary_sensor", "Communication problem", {"device_class": "problem"}),
        "model": ("sensor", "Controller model", {}),
        "firmware": ("sensor", "Controller firmware", {}),
        "current_brightness": ("sensor", "Reported brightness", {"unit_of_measurement": "%"}),
        "error": ("sensor", "Last communication error", {}),
        "last_upload": ("sensor", "Last successful upload", {"device_class": "timestamp"}),
        "last_author": ("sensor", "Last upload author", {}),
        "brightness": (
            "number",
            "Brightness",
            {
                "command_topic": BRIGHTNESS,
                "command_template": "{{ value | int }}",
                "min": 1,
                "max": 100,
                "step": 1,
                "unit_of_measurement": "%",
            },
        ),
        "power": ("switch", "Display power", {"command_topic": POWER}),
    }
    messages = {}
    for key, (domain, name, extra) in entities.items():
        topic = f"{prefix}/{domain}/{DEVICE_ID}/{key}/config"
        if "command_topic" in extra and key not in capabilities:
            messages[topic] = ""
            continue

        config = {
            "name": name,
            "unique_id": f"{DEVICE_ID}_{key}",
            "default_entity_id": f"{domain}.{DEVICE_ID}_{key}",
            "device": {"identifiers": [DEVICE_ID], "name": "CFMG LED Sign"},
            "state_topic": STATE,
            "value_template": "{{ value_json." + key + " }}",
            **extra,
        }
        if "command_topic" in extra:
            config.update(
                availability=[{"topic": AVAILABILITY}, {"topic": CONTROLLER_AVAILABILITY}],
                availability_mode="all",
                retain=False,
                optimistic=False,
            )
        else:
            config.update(availability_topic=AVAILABILITY, entity_category="diagnostic")
        messages[topic] = json.dumps(config)
    return messages


def _on_off(value: bool | None) -> str:
    if value is None:
        return "None"
    return "ON" if value else "OFF"


def state_payload(status: Status) -> str:
    return json.dumps(
        {
            "online": _on_off(status.online),
            "problem": _on_off(not status.online or bool(status.error)),
            "model": status.model,
            "firmware": status.firmware,
            "error": status.error[:255] if status.error else None,
            "last_upload": status.last_upload.timestamp if status.last_upload else None,
            "last_author": status.last_upload.actor[:255] if status.last_upload else None,
            "current_brightness": status.brightness,
            "brightness": status.brightness,
            "power": _on_off(status.powered),
        }
    )


async def execute_command(
    settings: MqttSettings,
    service: SignService,
    topic: str,
    payload: bytes,
    capabilities: frozenset[str],
) -> dict:
    operation = COMMANDS[topic]
    result = {"operation": operation, "ok": False}
    if operation not in capabilities:
        return {**result, "error": "This control is currently unavailable."}

    try:
        value = payload.decode("ascii")
        if topic == BRIGHTNESS:
            if not re.fullmatch(r"[0-9]{1,3}", value) or int(value) > 100:
                raise ValueError("Brightness must be a whole number between 0 and 100.")
            await service.set_brightness(int(value), ACTOR)
        elif topic == POWER:
            if value not in ("ON", "OFF"):
                raise ValueError("Display power must be ON or OFF.")
            await service.set_power(value == "ON", ACTOR)
        else:
            data = await asyncio.to_thread(_read_local_image, settings, value)
            upload = await service.upload_image(data, ACTOR)
            result["upload_id"] = upload.id
    except UnicodeDecodeError:
        return {**result, "error": "MQTT controls require an ASCII payload."}
    except (ValueError, SignError) as exc:
        return {**result, "error": str(exc)}
    return {**result, "ok": True}


async def run_mqtt(settings: MqttSettings, service: SignService) -> None:
    """Run the broker connection until the application shuts down."""

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=DEVICE_ID, protocol=mqtt.MQTTv5)
    if settings.username:
        client.username_pw_set(settings.username, settings.password)
    if settings.tls:
        client.tls_set()
    client.reconnect_delay_set(min_delay=1, max_delay=60)
    client.max_queued_messages_set(48)
    client.will_set(AVAILABILITY, "offline", qos=1, retain=True)

    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    messages: Queue[tuple[int, str, bytes]] = Queue(maxsize=8)
    generation = 0
    failure_logged = False

    def on_connect_fail(_connection, _userdata):
        nonlocal failure_logged
        if not failure_logged:
            LOG.warning("MQTT broker unreachable. Retrying in the background.")
            failure_logged = True

    def on_connect(connection, _userdata, _flags, reason_code, _properties):
        nonlocal generation, failure_logged
        if reason_code.is_failure:
            if not failure_logged:
                LOG.warning("MQTT broker refused the connection. Check broker credentials and access.")
            failure_logged = True
            return

        failure_logged = False
        generation += 1
        connection.publish(AVAILABILITY, "offline", qos=1, retain=True)
        options = mqtt.SubscribeOptions(qos=0, retainAsPublished=True, retainHandling=2)
        connection.subscribe([(topic, options) for topic in COMMANDS])
        loop.call_soon_threadsafe(wake.set)

    def on_disconnect(_connection, _userdata, _flags, _reason, _properties):
        nonlocal generation
        generation += 1
        loop.call_soon_threadsafe(wake.set)

    def on_message(_connection, _userdata, message):
        if message.retain or message.topic not in COMMANDS or len(message.payload) > 128:
            return
        try:
            messages.put_nowait((generation, message.topic, message.payload))
        except Full:
            LOG.warning("MQTT sign command queue is full. A command was dropped.")
        else:
            loop.call_soon_threadsafe(wake.set)

    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.connect_async(settings.host, settings.port, keepalive=30, clean_start=True)
    client.loop_start()

    published_generation = -1
    capabilities: frozenset[str] = frozenset()
    available_commands: frozenset[str] = frozenset()
    next_status = 0.0
    try:
        while True:
            wake.clear()
            if client.is_connected():
                active_generation = generation
                new_connection = active_generation != published_generation
                if new_connection or loop.time() >= next_status:
                    status = await service.status()
                    if active_generation != generation or not client.is_connected():
                        continue

                    advertised = status.capabilities if status.online else capabilities
                    available_commands = status.capabilities if status.online else frozenset()
                    if new_connection or advertised != capabilities:
                        for topic, payload in discovery_messages(settings.discovery_prefix, advertised).items():
                            client.publish(topic, payload, qos=1, retain=True)
                        capabilities = advertised

                    client.publish(STATE, state_payload(status), qos=1, retain=True)
                    controller_availability = "online" if status.online and available_commands else "offline"
                    client.publish(CONTROLLER_AVAILABILITY, controller_availability, qos=1, retain=True)
                    if new_connection:
                        client.publish(AVAILABILITY, "online", qos=1, retain=True)
                    published_generation = active_generation
                    next_status = loop.time() + settings.interval

                try:
                    received_generation, topic, payload = messages.get_nowait()
                except Empty:
                    pass
                else:
                    if received_generation == generation and client.is_connected():
                        result = await execute_command(settings, service, topic, payload, available_commands)
                        if active_generation == generation and client.is_connected():
                            client.publish(RESULT, json.dumps(result))
                        next_status = 0.0
                    continue

            delay = max(0, next_status - loop.time()) if client.is_connected() else None
            try:
                await asyncio.wait_for(wake.wait(), delay)
            except TimeoutError:
                pass
    finally:
        if client.is_connected():
            message = client.publish(AVAILABILITY, "offline", qos=1, retain=True)
            try:
                await asyncio.to_thread(message.wait_for_publish, 2)
            except (RuntimeError, ValueError):
                pass
        client.disconnect()
        await asyncio.to_thread(client.loop_stop)
