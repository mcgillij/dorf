"""Registry of tool functions the LLM can call through LM Studio's act() loop.

To add a tool:
  1. Write a typed function with a docstring in bot/tools/ (the LM Studio SDK
     derives the JSON schema from the signature and docstring, and executes
     the function when the model calls it).
  2. Append it to DIAGNOSTIC_TOOLS here unless it is safe for public chat.

Tools execute synchronously inside model.act() on an executor thread, so
blocking work (subprocess, sync requests) is fine; for async helpers, bridge
with asyncio.run() like search_tool does.

Tools that need per-command state (e.g. a Discord callback) stay wired at
their call site instead, like search_tool in bot.lms.
"""

from bot.tools.container_logs import get_container_logs
from bot.tools.datetime_tools import get_current_datetime
from bot.tools.disk_status import get_disk_usage
from bot.tools.docker_status import get_docker_status
from bot.tools.failed_services import get_failed_services
from bot.tools.gpu_status import get_gpu_status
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
from bot.tools.reminders import cancel_reminder, create_reminder, list_reminders
from bot.tools.service_health import get_service_health
from bot.tools.ssl_expiry import get_ssl_expiry
from bot.tools.tailscale import get_tailscale_status
from bot.tools.weather import get_current_weather, get_weather_forecast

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

# Appended to user queries routed through the tool path, so the model knows
# real data is available and answers in speakable text (pet replies go to TTS).
TOOL_QUERY_SUFFIX = (
    "\nUse the available tools to get real data before answering when they are"
    " relevant. Respond conversationally in plain text — never JSON, never a"
    " raw table."
)
