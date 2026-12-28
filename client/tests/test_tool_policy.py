from dataclasses import replace

import pytest

from bot.tools import adapters, registry


def test_every_registered_tool_has_complete_policy_metadata():
    assert registry.validate_tool_metadata() is True
    for tool in registry.DIAGNOSTIC_TOOLS:
        policy = registry.tool_policy(tool)
        assert policy is not None
        assert policy.tool is tool
        assert policy.name == tool.__name__
        assert policy.description
        assert policy.access in adapters.VALID_ACCESS
        assert policy.timeout_s > 0
        assert policy.cache_ttl_s >= 0
        assert policy.permissions
        assert policy.capabilities
        assert isinstance(policy.requires_identity, bool)
        assert policy.category

    public = set(registry.PUBLIC_TOOLS)
    diagnostic = set(registry.DIAGNOSTIC_TOOLS)
    assert public <= diagnostic
    for tool in public:
        assert registry.tool_policy(tool).access == "public"
    for tool in diagnostic - public:
        assert registry.tool_policy(tool).access == "diagnostic"


def test_builtin_adapters_cover_all_expected_families():
    expected_tools = {
        "datetime": {registry.get_current_datetime},
        "weather": {registry.get_current_weather, registry.get_weather_forecast},
        "reminders": {
            registry.create_reminder,
            registry.list_reminders,
            registry.cancel_reminder,
        },
        "notes": {
            registry.add_note,
            registry.list_notes,
            registry.search_notes,
            registry.delete_note,
            registry.create_checklist,
            registry.add_checklist_item,
            registry.list_checklist,
            registry.complete_checklist_item,
            registry.delete_checklist,
        },
        "search": {registry.web_search},
        "rag": {registry.knowledge_search},
        "translate": {registry.translate_text},
        "image": {registry.generate_image},
    }
    for name, tools in expected_tools.items():
        adapter = adapters.get_adapter(name)
        assert adapter is not None, name
        assert set(adapter.tools) == tools
        assert adapter.access == "public"
        for tool in adapter.tools:
            assert adapters.tool_policy(tool).access == "public"

    diagnostics = adapters.get_adapter("diagnostics")
    assert diagnostics is not None
    assert diagnostics.access == "diagnostic"
    assert set(diagnostics.tools) == set(registry.DIAGNOSTIC_TOOLS) - set(registry.PUBLIC_TOOLS)
    assert adapters.get_adapter("notes").requires_identity is True
    assert adapters.get_adapter("reminders").requires_identity is True


def test_resolve_tools_uses_policy_and_gates_diagnostics():
    public = registry.resolve_tools()
    assert set(public) == set(registry.PUBLIC_TOOLS)
    assert set(registry.resolve_tools(allow_diagnostics=True)) == set(registry.DIAGNOSTIC_TOOLS)
    for source in ("discord", "godot", "android"):
        assert set(registry.resolve_tools(True, source=source)) == set(
            registry.DIAGNOSTIC_TOOLS
        )
    for source in ("untrusted", "pet", "legacy"):
        assert set(registry.resolve_tools(True, source=source)) == set(
            registry.PUBLIC_TOOLS
        )

    for tool in registry.DIAGNOSTIC_TOOLS:
        policy = registry.tool_policy(tool)
        if policy.access == "public":
            assert tool in public


def test_resolve_tools_denies_unregistered_callables():
    def mystery_tool():
        return "unknown"

    assert registry.resolve_tools(tools=[mystery_tool]) == []
    assert registry.resolve_tools(
        tools=[mystery_tool, registry.get_current_datetime]
    ) == [registry.get_current_datetime]


def test_diagnostic_gating_follows_policy_not_list_membership(monkeypatch):
    policy = registry.tool_policy(registry.get_current_datetime)
    assert policy is not None
    diagnostic_copy = replace(policy, access=adapters.ACCESS_DIAGNOSTIC)
    monkeypatch.setitem(
        adapters.TOOL_POLICIES, registry.get_current_datetime, diagnostic_copy
    )
    assert registry.get_current_datetime not in registry.resolve_tools(False)
    assert registry.get_current_datetime in registry.resolve_tools(True)


def test_tool_policy_validation_rejects_incomplete_metadata():
    base = dict(
        tool=lambda: None,
        name="calendar_read",
        description="Read calendar events.",
        access="public",
        timeout_s=5.0,
        cache_ttl_s=0.0,
        permissions=("calendar:read",),
        capabilities=("calendar.read",),
        requires_identity=False,
        category="calendar",
    )
    policy = adapters.ToolPolicy(**base)
    assert policy.name == "calendar_read"
    assert adapters.validate_tool_policy(policy) is policy
    for override in (
        {"tool": "not callable"},
        {"name": "Bad Name"},
        {"description": ""},
        {"access": "admin"},
        {"timeout_s": 0},
        {"timeout_s": float("inf")},
        {"cache_ttl_s": -1},
        {"permissions": ()},
        {"capabilities": ("",)},
        {"requires_identity": "yes"},
        {"category": "Bad Category"},
    ):
        with pytest.raises(adapters.AdapterError):
            adapters.ToolPolicy(**{**base, **override})
    with pytest.raises(adapters.AdapterError):
        adapters.validate_tool_policy(object())


def test_policy_registration_tracks_adapters_and_duplicates():
    def public_tool():
        """Public test tool."""
        return "ok"

    def diagnostic_tool():
        """Diagnostic test tool."""
        return "diag"

    with adapters.preserve_policy_registry():
        public_adapter = adapters.ToolAdapter(
            name="test-public-family",
            description="Public test family.",
            tools=(public_tool,),
            access="public",
            permissions=("test:read",),
            capabilities=("test.read",),
            parameter_notes="No parameters.",
            result_notes="Plain text.",
            category="test",
        )
        diagnostic_adapter = adapters.ToolAdapter(
            name="test-diagnostic-family",
            description="Diagnostic test family.",
            tools=(diagnostic_tool,),
            access="diagnostic",
            permissions=("test:diagnostic",),
            capabilities=("test.diagnostic",),
            parameter_notes="No parameters.",
            result_notes="Plain text.",
            category="test",
        )
        adapters.register_adapter(public_adapter)
        adapters.register_adapter(diagnostic_adapter)
        assert adapters.tool_policy(public_tool).access == "public"
        assert adapters.tool_policy(diagnostic_tool).access == "diagnostic"
        assert adapters.resolve_adapter_tools(
            tools=[public_tool, diagnostic_tool]
        ) == (public_tool,)
        assert set(
            adapters.resolve_adapter_tools(
                allow_diagnostics=True, tools=[public_tool, diagnostic_tool]
            )
        ) == {public_tool, diagnostic_tool}
        with pytest.raises(adapters.AdapterError, match="already registered"):
            adapters.register_adapter(public_adapter)
        replacement = adapters.ToolAdapter(
            name="test-public-family",
            description="Updated public test family.",
            tools=(public_tool,),
            access="public",
            permissions=("test:read",),
            capabilities=("test.read",),
            parameter_notes="No parameters.",
            result_notes="Plain text.",
            category="test",
        )
        adapters.register_adapter(replacement, replace=True)
        assert adapters.get_adapter("test-public-family") is replacement


def test_adapter_validation_checks_identity_and_category_fields():
    base = dict(
        name="calendar",
        description="Read calendar events.",
        tools=(),
        access="public",
        permissions=("calendar:read",),
        capabilities=("calendar.read",),
        parameter_notes="No parameters.",
        result_notes="Plain text.",
    )
    for override in (
        {"requires_identity": "yes"},
        {"category": "Bad Category"},
    ):
        with pytest.raises(adapters.AdapterError):
            adapters.ToolAdapter(**{**base, **override})
