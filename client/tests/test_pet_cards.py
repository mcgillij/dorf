import asyncio
from unittest.mock import AsyncMock

from bot.tools import pet_cards


def test_services_show_failures_first_and_keep_the_port(monkeypatch):
    urls = ["http://host:8100/ready", "https://host:9191/ready"]
    monkeypatch.setattr(pet_cards, "SERVICE_URLS", urls)
    monkeypatch.setattr(pet_cards, "probe_services", AsyncMock(return_value=[
        (urls[0], "OK 200 (2ms)"), (urls[1], "FAIL 503 (3ms)"),
    ]))
    summary, card = asyncio.run(pet_cards.service_health())
    assert summary == "1 service needs attention."
    assert card["checked_at"] > 0
    assert card["rows"][0] == {"label": "host:9191/ready", "detail": "FAIL 503 (3ms)", "attention": True}


def test_gpu_card_preserves_readings_and_marks_unreachable_hosts(monkeypatch):
    monkeypatch.setattr(pet_cards.remote, "resolve_hosts", lambda: ["local", "remote"])
    monkeypatch.setattr(pet_cards, "gpu_measurements", {"local": ["Test GPU: 4% util"], "remote": []}.get)
    _, card = asyncio.run(pet_cards.gpu_load())
    assert card["rows"][0]["attention"] and card["rows"][0]["label"] == "remote"
    assert card["rows"][1]["detail"] == "Test GPU: 4% util"
