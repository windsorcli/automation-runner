"""Turn one light request into the messages that a device's `exposes` allow."""

import logging
import re
from dataclasses import dataclass
from typing import Any

from automation_runner.resolver import ZIGBEE, Device

logger = logging.getLogger("runtime")

_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")
_WHITE = (0.3127, 0.3290)


@dataclass(frozen=True)
class Request:
    """A checked light request; `None` means the value is not set."""

    state: str | None = None
    brightness: float | None = None
    color_temp: float | None = None
    color: str | None = None


def _number(value: object, what: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= value <= high:
        raise ValueError(f"{what} must be a number from {low:g} to {high:g}: {value!r}")
    return value


def check(
    state: str | None, brightness: float | None, color_temp: float | None, color: str | None
) -> Request:
    """Return the request, or raise `ValueError` for no value, a bad value, or a conflict."""
    if state is None and brightness is None and color_temp is None and color is None:
        raise ValueError("light needs at least one of state, brightness, color_temp, color")
    if state is not None and state not in ("ON", "OFF"):
        raise ValueError(f"state must be 'ON' or 'OFF': {state!r}")
    if brightness is not None:
        _number(brightness, "brightness", 0, 100)
    if color_temp is not None:
        _number(color_temp, "color_temp", 1000, 10000)
    if color is not None and not (isinstance(color, str) and _COLOR.fullmatch(color)):
        raise ValueError(f"color must be '#RRGGBB': {color!r}")
    if brightness is not None:
        if state == "OFF" and brightness >= 1:
            raise ValueError("state 'OFF' conflicts with a brightness of 1 or more")
        if state == "ON" and brightness < 1:
            raise ValueError("state 'ON' conflicts with a brightness of less than 1")
    return Request(state, brightness, color_temp, color)


def _expose(device: Device) -> dict[str, Any] | None:
    items = [item for item in device.exposes if isinstance(item, dict)]
    for kind in ("light", "switch"):
        found = next((item for item in items if item.get("type") == kind), None)
        if found is not None:
            return found
    return None


def _features(expose: dict[str, Any]) -> dict[str, dict[str, Any]]:
    listed = expose.get("features")
    features = [f for f in listed if isinstance(f, dict)] if isinstance(listed, list) else []
    return {str(f["name"]): f for f in features if f.get("name") and f.get("property")}


def _clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def _xy(color: str) -> tuple[float, float]:
    def linear(channel: str) -> float:
        c = int(channel, 16) / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(color[i : i + 2]) for i in (1, 3, 5))
    x = 0.4124 * r + 0.3576 * g + 0.1805 * b
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    total = x + y + z
    return _WHITE if total == 0 else (round(x / total, 4), round(y / total, 4))


def _numbers(feature: dict[str, Any], *names: str) -> list[float] | None:
    values = [feature.get(name) for name in names]
    numbers = [v for v in values if isinstance(v, int | float) and not isinstance(v, bool)]
    return [float(v) for v in numbers] if len(numbers) == len(values) else None


def _color_temp(feature: dict[str, Any], kelvin: float, zigbee: bool) -> int | None:
    if zigbee:
        mireds = round(1e6 / kelvin)
        limits = _numbers(feature, "value_min", "value_max")
        return mireds if limits is None else round(_clamp(mireds, *limits))
    found = _numbers(feature, "value_min", "value_max", "kelvin_min", "kelvin_max")
    if found is None or found[3] <= found[2]:
        return None
    low, high, k_low, k_high = found
    ratio = (_clamp(kelvin, k_low, k_high) - k_low) / (k_high - k_low)
    return round(low + ratio * (high - low))


def _brightness(feature: dict[str, Any], percent: float, zigbee: bool) -> int:
    low = feature.get("value_min", 0)
    high = feature.get("value_max", 254 if zigbee else 100)
    return round(_clamp(round(percent * high / 100), max(low, 1), high))


def plan(device: Device, request: Request) -> list[tuple[str, Any]] | None:
    """Return the `(property, value)` pairs for the device, in send order.

    Returns None when the device has no `light` or `switch` expose. A value with no
    feature is left out and logged at debug.
    """
    expose = _expose(device)
    if expose is None:
        return None
    features = _features(expose)
    zigbee = device.bridge == ZIGBEE
    steps: list[tuple[str, Any]] = []

    def skip(what: str) -> None:
        logger.debug("%s has no %s feature; skipped", device.key, what)

    def set_state(value: str) -> None:
        state = features.get("state")
        if state is None:
            skip("state")
        else:
            steps.append((state["property"], state.get(f"value_{value.lower()}", value)))

    brightness = request.brightness
    if brightness is None:
        if request.state is not None:
            set_state(request.state)
    elif brightness < 1:
        set_state("OFF")
    elif "brightness" in features:
        feature = features["brightness"]
        steps.append((feature["property"], _brightness(feature, brightness, zigbee)))
    elif "state" in features:
        set_state("ON")
    else:
        skip("brightness")
    if request.color_temp is not None:
        temp = features.get("color_temp")
        value = None if temp is None else _color_temp(temp, request.color_temp, zigbee)
        if temp is None or value is None:
            skip("color_temp")
        else:
            steps.append((temp["property"], value))
    if request.color is not None:
        xy = features.get("color_xy")
        if xy is None:
            skip("color_xy")
        else:
            x, y = _xy(request.color)
            steps.append((xy["property"], {"x": x, "y": y}))
    return steps
