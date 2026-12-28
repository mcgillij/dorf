"""Registry of tool functions the LLM can call through LM Studio's act() loop.

Every registered callable has a validated :class:`bot.tools.adapters.ToolPolicy`
(description, public/diagnostic access, timeout, cache hint, permissions,
capabilities, identity requirement and category). ``PUBLIC_TOOLS`` and
``DIAGNOSTIC_TOOLS`` remain as compatibility lists, while access resolution
uses policy metadata via :func:`resolve_tools`.

To add a tool:
  1. Write a typed function with a docstring in bot/tools/ (the LM Studio SDK
     derives the JSON schema from the signature and docstring, and executes
     the function when the model calls it).
  2. Add it to ``PUBLIC_TOOLS`` (unless diagnostic-only) and to the matching
     adapter in ``bot/tools/adapters.py`` so policy metadata covers it.
  3. Run :func:`validate_tool_metadata` (also checked by tests) to verify
     complete metadata and public/diagnostic separation.

Tools execute synchronously inside model.act() on an executor thread, so
blocking work (subprocess, sync requests) is fine; bridge async helpers with
:func:`bot.tools.media_utils.run_coroutine_sync`.
"""

from bot.tools import adapters
from bot.tools.container_logs import get_container_logs
from bot.tools.datetime_tools import get_current_datetime
from bot.tools.disk_status import get_disk_usage
from bot.tools.docker_status import get_docker_status
from bot.tools.failed_services import get_failed_services
from bot.tools.gpu_status import get_gpu_status
from bot.tools.image_generation import generate_image
from bot.tools.memory_load import get_memory_and_load
from bot.tools.notes import (
    add_checklist_item,
    add_note,
    complete_checklist_item,
    create_checklist,
    delete_checklist,
    delete_note,
    list_checklist,
    list_notes,
    search_notes,
)
from bot.tools.rag_search import knowledge_search
from bot.tools.reminders import cancel_reminder, create_reminder, list_reminders
from bot.tools.service_health import get_service_health
from bot.tools.ssl_expiry import get_ssl_expiry
from bot.tools.tailscale import get_tailscale_status
from bot.tools.translate_tools import translate_text
from bot.tools.weather import get_current_weather, get_weather_forecast
from bot.tools.web_search import web_search

PUBLIC_TOOLS = [
    get_current_datetime,
    get_current_weather,
    get_weather_forecast,
    create_reminder,
    list_reminders,
    cancel_reminder,
    add_note,
    list_notes,
    search_notes,
    delete_note,
    create_checklist,
    add_checklist_item,
    list_checklist,
    complete_checklist_item,
    delete_checklist,
    web_search,
    knowledge_search,
    translate_text,
    generate_image,
]

DIAGNOSTIC_TOOLS = [
    *PUBLIC_TOOLS,
    get_docker_status,
    get_disk_usage,
    get_tailscale_status,
    get_ssl_expiry,
    get_container_logs,
    get_memory_and_load,
    get_gpu_status,
    get_failed_services,
    get_service_health,
]

# Appended to user queries routed through the mandatory tool path, so the
# model knows real data is available and answers in speakable text (pet replies
# go to TTS).
TOOL_QUERY_SUFFIX = (
    "\nUse the available tools to get real data before answering when they are"
    " relevant. Respond conversationally in plain text — never JSON, never a"
    " raw table."
)

# Appended to messages routed through optional model-driven tool selection.
TOOL_OPTIONAL_SUFFIX = (
    "\nYou may use the available tools when they would help answer accurately."
    " If no tool is needed, answer the user's message directly. Respond"
    " conversationally in plain text — never JSON, never a raw table. If you"
    " used a web or knowledge tool, mention the relevant source URLs."
)


# Per-tool policy metadata keyed by the registered callable.
TOOL_POLICIES = adapters.TOOL_POLICIES


def tool_policy(func):
    """Return the validated policy metadata for ``func`` (or ``None``)."""
    return adapters.tool_policy(func)


def resolve_tools(
    allow_diagnostics: bool = False,
    *,
    tools=None,
    source: str | None = None,
):
    """Resolve allowed tool callables from policy metadata.

    Public tools are always eligible. Diagnostic tools require
    ``allow_diagnostics=True`` and a trusted caller source; unknown tools
    without policy metadata are denied.
    """
    candidates = adapters.all_adapter_tools() if tools is None else tools
    resolved = adapters.resolve_adapter_tools(
        allow_diagnostics=allow_diagnostics,
        tools=candidates,
        source=source,
    )
    return list(resolved)


def validate_tool_metadata() -> bool:
    """Validate complete policy coverage and public/diagnostic separation.

    Raises :class:`AdapterError` on missing/inconsistent metadata and returns
    ``True`` when the registry is consistent.
    """
    registered = adapters.all_adapter_tools()
    missing = [getattr(tool, "__name__", repr(tool)) for tool in DIAGNOSTIC_TOOLS if tool_policy(tool) is None]
    if missing:
        raise adapters.AdapterError(
            "registered tools missing policy metadata: " + ", ".join(sorted(missing))
        )
    for tool in registered:
        policy = tool_policy(tool)
        if policy is None:
            raise adapters.AdapterError(
                f"tool '{getattr(tool, '__name__', repr(tool))}' has no policy metadata"
            )
        for field in ("name", "description", "access", "timeout_s", "cache_ttl_s"):
            if getattr(policy, field) in (None, ""):
                raise adapters.AdapterError(
                    f"tool '{policy.name}' has incomplete metadata field {field}"
                )
        if policy.access == adapters.ACCESS_PUBLIC and tool not in PUBLIC_TOOLS:
            raise adapters.AdapterError(
                f"public tool '{policy.name}' is missing from PUBLIC_TOOLS"
            )
        if policy.access == adapters.ACCESS_DIAGNOSTIC and tool in PUBLIC_TOOLS:
            raise adapters.AdapterError(
                f"diagnostic tool '{policy.name}' is exposed in PUBLIC_TOOLS"
            )
    if set(PUBLIC_TOOLS) - set(DIAGNOSTIC_TOOLS):
        raise adapters.AdapterError("PUBLIC_TOOLS must be a subset of DIAGNOSTIC_TOOLS")
    if len(set(DIAGNOSTIC_TOOLS)) != len(DIAGNOSTIC_TOOLS):
        raise adapters.AdapterError("DIAGNOSTIC_TOOLS contains duplicates")
    return True


# Fail fast at import if the built-in registry is internally inconsistent.
validate_tool_metadata()
