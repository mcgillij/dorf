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


def test_bad_configured_url_does_not_discard_other_readings(monkeypatch):
    urls = ["http://[broken", "https://healthy.example/ready"]
    monkeypatch.setattr(pet_cards, "SERVICE_URLS", urls)
    monkeypatch.setattr(pet_cards, "probe_services", AsyncMock(return_value=[
        (urls[0], "FAIL (InvalidURL)"), (urls[1], "OK 200 (3ms)"),
    ]))
    _, card = asyncio.run(pet_cards.service_health())
    assert [row["label"] for row in card["rows"]] == ["Configured service 1", "healthy.example/ready"]
    assert [row["attention"] for row in card["rows"]] == [True, False]


def test_local_http_protocol_error_does_not_discard_other_readings(monkeypatch):
    from http.client import BadStatusLine
    from scripts import check_stack

    def broken():
        raise BadStatusLine("malformed response")

    monkeypatch.setattr(pet_cards, "SERVICE_URLS", [])
    monkeypatch.setattr(check_stack, "api_ready", broken)
    monkeypatch.setattr(check_stack, "whisper_ready", lambda: True)
    _, card = asyncio.run(pet_cards.service_health())
    assert [row["attention"] for row in card["rows"]] == [True, False]
    assert card["rows"][1]["label"] == "Whisper HTTP"


def test_gpu_card_preserves_readings_and_marks_unreachable_hosts(monkeypatch):
    monkeypatch.setattr(pet_cards.remote, "resolve_hosts", lambda: ["local", "remote"])
    monkeypatch.setattr(pet_cards, "gpu_measurements", {"local": ["Test GPU: 4% util"], "remote": []}.get)
    _, card = asyncio.run(pet_cards.gpu_load())
    assert card["rows"][0]["attention"] and card["rows"][0]["label"] == "remote"
    assert card["rows"][1]["detail"] == "Test GPU: 4% util"


def test_bad_gpu_numbers_do_not_discard_other_hosts(monkeypatch):
    from bot.tools import gpu_status

    hosts = ["one", "bad", "two"]

    def query(host, args):
        if host != "bad":
            return f"GPU {host}, 10, 100, 200, 50"
        return (
            "GPU[0] : Temperature (C) gpu: 45.0\n"
            "GPU[0] : VRAM Total Used Memory (B): not-a-number\n"
            "GPU[0] : VRAM Total Memory (B): 21474836480\n"
        )

    monkeypatch.setattr(pet_cards.remote, "resolve_hosts", lambda: hosts)
    monkeypatch.setattr(pet_cards.remote, "run_remote", query)
    report = gpu_status.collect_gpu_status(hosts).splitlines()
    assert [line.split(":")[0] for line in report] == hosts
    assert "10% load" in report[0] and "10% load" in report[2]
    assert report[1] == "bad: GPU reading unavailable"

    summary, card = asyncio.run(pet_cards.gpu_load())
    assert summary == "Readings from 2 GPUs."
    assert [row["label"] for row in card["rows"]] == ["bad", "one", "two"]
    assert [row["attention"] for row in card["rows"]] == [True, False, False]
