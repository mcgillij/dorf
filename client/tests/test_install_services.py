import shutil
import subprocess

import pytest

from scripts import install_services


@pytest.mark.parametrize("directory", ["checkout-a", "checkout b with 100% spaces"])
def test_staged_units_use_their_checkout_and_current_poetry(monkeypatch, tmp_path, directory):
    root = tmp_path / directory
    client = root / "client"
    api = root / "api"
    api.mkdir(parents=True)
    shutil.copytree(install_services.CLIENT_DIR / "deploy/systemd", client / "deploy/systemd")
    poetry = tmp_path / "bin with spaces/poetry"
    poetry.parent.mkdir(parents=True)
    poetry.write_text("#!/bin/sh\nexit 0\n")
    poetry.chmod(0o755)
    monkeypatch.setattr(install_services.shutil, "which", lambda _: str(poetry))
    destination = tmp_path / "units"
    install_services.install_services(client, destination)

    assert {path.name for path in destination.iterdir()} == set(install_services.UNITS)
    escaped_client = str(client).replace("%", "%%")
    escaped_api = str(api).replace("%", "%%")
    for name in install_services.UNITS:
        text = (destination / name).read_text()
        project = api if name == "dorf-api.service" else client
        lines = text.splitlines()
        assert f"WorkingDirectory={project}".replace("%", "%%") in lines
        assert f'ExecStart="{poetry}" run ' in text
        assert "UMask=0077" in lines
        assert "ProtectSystem=strict" in lines
        assert "PrivateTmp=true" in lines
        assert "NoNewPrivileges=true" in lines
        assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6" in lines
        assert "TimeoutStopSec=35" in lines
        env_rel = "api/.env" if name == "dorf-api.service" else "client/.env"
        env_path = str(root / env_rel).replace("%", "%%")
        assert f"EnvironmentFile=-{env_path}" in lines
        assert escaped_client in text
        if name == "dorf-api.service":
            assert escaped_api in text
        assert "{root}" not in text and "{poetry}" not in text
        assert "{client_path}" not in text and "{api_path}" not in text
        assert "{client_env}" not in text and "{api_env}" not in text


@pytest.mark.parametrize("directory", ["checkout-a", "checkout b with 100% spaces"])
def test_staged_units_pass_systemd_verify_when_available(monkeypatch, tmp_path, directory):
    analyzer = shutil.which("systemd-analyze")
    if not analyzer:
        pytest.skip("systemd-analyze not available")
    root = tmp_path / directory
    client = root / "client"
    api = root / "api"
    api.mkdir(parents=True)
    shutil.copytree(install_services.CLIENT_DIR / "deploy/systemd", client / "deploy/systemd")
    poetry = tmp_path / "bin with spaces/poetry"
    poetry.parent.mkdir(parents=True)
    poetry.write_text("#!/bin/sh\nexit 0\n")
    poetry.chmod(0o755)
    monkeypatch.setattr(install_services.shutil, "which", lambda _: str(poetry))
    destination = tmp_path / "units"
    install_services.install_services(client, destination)

    for unit in destination.iterdir():
        completed = subprocess.run(
            [analyzer, "verify", str(unit)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr


def test_missing_poetry_leaves_destination_untouched(monkeypatch, tmp_path):
    monkeypatch.setattr(install_services.shutil, "which", lambda _: None)
    destination = tmp_path / "units"
    with pytest.raises(SystemExit, match="Poetry"):
        install_services.install_services(install_services.CLIENT_DIR, destination)
    assert not destination.exists()
