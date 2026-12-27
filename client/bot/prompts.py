from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
PROMPT_VERSION_LENGTH = 12


@dataclass(frozen=True)
class PromptInfo:
    """Metadata for a tracked prompt file."""

    name: str
    version: str
    sha256: str
    chars: int


def _validate_prompt_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("prompt name must be a non-empty string")
    if "\x00" in name or "/" in name or "\\" in name or name in {".", ".."}:
        raise ValueError(f"invalid prompt name: {name!r}")
    if name != name.strip():
        raise ValueError(f"invalid prompt name: {name!r}")
    return name


@lru_cache(maxsize=None)
def load_prompt(name: str) -> str:
    """Return the tracked system prompt for a persona."""
    name = _validate_prompt_name(name)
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


@lru_cache(maxsize=None)
def prompt_info(name: str) -> PromptInfo:
    """Return content hash/version metadata for a prompt file.

    The version is the leading 12 hex characters of the SHA-256 of the
    normalized prompt text. It changes whenever the tracked prompt changes.
    """
    text = load_prompt(name)
    digest = sha256(text.encode("utf-8")).hexdigest()
    return PromptInfo(
        name=name,
        version=digest[:PROMPT_VERSION_LENGTH],
        sha256=digest,
        chars=len(text),
    )


def prompt_version(name: str) -> str:
    return prompt_info(name).version


def prompt_hash(name: str) -> str:
    return prompt_info(name).sha256


def reload_prompts() -> None:
    """Clear cached prompt text and metadata so files are re-read on next use."""
    load_prompt.cache_clear()
    prompt_info.cache_clear()


# Readability aliases for callers/admin helpers.
clear_prompt_cache = reload_prompts
reload_prompt = reload_prompts
get_prompt_info = prompt_info
