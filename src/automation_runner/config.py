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
_EVENT_TYPE = re.compile(r"[a-z0-9_]{1,64}")
_REFUSED_EVENTS = ("state_changed", "call_service")
_MAX_EVENTS = 16
_HOST = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?")
_TOKEN = re.compile(r"[-!#$%&'*+.^_`|~0-9A-Za-z]{1,128}")
_MAX_HTTP_HOSTS = 8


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
    events: frozenset[str] = frozenset()

    @property
    def connects(self) -> bool:
        """Whether the routine needs the Home Assistant WebSocket, not only relayed events."""
        return bool(self.services or self.entities or not self.events)


@dataclass(frozen=True)
class HttpHost:
    """A declared external host, and the name of its header from a Secret."""

    host: str
    port: int = 443
    header: str | None = None


@dataclass(frozen=True)
class HttpAccess:
    """The declared external hosts of a routine, and whether it has the `"*"` entry."""

    hosts: tuple[HttpHost, ...]
    open: bool = False

    def named(self, host: str) -> HttpHost | None:
        """Return the entry of a named host, or None when it is not declared."""
        return next((entry for entry in self.hosts if entry.host == host), None)


def is_public_host(host: str) -> bool:
    """Return True for a DNS name that is not an IP address and not a local name."""
    return (
        len(host) <= 253
        and _HOST.fullmatch(host) is not None
        and not (host == "local" or host.endswith(".local"))
    )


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
    http: HttpAccess | None = None
    http_secret_dir: Path = Path("/etc/automation/http")
    weather: bool = False
    discovery: bool = False
    location_dir: Path = Path("/etc/automation/location")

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


def _events(access: dict[str, object]) -> frozenset[str]:
    values = access.get("events") or []
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ConfigError("AUTOMATION_HOME_ASSISTANT events must be a list of strings")
    if len(values) > _MAX_EVENTS:
        raise ConfigError(f"AUTOMATION_HOME_ASSISTANT events has more than {_MAX_EVENTS} items")
    for value in values:
        if not _EVENT_TYPE.fullmatch(value) or value in _REFUSED_EVENTS:
            raise ConfigError(
                f"AUTOMATION_HOME_ASSISTANT events has an item that is not allowed: {value!r}"
            )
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
        _ids(access, "services", _MAX_SERVICES),
        _ids(access, "entities", _MAX_ENTITIES),
        _events(access),
    )


def _http_host(entry: object) -> HttpHost | None:
    if not isinstance(entry, dict) or not isinstance(entry.get("host"), str):
        raise ConfigError("AUTOMATION_HTTP must be a list of objects with a host")
    host, port, header = entry["host"], entry.get("port", 443), entry.get("header")
    if host == "*":
        if set(entry) != {"host"}:
            raise ConfigError('AUTOMATION_HTTP has a "*" entry with a port or a header')
        return None
    if not is_public_host(host):
        raise ConfigError(f"AUTOMATION_HTTP has a host that is not allowed: {host!r}")
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
        raise ConfigError(f"AUTOMATION_HTTP has a port that is not valid for {host!r}")
    if header is not None and not (isinstance(header, str) and _TOKEN.fullmatch(header)):
        raise ConfigError(f"AUTOMATION_HTTP has a header name that is not valid for {host!r}")
    if set(entry) - {"host", "port", "header"}:
        raise ConfigError(f"AUTOMATION_HTTP has an unknown key for {host!r}")
    return HttpHost(host, port, header)


def _http_access(text: str | None) -> HttpAccess | None:
    if not text:
        return None
    try:
        entries = json.loads(text)
    except json.JSONDecodeError as error:
        raise ConfigError("AUTOMATION_HTTP is not JSON") from error
    if entries is None:
        return None
    if not isinstance(entries, list):
        raise ConfigError("AUTOMATION_HTTP must be a JSON list")
    if len(entries) > _MAX_HTTP_HOSTS:
        raise ConfigError(f"AUTOMATION_HTTP has more than {_MAX_HTTP_HOSTS} hosts")
    names = [entry.get("host") if isinstance(entry, dict) else None for entry in entries]
    if len(set(map(str, names))) != len(names):
        raise ConfigError("AUTOMATION_HTTP has a host more than one time")
    hosts = [_http_host(entry) for entry in entries]
    named = tuple(host for host in hosts if host is not None)
    return HttpAccess(named, open=len(named) < len(hosts))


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
        http=_http_access(env.get("AUTOMATION_HTTP")),
        http_secret_dir=Path(env.get("AUTOMATION_HTTP_SECRET_DIR", "/etc/automation/http")),
        weather=_flag(env, "AUTOMATION_WEATHER"),
        discovery=_flag(env, "AUTOMATION_DISCOVERY"),
        location_dir=Path(env.get("AUTOMATION_LOCATION_DIR", "/etc/automation/location")),
    )
