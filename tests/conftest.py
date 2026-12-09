import dataclasses
from collections.abc import Iterator
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from automation_runner import triggers
from automation_runner.config import Config, MqttAccess


@pytest.fixture(autouse=True)
def fresh_registry() -> Iterator[None]:
    triggers.current = triggers.Registry(("sensors/#",))
    yield
    triggers.current = triggers.Registry()


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AUTOMATION_RUN_DIR", str(tmp_path / "run"))
    (tmp_path / "code").mkdir()
    return Config(
        routine="hall-lights",
        mqtt=MqttAccess(("sensors/#",), ("lights/+/set",)),
        code_dir=tmp_path / "code",
        secret_dir=tmp_path / "secret",
        zone=ZoneInfo("UTC"),
        log_level="INFO",
        version="1.2.3",
    )


@pytest.fixture
def local_config(config: Config) -> Config:
    return dataclasses.replace(config, mqtt=None)
