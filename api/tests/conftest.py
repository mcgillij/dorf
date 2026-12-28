import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _isolate_api_media_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("API_MEDIA_DIR", str(tmp_path / "api-media"))
