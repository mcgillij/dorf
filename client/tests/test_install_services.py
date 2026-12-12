import shutil

import pytest

from scripts import install_services


@pytest.mark.parametrize("directory", ["checkout-a", "checkout b with 100% spaces"])
def test_staged_units_use_their_checkout_and_current_poetry(monkeypatch, tmp_path, directory):
    root = tmp_path / directory
    client = root / "client"
    shutil.copytree(install_services.CLIENT_DIR / "deploy/systemd", client / "deploy/systemd")
    poetry = tmp_path / "bin with spaces/poetry"
    monkeypatch.setattr(install_services.shutil, "which", lambda _: str(poetry))
    destination = tmp_path / "units"
    install_services.install_services(client, destination)

    assert {path.name for path in destination.iterdir()} == set(install_services.UNITS)
    for name in install_services.UNITS:
        text = (destination / name).read_text()
        project = root / "api" if name == "dorf-api.service" else client
        assert f"WorkingDirectory={project}".replace("%", "%%") in text.splitlines()
        assert f'ExecStart="{poetry}" run ' in text
        assert "{root}" not in text and "{poetry}" not in text


def test_missing_poetry_leaves_destination_untouched(monkeypatch, tmp_path):
    monkeypatch.setattr(install_services.shutil, "which", lambda _: None)
    destination = tmp_path / "units"
    with pytest.raises(SystemExit, match="Poetry"):
        install_services.install_services(install_services.CLIENT_DIR, destination)
    assert not destination.exists()
