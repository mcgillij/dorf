"""Per-persona runtime configuration for the bots.

Defaults live in the tracked ``bot/personas.toml`` file. ``DORF_PERSONA_CONFIG``
can point at an additional TOML file whose persona fields override the tracked
defaults. Individual values can also be overridden with
``DORF_PERSONA_<NAME>_<FIELD>`` environment variables (for example
``DORF_PERSONA_DERF_MODEL`` or ``DORF_PERSONA_NIC_TIMEOUT_S``).

The config is parsed and validated eagerly on first use (and by admin reload).
Invalid values raise ``PersonaConfigError`` with the persona and field name.

Admin ``persona set`` changes are validated and applied as in-memory overrides
for the current process only; they are not written to disk. Restarting the bot
or running ``persona reload`` restores the file defaults.
"""

from __future__ import annotations

import math
import os
import threading
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from bot import prompts

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "personas.toml"
CONFIG_ENV_VAR = "DORF_PERSONA_CONFIG"
PERSONA_ENV_PREFIX = "DORF_PERSONA_"
ALLOWED_SESSION_MODES = ("auto", "stateless", "persistent")
PERSONA_FIELDS = (
    "prompt",
    "voice",
    "model",
    "timeout_s",
    "max_spoken_chars",
    "session_mode",
    "workspace",
    "label",
)
GENERATION_FIELDS = ("temperature", "max_tokens")
SETTABLE_FIELDS = (*PERSONA_FIELDS, *GENERATION_FIELDS)
_SECTION_KEYS = {*PERSONA_FIELDS, "generation", *GENERATION_FIELDS}


class PersonaConfigError(ValueError):
    """Raised when persona configuration is invalid."""


class PersonaNotFoundError(LookupError):
    """Raised when a requested persona has no configured entry."""


@dataclass(frozen=True)
class GenerationOptions:
    temperature: float | None = None
    max_tokens: int | None = None

    def as_lmstudio_config(self) -> dict[str, Any]:
        config: dict[str, Any] = {}
        if self.temperature is not None:
            config["temperature"] = self.temperature
        if self.max_tokens is not None:
            config["maxTokens"] = self.max_tokens
        return config

    def __bool__(self) -> bool:
        return self.temperature is not None or self.max_tokens is not None


@dataclass(frozen=True)
class PersonaConfig:
    name: str
    prompt: str
    voice: str
    model: str | None
    timeout_s: float
    max_spoken_chars: int
    session_mode: str = "auto"
    workspace: str | None = None
    label: str = ""
    generation: GenerationOptions = field(default_factory=GenerationOptions)


_config_lock = threading.RLock()
_base_configs: dict[str, PersonaConfig] | None = None
_overrides: dict[str, dict[str, Any]] = {}


def config_path() -> Path:
    """Return the path of the primary config file (env override aware)."""
    override = os.getenv(CONFIG_ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_CONFIG_PATH


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise PersonaConfigError(f"persona config not found: {path}") from exc
    except OSError as exc:
        raise PersonaConfigError(
            f"persona config could not be read: {path} ({type(exc).__name__})"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise PersonaConfigError(f"invalid persona config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PersonaConfigError(f"invalid persona config {path}: expected a table")
    return data


def _extract_sections(data: Mapping[str, Any], source: Path) -> dict[str, dict[str, Any]]:
    unknown_top = sorted(set(data) - {"personas"})
    if unknown_top:
        raise PersonaConfigError(
            f"{source}: unknown top-level key(s): {', '.join(map(str, unknown_top))}"
        )
    personas = data.get("personas")
    if not isinstance(personas, dict) or not personas:
        raise PersonaConfigError(f"{source}: missing non-empty [personas] table")
    sections: dict[str, dict[str, Any]] = {}
    for raw_name, raw_section in personas.items():
        name = str(raw_name).strip().lower()
        if not name:
            raise PersonaConfigError(f"{source}: empty persona name")
        if not isinstance(raw_section, dict):
            raise PersonaConfigError(
                f"{source}: [personas.{raw_name}] must be a table"
            )
        unknown = sorted(set(raw_section) - _SECTION_KEYS)
        if unknown:
            raise PersonaConfigError(
                f"{source}: persona '{name}' has unknown field(s): "
                f"{', '.join(map(str, unknown))}"
            )
        section = dict(raw_section)
        direct_generation = {
            key: section.pop(key)
            for key in GENERATION_FIELDS
            if key in section
        }
        nested_generation = section.get("generation")
        if nested_generation is not None:
            if not isinstance(nested_generation, dict):
                raise PersonaConfigError(
                    f"{source}: persona '{name}' generation must be a table"
                )
            unknown_gen = sorted(set(nested_generation) - set(GENERATION_FIELDS))
            if unknown_gen:
                raise PersonaConfigError(
                    f"{source}: persona '{name}' generation has unknown field(s): "
                    f"{', '.join(map(str, unknown_gen))}"
                )
            merged_generation = dict(nested_generation)
            for key, value in direct_generation.items():
                if key in merged_generation:
                    raise PersonaConfigError(
                        f"{source}: persona '{name}' sets both {key} and "
                        f"generation.{key}"
                    )
                merged_generation[key] = value
            section["generation"] = merged_generation
        elif direct_generation:
            section["generation"] = direct_generation
        if name in sections:
            raise PersonaConfigError(f"{source}: duplicate persona '{name}'")
        sections[name] = section
    return sections


def _merge_sections(
    base: Mapping[str, Mapping[str, Any]],
    overlay: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    merged = {name: dict(section) for name, section in base.items()}
    for name, section in overlay.items():
        current = dict(merged.get(name, {}))
        for key, value in section.items():
            if key == "generation" and isinstance(current.get("generation"), dict):
                generation = dict(current["generation"])
                generation.update(value)
                current[key] = generation
            else:
                current[key] = value
        merged[name] = current
    return merged


def _fail(name: str, field_name: str, message: str) -> PersonaConfigError:
    return PersonaConfigError(f"persona '{name}' field '{field_name}': {message}")


def _parse_text(
    name: str,
    field_name: str,
    value: Any,
    *,
    required: bool,
    max_length: int,
) -> str | None:
    if value is None:
        if required:
            raise _fail(name, field_name, "is required")
        return None
    if not isinstance(value, str):
        raise _fail(name, field_name, f"must be a string, got {type(value).__name__}")
    cleaned = value.strip()
    if not cleaned:
        if required:
            raise _fail(name, field_name, "must not be empty")
        return None
    if any(ord(ch) < 32 for ch in cleaned):
        raise _fail(name, field_name, "must not contain control characters")
    if len(cleaned) > max_length:
        raise _fail(name, field_name, f"must be at most {max_length} characters")
    return cleaned


def _parse_number(
    name: str,
    field_name: str,
    value: Any,
    *,
    integer: bool,
) -> float | int:
    if isinstance(value, bool):
        raise _fail(name, field_name, "must be a number, got bool")
    if isinstance(value, str):
        raw = value.strip()
        try:
            parsed = int(raw) if integer else float(raw)
        except ValueError:
            kind = "integer" if integer else "number"
            raise _fail(name, field_name, f"must be an {kind}, got {value!r}") from None
    elif integer:
        if not isinstance(value, int):
            raise _fail(name, field_name, f"must be an integer, got {type(value).__name__}")
        parsed = value
    else:
        if not isinstance(value, (int, float)):
            raise _fail(name, field_name, f"must be a number, got {type(value).__name__}")
        parsed = float(value)
    if not isinstance(parsed, int) and not math.isfinite(parsed):
        raise _fail(name, field_name, "must be finite")
    return parsed


def _parse_generation_value(name: str, field_name: str, value: Any) -> float | int:
    if value is None:
        raise _fail(name, f"generation.{field_name}", "must not be null")
    if field_name == "temperature":
        parsed = float(_parse_number(name, "temperature", value, integer=False))
        if parsed < 0.0 or parsed > 2.0:
            raise _fail(name, "temperature", "must be between 0.0 and 2.0")
        return parsed
    parsed = int(_parse_number(name, "max_tokens", value, integer=True))
    if parsed < 1:
        raise _fail(name, "max_tokens", "must be >= 1")
    if parsed > 1_000_000:
        raise _fail(name, "max_tokens", "must be <= 1000000")
    return parsed


def _parse_field(name: str, field_name: str, value: Any) -> Any:
    if field_name in ("temperature", "max_tokens"):
        return _parse_generation_value(name, field_name, value)
    if field_name == "prompt":
        prompt_name = _parse_text(name, "prompt", value, required=True, max_length=128)
        try:
            prompts.load_prompt(prompt_name)
        except (FileNotFoundError, ValueError) as exc:
            raise _fail(name, "prompt", f"prompt {prompt_name!r} is unavailable: {exc}") from exc
        return prompt_name
    if field_name == "voice":
        return _parse_text(name, "voice", value, required=True, max_length=128)
    if field_name == "model":
        return _parse_text(name, "model", value, required=False, max_length=512)
    if field_name == "timeout_s":
        parsed = float(_parse_number(name, "timeout_s", value, integer=False))
        if parsed <= 0:
            raise _fail(name, "timeout_s", "must be > 0")
        if parsed > 86_400:
            raise _fail(name, "timeout_s", "must be <= 86400")
        return parsed
    if field_name == "max_spoken_chars":
        parsed = int(_parse_number(name, "max_spoken_chars", value, integer=True))
        if parsed < 1:
            raise _fail(name, "max_spoken_chars", "must be >= 1")
        if parsed > 1_000_000:
            raise _fail(name, "max_spoken_chars", "must be <= 1000000")
        return parsed
    if field_name == "session_mode":
        mode = _parse_text(name, "session_mode", value, required=True, max_length=32).lower()
        if mode not in ALLOWED_SESSION_MODES:
            raise _fail(
                name,
                "session_mode",
                f"must be one of {', '.join(ALLOWED_SESSION_MODES)}",
            )
        return mode
    if field_name == "workspace":
        return _parse_text(name, "workspace", value, required=False, max_length=256)
    if field_name == "label":
        return _parse_text(name, "label", value, required=False, max_length=80)
    raise _fail(name, field_name, f"unknown field (allowed: {', '.join(SETTABLE_FIELDS)})")


def _build_config(name: str, section: Mapping[str, Any]) -> PersonaConfig:
    for required in ("prompt", "voice", "timeout_s", "max_spoken_chars"):
        if required not in section:
            raise _fail(name, required, "is required")
    prompt_name = _parse_field(name, "prompt", section["prompt"])
    voice = _parse_field(name, "voice", section["voice"])
    model = _parse_field(name, "model", section.get("model"))
    timeout_s = _parse_field(name, "timeout_s", section["timeout_s"])
    max_spoken_chars = _parse_field(
        name, "max_spoken_chars", section["max_spoken_chars"]
    )
    session_mode = _parse_field(
        name, "session_mode", section.get("session_mode", "auto")
    )
    workspace = _parse_field(name, "workspace", section.get("workspace"))
    label = _parse_field(name, "label", section.get("label")) or name.title()

    raw_generation = section.get("generation") or {}
    if not isinstance(raw_generation, dict):
        raise _fail(name, "generation", "must be a table")
    unknown_gen = sorted(set(raw_generation) - set(GENERATION_FIELDS))
    if unknown_gen:
        raise _fail(
            name,
            "generation",
            f"unknown field(s): {', '.join(map(str, unknown_gen))}",
        )
    temperature = (
        _parse_generation_value(name, "temperature", raw_generation["temperature"])
        if "temperature" in raw_generation
        else None
    )
    max_tokens = (
        _parse_generation_value(name, "max_tokens", raw_generation["max_tokens"])
        if "max_tokens" in raw_generation
        else None
    )
    return PersonaConfig(
        name=name,
        prompt=prompt_name,
        voice=voice,
        model=model,
        timeout_s=timeout_s,
        max_spoken_chars=max_spoken_chars,
        session_mode=session_mode,
        workspace=workspace,
        label=label or name.title(),
        generation=GenerationOptions(
            temperature=temperature,
            max_tokens=max_tokens,
        ),
    )


def _apply_env_field_overrides(
    sections: dict[str, dict[str, Any]],
) -> None:
    for name, section in sections.items():
        for field_name in SETTABLE_FIELDS:
            env_key = f"{PERSONA_ENV_PREFIX}{name.upper()}_{field_name.upper()}"
            if env_key not in os.environ:
                continue
            value: Any = os.environ[env_key]
            if field_name in GENERATION_FIELDS:
                generation = dict(section.get("generation") or {})
                generation[field_name] = value
                section["generation"] = generation
            else:
                section[field_name] = value


def _load_all_configs() -> dict[str, PersonaConfig]:
    baseline_path = DEFAULT_CONFIG_PATH
    baseline_sections = _extract_sections(_read_toml(baseline_path), baseline_path)

    override_path = os.getenv(CONFIG_ENV_VAR, "").strip()
    if override_path:
        target = Path(override_path).expanduser()
        try:
            same_file = target.resolve() == baseline_path.resolve()
        except OSError:
            same_file = False
        if not same_file:
            override_sections = _extract_sections(_read_toml(target), target)
            baseline_sections = _merge_sections(baseline_sections, override_sections)

    _apply_env_field_overrides(baseline_sections)
    configs = {
        name: _build_config(name, section)
        for name, section in baseline_sections.items()
    }
    if not configs:
        raise PersonaConfigError("persona config defined no personas")
    return configs


def _apply_overrides(
    config: PersonaConfig,
    overrides: Mapping[str, Any],
) -> PersonaConfig:
    if not overrides:
        return config
    changes: dict[str, Any] = {}
    generation_changes: dict[str, Any] = {}
    for field_name, value in overrides.items():
        if field_name in GENERATION_FIELDS:
            generation_changes[field_name] = value
        else:
            changes[field_name] = value
    if generation_changes:
        changes["generation"] = replace(config.generation, **generation_changes)
    return replace(config, **changes)


def _effective_configs() -> dict[str, PersonaConfig]:
    with _config_lock:
        global _base_configs
        if _base_configs is None:
            _base_configs = _load_all_configs()
        return {
            name: _apply_overrides(config, _overrides.get(name, {}))
            for name, config in _base_configs.items()
        }


def _normalize_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise PersonaConfigError("persona name must be a non-empty string")
    cleaned = name.strip().lower()
    if any(ord(ch) < 32 for ch in cleaned):
        raise PersonaConfigError("persona name must not contain control characters")
    return cleaned


def list_personas() -> list[str]:
    return list(_effective_configs())


def all_personas() -> dict[str, PersonaConfig]:
    return dict(_effective_configs())


def get_persona(name: str) -> PersonaConfig:
    normalized = _normalize_name(name)
    configs = _effective_configs()
    try:
        return configs[normalized]
    except KeyError:
        raise PersonaNotFoundError(f"unknown persona: {normalized}") from None


# Convenient alias for callers that prefer the explicit name.
get_persona_config = get_persona


def reload_personas(*, clear_overrides: bool = True) -> dict[str, PersonaConfig]:
    """Reload config files/env. Invalid configs leave the previous cache intact."""
    new_configs = _load_all_configs()
    with _config_lock:
        global _base_configs
        _base_configs = new_configs
        if clear_overrides:
            _overrides.clear()
        return {
            name: _apply_overrides(config, _overrides.get(name, {}))
            for name, config in _base_configs.items()
        }


def clear_overrides() -> None:
    with _config_lock:
        _overrides.clear()


def clear_persona_cache() -> None:
    """Drop cached config and overrides (test/helper use)."""
    with _config_lock:
        global _base_configs
        _base_configs = None
        _overrides.clear()


def set_persona_field(name: str, field_name: str, value: Any) -> PersonaConfig:
    """Validate and apply an in-memory override for one persona field."""
    normalized = _normalize_name(name)
    field_key = str(field_name or "").strip().lower()
    if field_key not in SETTABLE_FIELDS:
        raise PersonaConfigError(
            f"unknown persona field '{field_name}'; allowed: {', '.join(SETTABLE_FIELDS)}"
        )
    parsed = _parse_field(normalized, field_key, value)
    with _config_lock:
        global _base_configs
        if _base_configs is None:
            _base_configs = _load_all_configs()
        if normalized not in _base_configs:
            raise PersonaNotFoundError(f"unknown persona: {normalized}")
        candidate_overrides = dict(_overrides.get(normalized, {}))
        candidate_overrides[field_key] = parsed
        candidate = _apply_overrides(_base_configs[normalized], candidate_overrides)
        _overrides[normalized] = candidate_overrides
        return candidate


# Backwards/readability aliases used by admin command helpers.
set_persona_override = set_persona_field
load_personas = all_personas
reload_persona_config = reload_personas
