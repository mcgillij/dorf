import asyncio

import bot.tools.service_health as sh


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
