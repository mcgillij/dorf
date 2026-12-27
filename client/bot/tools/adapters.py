"""Tool adapter metadata for model tools and future external integrations.

An adapter is a small, validated description of one tool family (notes,
calendar, music, home automation, ...). It records how the family is exposed
to the model plus the operational metadata an integration layer needs before
calling anything outside the process:

* ``name`` / ``description`` / ``access`` (``public`` or ``diagnostic``)
* ``timeout_s`` and ``cache_ttl_s``
* ``permissions`` and ``capabilities`` labels
* ``parameter_notes`` and ``result_notes`` expectations
* ``tools`` -- the sync callables registered with the model tool pool

The adapter layer is metadata only. It does not perform network I/O and does
not wire calendar/music/home automation. Those integrations can add adapters
later once they have concrete tool callables and identities/permissions.

How to add an adapter
---------------------
1. Implement typed sync tool callables in ``bot/tools/<family>.py``. Read the
   caller identity from :func:`bot.tools.context.get_tool_context`, reject
   missing identity, bound output, and strip mentions/control characters.
2. Add the callables to ``PUBLIC_TOOLS`` or ``DIAGNOSTIC_TOOLS`` in
   ``bot/tools/registry.py``.
3. Construct a :class:`ToolAdapter` with complete metadata and call
   :func:`register_adapter` at module import time::

       CALENDAR_ADAPTER = ToolAdapter(
           name="calendar",
           description="Read the requesting user's calendar events.",
           tools=(list_events,),
           access="public",
           timeout_s=10.0,
           cache_ttl_s=30.0,
           permissions=("discord:user_identity", "calendar:read"),
           capabilities=("calendar.read",),
           parameter_notes="Dates are ISO-8601 strings; limits are capped.",
           result_notes="Bounded plain text; never includes access tokens.",
       )
       register_adapter(CALENDAR_ADAPTER)

4. Add conservative routing patterns in ``bot/tools/intents.py`` only when a
   query clearly asks for the tool.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable

ACCESS_PUBLIC = "public"
ACCESS_DIAGNOSTIC = "diagnostic"
VALID_ACCESS = (ACCESS_PUBLIC, ACCESS_DIAGNOSTIC)

_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")


class AdapterError(ValueError):
    """Invalid adapter metadata or registry operation."""


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AdapterError(f"adapter {field} must be a non-empty string")
    return value.strip()


def _label_tuple(values: Any, field: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if values is None:
        values = ()
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple, set, frozenset)):
        raise AdapterError(f"adapter {field} must be a sequence of labels")
    labels: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise AdapterError(f"adapter {field} entries must be non-empty strings")
        label = value.strip()
        if label not in seen:
            seen.add(label)
            labels.append(label)
    if not labels and not allow_empty:
        raise AdapterError(f"adapter {field} must not be empty")
    return tuple(labels)


def _positive_number(value: Any, field: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AdapterError(f"adapter {field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise AdapterError(f"adapter {field} must be finite")
    if allow_zero:
        if number < 0:
            raise AdapterError(f"adapter {field} must be >= 0")
    elif number <= 0:
        raise AdapterError(f"adapter {field} must be > 0")
    return number


@dataclass(frozen=True)
class ToolAdapter:
    """Validated metadata describing one family of model tools."""

    name: str
    description: str
    tools: tuple[Callable[..., Any], ...] = ()
    access: str = ACCESS_PUBLIC
    timeout_s: float = 10.0
    cache_ttl_s: float = 0.0
    permissions: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    parameter_notes: str = ""
    result_notes: str = ""

    def __post_init__(self) -> None:
        validate_adapter(self)

    @property
    def parameters(self) -> str:
        """Alias for ``parameter_notes`` for metadata readers."""
        return self.parameter_notes

    @property
    def results(self) -> str:
        """Alias for ``result_notes`` for metadata readers."""
        return self.result_notes

    def validate(self) -> None:
        """Re-check metadata invariants (also called by :func:`validate_adapter`)."""
        if not isinstance(self.name, str) or not _NAME_PATTERN.fullmatch(self.name):
            raise AdapterError(
                "adapter name must start with a lowercase letter and contain "
                "only lowercase letters, digits, '_' or '-'"
            )
        _required_text(self.description, "description")
        if self.access not in VALID_ACCESS:
            raise AdapterError(
                "adapter access must be 'public' or 'diagnostic'"
            )
        _positive_number(self.timeout_s, "timeout_s")
        _positive_number(self.cache_ttl_s, "cache_ttl_s", allow_zero=True)
        _label_tuple(self.permissions, "permissions")
        _label_tuple(self.capabilities, "capabilities")
        _required_text(self.parameter_notes, "parameter_notes")
        _required_text(self.result_notes, "result_notes")
        if isinstance(self.tools, (str, bytes)) or not isinstance(
            self.tools, (list, tuple)
        ):
            raise AdapterError("adapter tools must be a sequence of callables")
        if any(not callable(tool) for tool in self.tools):
            raise AdapterError("adapter tools must all be callable")


def validate_adapter(adapter: ToolAdapter) -> ToolAdapter:
    """Validate ``adapter`` and return it; raises :class:`AdapterError`."""
    if not isinstance(adapter, ToolAdapter):
        raise AdapterError(
            f"expected ToolAdapter, got {type(adapter).__name__}"
        )
    # Normalize mutable sequence inputs on construction before validation.
    if not isinstance(adapter.tools, tuple):
        object.__setattr__(adapter, "tools", tuple(adapter.tools))
    for field in ("permissions", "capabilities"):
        value = getattr(adapter, field)
        if not isinstance(value, tuple):
            object.__setattr__(
                adapter, field, _label_tuple(value, field)
            )
    adapter.validate()
    return adapter


ADAPTERS: dict[str, ToolAdapter] = {}


def register_adapter(adapter: ToolAdapter, *, replace: bool = False) -> ToolAdapter:
    """Register a validated adapter under its unique ``name``."""
    validate_adapter(adapter)
    if adapter.name in ADAPTERS and not replace:
        raise AdapterError(f"adapter '{adapter.name}' is already registered")
    ADAPTERS[adapter.name] = adapter
    return adapter


def get_adapter(name: str) -> ToolAdapter | None:
    """Return the registered adapter named ``name``, or ``None``."""
    return ADAPTERS.get(str(name))


def public_adapter_tools() -> tuple[Callable[..., Any], ...]:
    """Return callables from registered adapters with ``access='public'``."""
    tools: list[Callable[..., Any]] = []
    seen: set[int] = set()
    for adapter in ADAPTERS.values():
        if adapter.access != ACCESS_PUBLIC:
            continue
        for tool in adapter.tools:
            marker = id(tool)
            if marker not in seen:
                seen.add(marker)
                tools.append(tool)
    return tuple(tools)


def all_adapter_tools() -> tuple[Callable[..., Any], ...]:
    """Return every tool callable declared by registered adapters."""
    tools: list[Callable[..., Any]] = []
    seen: set[int] = set()
    for adapter in ADAPTERS.values():
        for tool in adapter.tools:
            marker = id(tool)
            if marker not in seen:
                seen.add(marker)
                tools.append(tool)
    return tuple(tools)


# ---------------------------------------------------------------------------
# Built-in adapters
# ---------------------------------------------------------------------------

from bot.tools import notes as notes_tools  # noqa: E402  (kept after core helpers)

NOTES_TOOLS = (
    notes_tools.add_note,
    notes_tools.list_notes,
    notes_tools.search_notes,
    notes_tools.delete_note,
    notes_tools.create_checklist,
    notes_tools.add_checklist_item,
    notes_tools.list_checklist,
    notes_tools.complete_checklist_item,
    notes_tools.delete_checklist,
)

NOTES_ADAPTER = ToolAdapter(
    name="notes",
    description=(
        "Personal notes and checklists scoped to the requesting Discord user "
        "and their current server or DM."
    ),
    tools=NOTES_TOOLS,
    access=ACCESS_PUBLIC,
    timeout_s=10.0,
    cache_ttl_s=0.0,
    permissions=("discord:user_identity", "discord:guild_context"),
    capabilities=(
        "notes.read",
        "notes.write",
        "checklists.read",
        "checklists.write",
    ),
    parameter_notes=(
        "Text parameters are plain strings (notes <= 1000 chars, checklist "
        "names <= 100, items <= 500, search <= 200). Identity comes from "
        "ToolContext, never from the model; limits are clamped."
    ),
    result_notes=(
        "Bounded plain text (max 1500 chars), mention-safe; validation and "
        "permission errors return short messages without stored content."
    ),
)

register_adapter(NOTES_ADAPTER)
