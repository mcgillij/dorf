from functools import lru_cache
from pathlib import Path

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"


@lru_cache(maxsize=None)
def load_prompt(name: str) -> str:
    """Return the tracked system prompt for a persona."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("prompt name must be a non-empty string")
    if "\x00" in name or "/" in name or "\\" in name or name in {".", ".."}:
        raise ValueError(f"invalid prompt name: {name!r}")
    base = PROMPT_DIR.resolve()
    path = (base / f"{name}.txt").resolve()
    if path.parent != base:
        raise ValueError(f"invalid prompt name: {name!r}")
    if not path.is_file():
        raise FileNotFoundError(f"prompt not found: {name}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FileNotFoundError(f"prompt not found: {name}") from exc
    text = text.rstrip("\r\n")
    if not text.strip():
        raise ValueError(f"prompt is empty: {name}")
    return text
