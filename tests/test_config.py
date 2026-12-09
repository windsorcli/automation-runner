import json
from pathlib import Path

import pytest

from automation_runner import config


def env(**values: str) -> dict[str, str]:
    return {"AUTOMATION_ROUTINE": "hall-lights", **values}


def test_the_namespace_starts_the_identity() -> None:
    assert config.load(env(AUTOMATION_NAMESPACE="home")).identity == "home-hall-lights"
    with pytest.raises(config.ConfigError):
        config.load(env(AUTOMATION_NAMESPACE="a/#"))


def test_reads_the_mqtt_access() -> None:
    access = {"subscribe": ["sensors/#"], "publish": None, "extra": 1}
    loaded = config.load(env(AUTOMATION_MQTT=json.dumps(access), TZ="America/Chicago"))
    assert loaded.mqtt == config.MqttAccess(("sensors/#",), ())
    assert loaded.identity == "automations-hall-lights"
    assert str(loaded.zone) == "America/Chicago"


def test_has_no_mqtt_connection_by_default() -> None:
    assert config.load(env()).mqtt is None


def test_reads_the_tls_settings() -> None:
    plain = config.load(env())
    assert (plain.mqtt_tls, plain.mqtt_ca_file, plain.mqtt_port) == (False, None, None)
    values = env(AUTOMATION_MQTT_TLS="true", AUTOMATION_MQTT_CA_FILE="/ca.crt")
    loaded = config.load({**values, "AUTOMATION_MQTT_PORT": "8883"})
    assert (loaded.mqtt_tls, loaded.mqtt_ca_file, loaded.mqtt_port) == (True, Path("/ca.crt"), 8883)


@pytest.mark.parametrize(
    "values",
    [
        {"AUTOMATION_ROUTINE": "Bad_Name"},
        {"AUTOMATION_MQTT": "not json"},
        {"AUTOMATION_MQTT": '{"subscribe": "a"}'},
        {"AUTOMATION_MQTT": '{"subscribe": ["#"]}'},
        {"AUTOMATION_MQTT": '{"publish": ["+/#"]}'},
        {"AUTOMATION_MQTT": '{"subscribe": ["$SYS/x"]}'},
        {"TZ": "Mars/Olympus"},
        {"AUTOMATION_LOG_LEVEL": "loud"},
        {"AUTOMATION_MQTT_TLS": "yes"},
        {"AUTOMATION_MQTT_CA_FILE": "/ca.crt"},
        {"AUTOMATION_MQTT_PORT": "0"},
        {"AUTOMATION_MQTT_PORT": "mqtt"},
    ],
)
def test_refuses_bad_settings(values: dict[str, str]) -> None:
    with pytest.raises(config.ConfigError):
        config.load(env(**values))
