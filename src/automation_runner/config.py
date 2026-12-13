"""Settings from the pod environment."""

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from automation_runner import topics

_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?")
_NAMESPACE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
_SERVICE = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
_MAX_SERVICES = 64
_MAX_ENTITIES = 256


class ConfigError(Exception):
    """The pod environment is not usable."""


@dataclass(frozen=True)
class MqttAccess:
    """The declared MQTT filters of a routine."""

    subscribe: tuple[str, ...]
    publish: tuple[str, ...]


@dataclass(frozen=True)
class HomeAssistantAccess:
    """The declared Home Assistant services and entities of a routine."""

    services: frozenset[str]
    entities: frozenset[str]


@dataclass(frozen=True)
class Config:
    """Settings of one routine."""

    routine: str
    mqtt: MqttAccess | None
    code_dir: Path
    secret_dir: Path
    zone: ZoneInfo
    log_level: str
    version: str
    namespace: str = "automations"
    mqtt_tls: bool = False
    mqtt_ca_file: Path | None = None
    mqtt_port: int | None = None
    home_assistant: HomeAssistantAccess | None = None
    home_assistant_secret_dir: Path = Path("/etc/automation/home-assistant")
    rooms_file: Path = Path("/etc/automation/rooms/rooms.yaml")

    @property
    def identity(self) -> str:
        """Client ID, broker user and topic root of the routine."""
        return f"{self.namespace}-{self.routine}"


def ready_marker(env: Mapping[str, str] = os.environ) -> Path:
    """Return the file that exists while the routine is ready."""
    return Path(env.get("AUTOMATION_RUN_DIR", "/tmp/automation")) / "ready"  # noqa: S108


def heartbeat_file(env: Mapping[str, str] = os.environ) -> Path:
    """Return the file the worker touches while its event loop responds."""
    return Path(env.get("AUTOMATION_RUN_DIR", "/tmp/automation")) / "heartbeat"  # noqa: S108


def _filters(access: dict[str, object], key: str) -> tuple[str, ...]:
    values = access.get(key) or []
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ConfigError(f"AUTOMATION_MQTT {key} must be a list of strings")
    for value in values:
        if not topics.is_valid_filter(value) or value.startswith("$") or value in ("#", "+/#"):
            raise ConfigError(f"AUTOMATION_MQTT {key} has a filter that is not allowed: {value!r}")
    return tuple(values)


def _mqtt_access(text: str | None) -> MqttAccess | None:
    if not text:
        return None
    try:
        access = json.loads(text)
    except json.JSONDecodeError as error:
        raise ConfigError("AUTOMATION_MQTT is not JSON") from error
    if access is None:
        return None
    if not isinstance(access, dict):
        raise ConfigError("AUTOMATION_MQTT must be a JSON object")
    return MqttAccess(_filters(access, "subscribe"), _filters(access, "publish"))


def _ids(access: dict[str, object], key: str, limit: int) -> frozenset[str]:
    values = access.get(key) or []
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ConfigError(f"AUTOMATION_HOME_ASSISTANT {key} must be a list of strings")
    if len(values) > limit:
        raise ConfigError(f"AUTOMATION_HOME_ASSISTANT {key} has more than {limit} items")
    for value in values:
        if not _SERVICE.fullmatch(value):
            raise ConfigError(f"AUTOMATION_HOME_ASSISTANT {key} has an invalid item: {value!r}")
    return frozenset(values)


def _home_assistant_access(text: str | None) -> HomeAssistantAccess | None:
    if not text:
        return None
    try:
        access = json.loads(text)
    except json.JSONDecodeError as error:
        raise ConfigError("AUTOMATION_HOME_ASSISTANT is not JSON") from error
    if access is None:
        return None
    if not isinstance(access, dict):
        raise ConfigError("AUTOMATION_HOME_ASSISTANT must be a JSON object")
    return HomeAssistantAccess(
        _ids(access, "services", _MAX_SERVICES), _ids(access, "entities", _MAX_ENTITIES)
    )


def _flag(env: Mapping[str, str], name: str) -> bool:
    value = env.get(name) or "false"
    if value not in ("true", "false"):
        raise ConfigError(f"{name} must be true or false")
    return value == "true"


def _port(text: str | None) -> int | None:
    if not text:
        return None
    if not (text.isascii() and text.isdigit() and 0 < int(text) < 65536):
        raise ConfigError(f"AUTOMATION_MQTT_PORT is not a port number: {text!r}")
    return int(text)


def load(env: Mapping[str, str] = os.environ) -> Config:
    """Read and check the settings."""
    routine = env.get("AUTOMATION_ROUTINE", "")
    if not _NAME.fullmatch(routine):
        raise ConfigError("AUTOMATION_ROUTINE is missing or not a routine name")
    namespace = env.get("AUTOMATION_NAMESPACE") or "automations"
    if not _NAMESPACE.fullmatch(namespace):
        raise ConfigError("AUTOMATION_NAMESPACE is not a namespace name")
    zone_name = env.get("TZ") or "UTC"
    try:
        zone = ZoneInfo(zone_name)
    except (KeyError, ValueError) as error:
        raise ConfigError(f"TZ is not a known time zone: {zone_name!r}") from error
    level = env.get("AUTOMATION_LOG_LEVEL", "INFO").upper()
    if level not in _LEVELS:
        raise ConfigError(f"AUTOMATION_LOG_LEVEL must be one of {', '.join(_LEVELS)}")
    tls = _flag(env, "AUTOMATION_MQTT_TLS")
    ca_file = env.get("AUTOMATION_MQTT_CA_FILE")
    if ca_file and not tls:
        raise ConfigError("AUTOMATION_MQTT_CA_FILE needs AUTOMATION_MQTT_TLS=true")
    return Config(
        routine=routine,
        mqtt=_mqtt_access(env.get("AUTOMATION_MQTT")),
        code_dir=Path(env.get("AUTOMATION_CODE_DIR", "/etc/automation/code")),
        secret_dir=Path(env.get("AUTOMATION_MQTT_SECRET_DIR", "/etc/automation/mqtt")),
        zone=zone,
        log_level=level,
        version=env.get("AUTOMATION_RUNNER_VERSION", "0.0.0"),
        namespace=namespace,
        mqtt_tls=tls,
        mqtt_ca_file=Path(ca_file) if ca_file else None,
        mqtt_port=_port(env.get("AUTOMATION_MQTT_PORT")),
        home_assistant=_home_assistant_access(env.get("AUTOMATION_HOME_ASSISTANT")),
        home_assistant_secret_dir=Path(
            env.get("AUTOMATION_HOME_ASSISTANT_SECRET_DIR", "/etc/automation/home-assistant")
        ),
        rooms_file=Path(env.get("AUTOMATION_ROOMS_FILE", "/etc/automation/rooms/rooms.yaml")),
    )
