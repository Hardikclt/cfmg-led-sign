"""Load HAOS options or a standalone JSON configuration."""

import json
import math
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from typing import TYPE_CHECKING

from .images import MAX_FILE_BYTES, RESIZE_MODES

if TYPE_CHECKING:
    from .mqtt import MqttSettings

_LOCAL_NETWORKS = tuple(IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_DEFAULT_PORTS = {"sdk2": 10001, "sdk1": 9527, "c08l_native": 9527}


class ConfigError(ValueError):
    """Configuration must be corrected before starting the application."""


@dataclass(frozen=True)
class DiscordSettings:
    token: str = field(repr=False)
    guild_id: int
    channel_id: int
    role_ids: frozenset[int]
    default_brightness: int = 100
    watch_images: bool = False


@dataclass(frozen=True)
class Settings:
    sign_ip: str
    controller_protocol: str
    sign_port: int
    connection_timeout: float
    connection_retries: int
    writes_enabled: bool
    expected_model: str | None
    expected_firmware: str | None
    expected_device_id: str | None
    resize_mode: str
    history_retention: int
    log_level: str
    discord: DiscordSettings | None
    mqtt: "MqttSettings | None"


def _string(options: dict, key: str, default: str = "") -> str:
    value = options.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{key} must be a string.")
    return value.strip()


def _number(options: dict, key: str, default, low, high):
    value = options.get(key, default)
    allowed_types = (int,) if isinstance(default, int) else (int, float)
    if type(value) not in allowed_types or not low <= value <= high or not math.isfinite(value):
        raise ConfigError(f"{key} must be between {low} and {high}.")
    return value


def _flag(options: dict, key: str, default: bool = False) -> bool:
    value = options.get(key, default)
    if type(value) is not bool:
        raise ConfigError(f"{key} must be true or false.")
    return value


def _id(value, label: str) -> int:
    if type(value) not in (int, str):
        raise ConfigError(f"{label} must contain Discord IDs.")
    normalized = str(value)
    if not normalized.isascii() or not normalized.isdecimal() or len(normalized) > 20:
        raise ConfigError(f"{label} must contain Discord IDs.")
    number = int(normalized)
    if not 0 < number < 2**64:
        raise ConfigError(f"{label} must contain Discord IDs.")
    return number


def load_settings(path: Path) -> Settings:
    try:
        options = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError("Could not read the options file as JSON.") from exc
    if not isinstance(options, dict):
        raise ConfigError("The options file must contain a JSON object.")

    sign_ip = _string(options, "sign_ip")
    if not sign_ip:
        raise ConfigError("Set sign_ip to your sign controller's private LAN IPv4 address.")
    try:
        address = IPv4Address(sign_ip)
    except ValueError as exc:
        raise ConfigError("sign_ip must be a local IPv4 address.") from exc
    if not any(address in network for network in _LOCAL_NETWORKS):
        raise ConfigError("sign_ip must be a private LAN IPv4 address.")
    controller_protocol = _string(options, "controller_protocol", "sdk2").lower()
    if controller_protocol not in _DEFAULT_PORTS:
        raise ConfigError("controller_protocol must be sdk2, sdk1, or c08l_native.")
    writes = _flag(options, "writes_enabled")
    if writes and controller_protocol == "sdk1":
        raise ConfigError("Set writes_enabled to false for SDK 1.0 discovery.")
    model = _string(options, "expected_model") or None
    firmware = _string(options, "expected_firmware") or None
    device_id = _string(options, "expected_device_id") or None
    if writes and not all((model, firmware, device_id)):
        raise ConfigError("To enable writes, enter the model, firmware, and device ID from discovery.")

    resize_mode = _string(options, "resize_mode", "fit").lower()
    if resize_mode not in RESIZE_MODES:
        raise ConfigError("resize_mode must be fit, crop, or stretch.")
    log_level = _string(options, "log_level", "INFO").upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise ConfigError("log_level must be DEBUG, INFO, WARNING, or ERROR.")
    default_brightness = _number(options, "default_brightness", 100, 0, 100)

    discord = None
    token = _string(options, "discord_token")
    if token:
        guild_id = _id(options.get("discord_guild_id"), "discord_guild_id")
        channel_id = _id(options.get("discord_channel_id"), "discord_channel_id")
        roles = options.get("discord_role_ids")
        if not isinstance(roles, list) or not roles:
            raise ConfigError("Configure one or more discord_role_ids before enabling Discord.")
        role_ids = frozenset(_id(value, "discord_role_ids") for value in roles)
        if guild_id in role_ids:
            raise ConfigError("Choose explicit Discord roles instead of @everyone.")
        discord = DiscordSettings(
            token, guild_id, channel_id, role_ids, default_brightness, _flag(options, "discord_watch_images")
        )

    mqtt = None
    mqtt_host = _string(options, "mqtt_host")
    if mqtt_host:
        from .mqtt import MqttSettings

        prefix = _string(options, "mqtt_discovery_prefix", "homeassistant")
        if not prefix or any(value in prefix for value in "#+\0 ") or prefix.strip("/") != prefix:
            raise ConfigError("mqtt_discovery_prefix must be a valid MQTT topic prefix.")
        mqtt = MqttSettings(
            host=mqtt_host,
            port=_number(options, "mqtt_port", 1883, 1, 65535),
            username=_string(options, "mqtt_username") or None,
            password=_string(options, "mqtt_password") or None,
            tls=_flag(options, "mqtt_tls"),
            discovery_prefix=prefix,
            interval=_number(options, "mqtt_status_interval", 30.0, 5, 3600),
            max_image_bytes=MAX_FILE_BYTES,
        )

    return Settings(
        sign_ip=sign_ip,
        controller_protocol=controller_protocol,
        sign_port=_number(options, "sign_port", _DEFAULT_PORTS[controller_protocol], 1, 65535),
        connection_timeout=_number(options, "connection_timeout", 5.0, 0.25, 30),
        connection_retries=_number(options, "connection_retries", 2, 0, 5),
        writes_enabled=writes,
        expected_model=model,
        expected_firmware=firmware,
        expected_device_id=device_id,
        resize_mode=resize_mode,
        history_retention=_number(options, "history_retention", 25, 2, 500),
        log_level=log_level,
        discord=discord,
        mqtt=mqtt,
    )
