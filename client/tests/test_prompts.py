"""Tests for tracked persona prompt loading."""

from pathlib import Path

import pytest

from bot import prompts
from bot.prompts import PROMPT_DIR, load_prompt

PROMPT_DIR_PATH = Path(__file__).resolve().parents[1] / "bot" / "prompts"


@pytest.fixture(autouse=True)
def clear_prompt_cache():
    prompts.load_prompt.cache_clear()
    yield
    prompts.load_prompt.cache_clear()


def test_prompt_dir_points_at_tracked_package_data():
    assert Path(PROMPT_DIR) == PROMPT_DIR_PATH
    for name in ("derf", "nic", "summarizer"):
        path = Path(PROMPT_DIR) / f"{name}.txt"
        assert path.is_file()
        assert path.stat().st_size > 0


def test_derf_prompt_loads_exact_tracked_text():
    text = load_prompt("derf")
    assert text == (PROMPT_DIR_PATH / "derf.txt").read_text(encoding="utf-8").rstrip("\r\n")
    assert "# Role and Context" in text
    assert "Birthright" in text


def test_nic_prompt_loads_exact_tracked_text():
    text = load_prompt("nic")
    assert text == (PROMPT_DIR_PATH / "nic.txt").read_text(encoding="utf-8").rstrip("\r\n")
    assert "# Role and Context" in text
    assert "Nicole" in text
    assert "QA" in text
    assert "# Unhinged Level" in text


def test_summarizer_prompt_loads_exact_tracked_text():
    text = load_prompt("summarizer")
    assert text == (PROMPT_DIR_PATH / "summarizer.txt").read_text(encoding="utf-8").rstrip("\r\n")
    assert text.startswith("Please provide a concise summary")
    assert "unnecessary details" in text


def test_load_prompt_caches_result(monkeypatch):
    first = load_prompt("derf")
    monkeypatch.setattr(prompts, "PROMPT_DIR", Path("/nonexistent"))
    # Cached value is returned without re-reading disk.
    assert load_prompt("derf") == first


def test_unknown_prompt_raises_file_not_found():
    with pytest.raises(FileNotFoundError):
        load_prompt("does-not-exist")


def test_invalid_prompt_names_raise_value_error():
    for name in ("", "  ", "../derf", "sub/derf", ".."):
        with pytest.raises(ValueError):
            load_prompt(name)


def test_empty_prompt_file_raises_value_error(tmp_path, monkeypatch):
    (tmp_path / "empty.txt").write_text("\n  \n", encoding="utf-8")
    monkeypatch.setattr(prompts, "PROMPT_DIR", tmp_path)
    with pytest.raises(ValueError):
        load_prompt("empty")
