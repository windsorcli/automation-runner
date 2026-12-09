import pytest

from automation_runner import RegistrationError, cron, every, mqtt, triggers


async def handler(event: object) -> None:
    return None


def test_registers_each_trigger() -> None:
    mqtt.on("sensors/+/action")(handler)
    every(seconds=5)(handler)
    cron("0 23 * * *")(handler)
    assert [s.topic_filter for s in triggers.current.subscriptions] == ["sensors/+/action"]
    assert [t.label for t in triggers.current.timers] == ["every 5s", "cron 0 23 * * *"]


@pytest.mark.parametrize("topic_filter", ["lights/x", "#", "sensors/#/x"])
def test_refuses_a_filter_outside_the_access(topic_filter: str) -> None:
    with pytest.raises(RegistrationError):
        mqtt.on(topic_filter)


def test_refuses_mqtt_without_a_connection() -> None:
    triggers.current = triggers.Registry()
    with pytest.raises(RegistrationError):
        mqtt.on("sensors/x")


def test_refuses_a_sync_handler() -> None:
    def blocking(event: object) -> None:
        return None

    with pytest.raises(RegistrationError):
        every(seconds=5)(blocking)  # type: ignore[arg-type]


@pytest.mark.parametrize("seconds", [0, 0.5, float("inf"), float("nan")])
def test_refuses_a_bad_interval(seconds: float) -> None:
    with pytest.raises(RegistrationError):
        every(seconds=seconds)


def test_refuses_a_bad_cron() -> None:
    with pytest.raises(RegistrationError):
        cron("often")
