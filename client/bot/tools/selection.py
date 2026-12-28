"""Policy helpers for optional model-driven tool selection.

``MODEL_TOOL_SELECTION`` is enabled by default. Set it to ``0``/``false``/
``off``/``no`` to disable optional tool routing and keep the conservative
regex fast path only. Only known client sources are eligible; diagnostic tools
remain separately gated by the worker's trusted ``allow_diagnostics`` decision
and the tool policy access check.
"""

from __future__ import annotations

import os

_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
ELIGIBLE_SOURCES = frozenset({"", "discord", "text", "godot", "android"})


def model_tool_selection_enabled() -> bool:
    """Return whether optional model-driven tool selection is enabled."""
    raw = os.getenv("MODEL_TOOL_SELECTION")
    if raw is None:
        return True
    cleaned = str(raw).strip().lower()
    if not cleaned:
        return True
    if cleaned in _FALSE_VALUES:
        return False
    if cleaned in _TRUE_VALUES:
        return True
    # Unknown values use the documented default (enabled).
    return True


def model_tool_selection_eligible(
    *, source: str | None = None, allow_diagnostics: bool = False
) -> bool:
    """Return whether this caller may use optional model-driven tool selection.

    ``allow_diagnostics`` does not unlock diagnostic tools here; it is accepted
    so callers pass the same authorization decision used for tool resolution.
    """
    del allow_diagnostics
    normalized = str(source or "").strip().lower()
    return normalized in ELIGIBLE_SOURCES
