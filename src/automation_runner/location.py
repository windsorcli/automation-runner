"""The location of the home, from the files that the chart mounts."""

import math
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Location:
    """A latitude and a longitude in degrees; north and east are positive."""

    latitude: float
    longitude: float


def _read(directory: Path, name: str, limit: float) -> float:
    path = directory / name
    try:
        text = path.read_text().strip()
    except OSError:
        raise ValueError(f"the file {path} is not readable") from None
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"the file {path} does not hold a number") from None
    if not math.isfinite(value) or abs(value) > limit:
        raise ValueError(f"the file {path} must hold a number from -{limit:g} to {limit:g}")
    return value


def read(directory: Path) -> Location:
    """Read `latitude` and `longitude` from `directory`, or raise `ValueError`."""
    return Location(_read(directory, "latitude", 90), _read(directory, "longitude", 180))
