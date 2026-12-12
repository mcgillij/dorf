import asyncio
from unittest.mock import Mock

import bot.tools.service_health as sh
from bot.tools import ssl_expiry


class FakeResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class FakeSession:
    def __init__(self, *a, **k):
        pass

    def get(self, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        return FakeResponse()


def test_probe_reports_status_and_latency():
    url, status = asyncio.run(sh._probe(FakeSession(), "https://up.example"))
    assert url == "https://up.example"
    assert status.startswith("OK 200")
    assert "ms" in status


def test_probe_reports_failures_without_raising():
    class BoomSession(FakeSession):
        def get(self, url, **kwargs):
            raise asyncio.TimeoutError()

    url, status = asyncio.run(sh._probe(BoomSession(), "https://down.example"))
    assert status.startswith("FAIL")
    assert "TimeoutError" in status


def test_probe_all_joins_results(monkeypatch):
    monkeypatch.setattr(sh, "_probe_all", lambda urls: "https://a.dev: OK 200 (10ms)\nhttps://b.dev: OK 200 (11ms)")
    monkeypatch.setattr(sh, "SERVICE_URLS", ["https://a.dev", "https://b.dev"])
    monkeypatch.setattr(sh.remote, "cached", lambda key, ttl, produce: produce())
    result = sh.get_service_health("")
    assert result.count("OK 200") == 2


def test_no_urls_configured_message(monkeypatch):
    monkeypatch.setattr(sh, "SERVICE_URLS", [])
    monkeypatch.setattr(sh.remote, "cached", lambda key, ttl, produce: produce())
    result = sh.get_service_health("")
    assert "SERVICE_URLS" in result


def test_model_network_diagnostics_reject_unconfigured_targets(monkeypatch):
    monkeypatch.setattr(sh, "SERVICE_URLS", ["https://configured.example"])
    monkeypatch.setattr(ssl_expiry, "SSL_HOSTS", ["configured.example"])
    cached = Mock()
    monkeypatch.setattr(sh.remote, "cached", cached)
    assert "SERVICE_URLS" in sh.get_service_health("https://other.example")
    assert "SSL_HOSTS" in ssl_expiry.get_ssl_expiry("other.example")
    cached.assert_not_called()
