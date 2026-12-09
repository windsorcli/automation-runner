import dataclasses
import subprocess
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


def _certificate(directory: Path, name: str, *arguments: str) -> None:
    command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
    command += ["-keyout", f"{name}.key", "-out", f"{name}.crt", "-subj", f"/CN={name}"]
    subprocess.run([*command, *arguments], cwd=directory, check=True, capture_output=True)  # noqa: S603


@pytest.fixture(scope="session")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A CA, an unrelated CA, and a broker certificate for 127.0.0.1."""
    directory = tmp_path_factory.mktemp("certificates")
    for name in ("ca", "other-ca"):
        _certificate(directory, name, "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    server = ["-CA", "ca.crt", "-CAkey", "ca.key", "-addext", "subjectAltName=IP:127.0.0.1"]
    _certificate(directory, "server", *server, "-addext", "basicConstraints=critical,CA:FALSE")
    return directory


@pytest.fixture
def local_config(config: Config) -> Config:
    return dataclasses.replace(config, mqtt=None)
