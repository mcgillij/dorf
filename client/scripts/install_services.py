"""Render DORF's optional user units for the current checkout and Poetry."""

import json
import shutil
from pathlib import Path

CLIENT_DIR = Path(__file__).resolve().parents[1]
UNITS = ("derfbot.service", "derf-whisper-worker.service", "dorf-api.service")


def install_services(client_dir: Path, destination: Path) -> None:
    executable = shutil.which("poetry")
    if not executable:
        raise SystemExit("Poetry must be on PATH to install the user services")
    root = str(client_dir.resolve().parent)
    poetry = str(Path(executable).absolute())
    if any(c in root or c in poetry for c in "\r\n"):
        raise SystemExit("Service paths cannot contain newlines")

    # WorkingDirectory takes the entire value, while ExecStart tokenizes its
    # command. Escape systemd specifiers in both and quote the executable.
    destination.mkdir(parents=True, exist_ok=True)
    for name in UNITS:
        template = (client_dir / "deploy/systemd" / name).read_text()
        unit = template.format(
            root=root.replace("%", "%%"),
            poetry=json.dumps(poetry.replace("%", "%%"), ensure_ascii=False),
        )
        (destination / name).write_text(unit)


if __name__ == "__main__":
    install_services(CLIENT_DIR, Path.home() / ".config/systemd/user")
