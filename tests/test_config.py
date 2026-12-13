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


def test_reads_the_http_access() -> None:
    entries = [
        {"host": "api.example.com", "port": 8443, "header": "Authorization"},
        {"host": "hooks.example.org"},
        {"host": "*"},
    ]
    loaded = config.load(env(AUTOMATION_HTTP=json.dumps(entries)))
    assert loaded.http == config.HttpAccess(
        (
            config.HttpHost("api.example.com", 8443, "Authorization"),
            config.HttpHost("hooks.example.org", 443, None),
        ),
        open=True,
    )
    assert loaded.http_secret_dir == Path("/etc/automation/http")
    assert config.load(env()).http is None
    named = config.load(env(AUTOMATION_HTTP='[{"host": "a.example.com"}]')).http
    assert named is not None
    assert not named.open


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        '{"host": "a.example.com"}',
        '["a.example.com"]',
        '[{"host": "10.0.0.1"}]',
        '[{"host": "*.example.com"}]',
        '[{"host": "printer.local"}]',
        '[{"host": "api.svc.cluster.local"}]',
        '[{"host": "localhost"}]',
        '[{"host": "API.example.com"}]',
        '[{"host": "a.example.com", "port": 0}]',
        '[{"host": "a.example.com", "port": "443"}]',
        '[{"host": "a.example.com", "header": "Bad Name"}]',
        '[{"host": "a.example.com", "extra": 1}]',
        '[{"host": "a.example.com"}, {"host": "a.example.com"}]',
        '[{"host": "*", "port": 443}]',
        '[{"host": "*", "header": "Authorization"}]',
        json.dumps([{"host": f"h{index}.example.com"} for index in range(9)]),
    ],
)
def test_refuses_bad_http_access(text: str) -> None:
    with pytest.raises(config.ConfigError):
        config.load(env(AUTOMATION_HTTP=text))


def test_reads_the_weather_connection() -> None:
    plain = config.load(env())
    assert plain.weather is False
    assert plain.location_dir == Path("/etc/automation/location")
    loaded = config.load(env(AUTOMATION_WEATHER="true", AUTOMATION_LOCATION_DIR="/home/loc"))
    assert (loaded.weather, loaded.location_dir) == (True, Path("/home/loc"))


def test_reads_the_discovery_flag() -> None:
    assert config.load(env()).discovery is False
    assert config.load(env(AUTOMATION_DISCOVERY="true")).discovery is True
