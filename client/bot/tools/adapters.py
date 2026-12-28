"""Tool adapter metadata for model tools and future external integrations.

An adapter is a small, validated description of one tool family (notes,
calendar, music, home automation, ...). It records how the family is exposed
to the model plus the operational metadata an integration layer needs before
calling anything outside the process:

* ``name`` / ``description`` / ``access`` (``public`` or ``diagnostic``)
* ``timeout_s`` and ``cache_ttl_s``
* ``permissions`` and ``capabilities`` labels
* ``requires_identity`` and ``category`` metadata
* ``parameter_notes`` and ``result_notes`` expectations
* ``tools`` -- the sync callables registered with the model tool pool

Each registered callable gets a validated :class:`ToolPolicy` (derived from
its adapter plus its own name/docstring) in the module-level policy registry.
Tool resolution (:func:`resolve_adapter_tools`) reads those policies, so
diagnostic access is gated by policy metadata rather than the compatibility
lists alone.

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
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable

ACCESS_PUBLIC = "public"
ACCESS_DIAGNOSTIC = "diagnostic"
VALID_ACCESS = (ACCESS_PUBLIC, ACCESS_DIAGNOSTIC)
TRUSTED_DIAGNOSTIC_SOURCES = frozenset({"discord", "godot", "android"})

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
class ToolPolicy:
    """Validated per-tool operational and access metadata.

    One policy is derived for every registered tool callable. Access control,
    timeout/cache hints, required permissions/capabilities and identity
    requirements all live here so the tool path can resolve callables from
    policy instead of relying on list membership alone.
    """

    tool: Callable[..., Any]
    name: str
    description: str
    access: str = ACCESS_PUBLIC
    timeout_s: float = 10.0
    cache_ttl_s: float = 0.0
    permissions: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    requires_identity: bool = False
    category: str = "general"

    def __post_init__(self) -> None:
        validate_tool_policy(self)

    def validate(self) -> None:
        """Re-check metadata invariants (also called by :func:`validate_tool_policy`)."""
        _validate_policy_fields(self)


def _validate_policy_fields(policy: ToolPolicy) -> None:
    if not callable(policy.tool):
        raise AdapterError("policy tool must be callable")
    if not isinstance(policy.name, str) or not _NAME_PATTERN.fullmatch(policy.name):
        raise AdapterError(
            "policy name must start with a lowercase letter and contain "
            "only lowercase letters, digits, '_' or '-'"
        )
    _required_text(policy.description, "description")
    if policy.access not in VALID_ACCESS:
        raise AdapterError("policy access must be 'public' or 'diagnostic'")
    _positive_number(policy.timeout_s, "timeout_s")
    _positive_number(policy.cache_ttl_s, "cache_ttl_s", allow_zero=True)
    permissions = _label_tuple(policy.permissions, "permissions")
    capabilities = _label_tuple(policy.capabilities, "capabilities")
    if not isinstance(policy.permissions, tuple):
        object.__setattr__(policy, "permissions", permissions)
    if not isinstance(policy.capabilities, tuple):
        object.__setattr__(policy, "capabilities", capabilities)
    if not isinstance(policy.requires_identity, bool):
        raise AdapterError("policy requires_identity must be a boolean")
    if not isinstance(policy.category, str) or not _NAME_PATTERN.fullmatch(policy.category):
        raise AdapterError(
            "policy category must start with a lowercase letter and contain "
            "only lowercase letters, digits, '_' or '-'"
        )


def validate_tool_policy(policy: ToolPolicy) -> ToolPolicy:
    """Validate ``policy`` and return it; raises :class:`AdapterError`."""
    if not isinstance(policy, ToolPolicy):
        raise AdapterError(f"expected ToolPolicy, got {type(policy).__name__}")
    _validate_policy_fields(policy)
    return policy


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
    requires_identity: bool = False
    category: str = "general"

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

    def policies(self) -> tuple[ToolPolicy, ...]:
        """Return one complete :class:`ToolPolicy` for each declared tool."""
        policies: list[ToolPolicy] = []
        for tool in self.tools:
            name = getattr(tool, "__name__", "")
            doc = " ".join(str(getattr(tool, "__doc__", "") or "").split())
            policies.append(
                ToolPolicy(
                    tool=tool,
                    name=name,
                    description=doc or self.description,
                    access=self.access,
                    timeout_s=self.timeout_s,
                    cache_ttl_s=self.cache_ttl_s,
                    permissions=self.permissions,
                    capabilities=self.capabilities,
                    requires_identity=self.requires_identity,
                    category=self.category,
                )
            )
        return tuple(policies)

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
        if not isinstance(self.requires_identity, bool):
            raise AdapterError("adapter requires_identity must be a boolean")
        if not isinstance(self.category, str) or not _NAME_PATTERN.fullmatch(self.category):
            raise AdapterError(
                "adapter category must start with a lowercase letter and contain "
                "only lowercase letters, digits, '_' or '-'"
            )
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
TOOL_POLICIES: dict[Callable[..., Any], ToolPolicy] = {}
_POLICY_NAMES: dict[str, Callable[..., Any]] = {}


def _active_adapter_tools() -> set[Callable[..., Any]]:
    return {tool for adapter in ADAPTERS.values() for tool in adapter.tools}


def _policy_conflict(policy: ToolPolicy) -> ToolPolicy | None:
    active = _active_adapter_tools()
    existing_tool = _POLICY_NAMES.get(policy.name)
    if existing_tool is not None and existing_tool is not policy.tool:
        if existing_tool in active:
            raise AdapterError(f"tool policy name '{policy.name}' is already registered")
        # A stale policy from an adapter no longer in the live registry.
        _POLICY_NAMES.pop(policy.name, None)
        TOOL_POLICIES.pop(existing_tool, None)
    existing = TOOL_POLICIES.get(policy.tool)
    if existing is not None and existing.name != policy.name:
        if existing.tool in active:
            raise AdapterError(
                f"tool '{existing.name}' is already registered under a different policy"
            )
        TOOL_POLICIES.pop(policy.tool, None)
        existing = None
    return existing


def register_adapter(adapter: ToolAdapter, *, replace: bool = False) -> ToolAdapter:
    """Register a validated adapter under its unique ``name``."""
    validate_adapter(adapter)
    if adapter.name in ADAPTERS and not replace:
        raise AdapterError(f"adapter '{adapter.name}' is already registered")
    policies = adapter.policies()
    for policy in policies:
        _policy_conflict(policy)
    old = ADAPTERS.get(adapter.name)
    if old is not None and replace:
        for tool in old.tools:
            if tool not in adapter.tools:
                TOOL_POLICIES.pop(tool, None)
                old_name = getattr(tool, "__name__", "")
                if _POLICY_NAMES.get(old_name) is tool:
                    _POLICY_NAMES.pop(old_name, None)
    ADAPTERS[adapter.name] = adapter
    for policy in policies:
        TOOL_POLICIES[policy.tool] = policy
        _POLICY_NAMES[policy.name] = policy.tool
    return adapter


def get_adapter(name: str) -> ToolAdapter | None:
    """Return the registered adapter named ``name``, or ``None``."""
    return ADAPTERS.get(str(name))


def tool_policy(tool: Callable[..., Any]) -> ToolPolicy | None:
    """Return the registered :class:`ToolPolicy` for ``tool``, if any."""
    policy = TOOL_POLICIES.get(tool)
    if policy is not None:
        return policy
    for adapter in ADAPTERS.values():
        if tool in adapter.tools:
            return adapter.policies()[adapter.tools.index(tool)]
    return None


def get_tool_policy(tool: Callable[..., Any]) -> ToolPolicy | None:
    """Alias for :func:`tool_policy`."""
    return tool_policy(tool)


def public_adapter_tools() -> tuple[Callable[..., Any], ...]:
    """Return callables from registered adapters with ``access='public'``."""
    return resolve_adapter_tools(allow_diagnostics=False)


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


def resolve_adapter_tools(
    allow_diagnostics: bool = False,
    *,
    tools: Any = None,
    source: str | None = None,
) -> tuple[Callable[..., Any], ...]:
    """Resolve tool callables from policy metadata, denying unknown tools.

    Diagnostic tools require both ``allow_diagnostics=True`` and a trusted
    caller source (or no explicit source for direct internal callers). Unknown
    callables without a registered policy are never returned.
    """
    diagnostics_allowed = bool(allow_diagnostics)
    if source is not None and source not in TRUSTED_DIAGNOSTIC_SOURCES:
        diagnostics_allowed = False
    candidates = all_adapter_tools() if tools is None else tuple(tools)
    resolved: list[Callable[..., Any]] = []
    seen: set[int] = set()
    for tool in candidates:
        if not callable(tool) or id(tool) in seen:
            continue
        policy = tool_policy(tool)
        if policy is None:
            continue
        if policy.access == ACCESS_DIAGNOSTIC and not diagnostics_allowed:
            continue
        if policy.access not in VALID_ACCESS:
            continue
        seen.add(id(tool))
        resolved.append(tool)
    return tuple(resolved)


@contextmanager
def preserve_policy_registry():
    """Test helper to snapshot and restore adapter/policy registries."""
    adapters_snapshot = dict(ADAPTERS)
    policies_snapshot = dict(TOOL_POLICIES)
    names_snapshot = dict(_POLICY_NAMES)
    try:
        yield
    finally:
        ADAPTERS.clear()
        ADAPTERS.update(adapters_snapshot)
        TOOL_POLICIES.clear()
        TOOL_POLICIES.update(policies_snapshot)
        _POLICY_NAMES.clear()
        _POLICY_NAMES.update(names_snapshot)


# ---------------------------------------------------------------------------
# Built-in adapters
# ---------------------------------------------------------------------------

from bot.tools import datetime_tools  # noqa: E402
from bot.tools import image_generation as image_tools  # noqa: E402
from bot.tools import notes as notes_tools  # noqa: E402
from bot.tools import rag_search as rag_tools  # noqa: E402
from bot.tools import reminders as reminders_tools  # noqa: E402
from bot.tools import translate_tools  # noqa: E402
from bot.tools import weather as weather_tools  # noqa: E402
from bot.tools import web_search as search_tools  # noqa: E402
from bot.tools import (  # noqa: E402
    container_logs,
    disk_status,
    docker_status,
    failed_services,
    gpu_status,
    memory_load,
    service_health,
    ssl_expiry,
    tailscale,
)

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

DATETIME_ADAPTER = ToolAdapter(
    name="datetime",
    description="Current date, time, and timezone for the requesting context.",
    tools=(datetime_tools.get_current_datetime,),
    access=ACCESS_PUBLIC,
    timeout_s=5.0,
    cache_ttl_s=0.0,
    permissions=("context:read",),
    capabilities=("datetime.read",),
    parameter_notes="No parameters; timezone comes from ToolContext.",
    result_notes="Bounded plain-text date, time, and timezone.",
    category="time",
)

WEATHER_ADAPTER = ToolAdapter(
    name="weather",
    description="Current conditions and short forecast from wttr.in.",
    tools=(weather_tools.get_current_weather, weather_tools.get_weather_forecast),
    access=ACCESS_PUBLIC,
    timeout_s=15.0,
    cache_ttl_s=900.0,
    permissions=("network:http", "context:preferences"),
    capabilities=("weather.current", "weather.forecast"),
    parameter_notes=(
        "Optional location string and units (metric/imperial); forecast days "
        "are clamped to 1-3."
    ),
    result_notes="Bounded plain-text weather summary; errors omit location details.",
    category="weather",
)

REMINDERS_ADAPTER = ToolAdapter(
    name="reminders",
    description="Personal reminders scoped to the requesting Discord user, server, and channel.",
    tools=(
        reminders_tools.create_reminder,
        reminders_tools.list_reminders,
        reminders_tools.cancel_reminder,
    ),
    access=ACCESS_PUBLIC,
    timeout_s=10.0,
    cache_ttl_s=0.0,
    permissions=("discord:user_identity", "discord:guild_context", "reminders:write"),
    capabilities=("reminders.read", "reminders.write"),
    parameter_notes=(
        "Relative duration or daily time strings; reminder text is bounded. "
        "Identity comes from ToolContext, never from the model."
    ),
    result_notes="Bounded plain text with reminder IDs and next times.",
    requires_identity=True,
    category="reminders",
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
    requires_identity=True,
    category="notes",
)

DIAGNOSTICS_ADAPTER = ToolAdapter(
    name="diagnostics",
    description="Privileged host diagnostics for the configured owner or trusted client.",
    tools=(
        docker_status.get_docker_status,
        disk_status.get_disk_usage,
        tailscale.get_tailscale_status,
        ssl_expiry.get_ssl_expiry,
        container_logs.get_container_logs,
        memory_load.get_memory_and_load,
        gpu_status.get_gpu_status,
        failed_services.get_failed_services,
        service_health.get_service_health,
    ),
    access=ACCESS_DIAGNOSTIC,
    timeout_s=30.0,
    cache_ttl_s=30.0,
    permissions=("host:diagnostics",),
    capabilities=(
        "host.containers",
        "host.disk",
        "host.network",
        "host.ssl",
        "host.logs",
        "host.memory",
        "host.gpu",
        "host.services",
    ),
    parameter_notes=(
        "Host probes use configured hosts/URLs and bounded arguments; log "
        "requests are bounded by container/service name."
    ),
    result_notes=(
        "Bounded plain-text status summaries with metadata-only failure "
        "reporting; never includes private request content."
    ),
    category="diagnostics",
)

SEARCH_ADAPTER = ToolAdapter(
    name="search",
    description="Web search using SearXNG with bounded formatted results and snippets.",
    tools=(search_tools.web_search,),
    access=ACCESS_PUBLIC,
    timeout_s=20.0,
    cache_ttl_s=0.0,
    permissions=("network:http",),
    capabilities=("web.search",),
    parameter_notes="Query string plus max_results clamped to 1-5.",
    result_notes="Bounded title/URL/snippet text; source links recorded for metadata.",
    category="search",
)

RAG_ADAPTER = ToolAdapter(
    name="rag",
    description="Knowledge-base search over locally stored Chroma documents.",
    tools=(rag_tools.knowledge_search,),
    access=ACCESS_PUBLIC,
    timeout_s=15.0,
    cache_ttl_s=0.0,
    permissions=("chroma:read",),
    capabilities=("knowledge.search",),
    parameter_notes="Query string plus max_results clamped to 1-5.",
    result_notes="Bounded context excerpts with source links; empty matches are explicit.",
    category="knowledge",
)

TRANSLATE_ADAPTER = ToolAdapter(
    name="translate",
    description="Translate text between English and Marathi with tracked model prompts.",
    tools=(translate_tools.translate_text,),
    access=ACCESS_PUBLIC,
    timeout_s=120.0,
    cache_ttl_s=0.0,
    permissions=("model:invoke",),
    capabilities=("translation.text",),
    parameter_notes=(
        "Text up to 2000 characters and direction 'to_marathi' or 'to_english' "
        "(aliases accepted)."
    ),
    result_notes="Bounded plain-text translation; inputs and answers are never logged.",
    category="translation",
)

IMAGE_ADAPTER = ToolAdapter(
    name="image",
    description="Prompt-to-image generation through the configured ComfyUI workflow.",
    tools=(image_tools.generate_image,),
    access=ACCESS_PUBLIC,
    timeout_s=60.0,
    cache_ttl_s=0.0,
    permissions=("comfyui:generate", "filesystem:write"),
    capabilities=("image.generate",),
    parameter_notes=(
        "Prompt up to 500 characters; per-identity quota and global concurrency "
        "are enforced and timeouts are bounded."
    ),
    result_notes=(
        "Bounded status text with file path and image dimensions; prompts and "
        "image bytes are never logged."
    ),
    category="image",
)

for _adapter in (
    DATETIME_ADAPTER,
    WEATHER_ADAPTER,
    REMINDERS_ADAPTER,
    NOTES_ADAPTER,
    DIAGNOSTICS_ADAPTER,
    SEARCH_ADAPTER,
    RAG_ADAPTER,
    TRANSLATE_ADAPTER,
    IMAGE_ADAPTER,
):
    register_adapter(_adapter)
