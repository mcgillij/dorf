"""Render DORF's optional user units for the current checkout and Poetry."""

import json
import shutil
from pathlib import Path

CLIENT_DIR = Path(__file__).resolve().parents[1]
UNITS = ("derfbot.service", "derf-whisper-worker.service", "dorf-api.service")


def _unit_path(path: Path) -> str:
    """Quote one systemd list-valued path (spaces and percent specifiers)."""
    return json.dumps(str(path).replace("%", "%%"), ensure_ascii=False)


def _unit_env_path(path: Path) -> str:
    """Escape a single-path setting (EnvironmentFile takes the whole value)."""
    return str(path).replace("%", "%%")


def install_services(client_dir: Path, destination: Path) -> None:
    executable = shutil.which("poetry")
    if not executable:
        raise SystemExit("Poetry must be on PATH to install the user services")
    client_path = client_dir.resolve()
    root_path = client_path.parent
    root = str(root_path)
    api_path = root_path / "api"
    poetry = str(Path(executable).absolute())
    paths = (root, str(client_path), str(api_path), poetry)
    if any(c in value for value in paths for c in "\r\n"):
        raise SystemExit("Service paths cannot contain newlines")

    # WorkingDirectory takes the entire value, while ExecStart tokenizes its
    # command. Escape systemd specifiers in both and quote list-valued paths.
    destination.mkdir(parents=True, exist_ok=True)
    for name in UNITS:
        template = (client_dir / "deploy/systemd" / name).read_text()
        unit = template.format(
            root=root.replace("%", "%%"),
            poetry=json.dumps(poetry.replace("%", "%%"), ensure_ascii=False),
            client_path=_unit_path(client_path),
            api_path=_unit_path(api_path),
            client_env=_unit_env_path(client_path / ".env"),
            api_env=_unit_env_path(api_path / ".env"),
        )
        (destination / name).write_text(unit)


if __name__ == "__main__":
    install_services(CLIENT_DIR, Path.home() / ".config/systemd/user")
