import json
import logging
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError

import main
from main import app
from request_harness import make_fake


@pytest.fixture
def api(monkeypatch):
    fake = make_fake(monkeypatch)
    with TestClient(app) as client:
        yield client, fake


def _submit(client, query="hello", **kwargs):
    headers = kwargs.pop("headers", None)
    return client.post("/api/process_query", json={"query": query, **kwargs}, headers=headers)


def test_admission_error_codes_and_headers(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(main, "_ADMISSION_RETRY_AFTER_MIN_S", 2)
    monkeypatch.setattr(main, "_ADMISSION_RETRY_AFTER_MAX_S", 7)

    online_queue = main.DESKTOP_RESPONSE_QUEUE
    queue_limit = main._queue_limit(online_queue)
    fake.delete(f"worker_ready:{online_queue}")
    offline = _submit(client, "offline")
    assert offline.status_code == 503
    body = offline.json()
    assert body["detail"] == "Request worker unavailable"
    assert body["code"] == "worker_offline"
    assert body["request_id"] == offline.headers["X-Request-ID"]
    assert 2 <= int(offline.headers["Retry-After"]) <= 7
    assert offline.headers["X-Queue-Depth"] == "0"
    assert offline.headers["X-Queue-Limit"] == str(queue_limit)

    fake.set(f"worker_ready:{online_queue}", "1")
    for index in range(queue_limit):
        fake.lpush(
            online_queue,
            json.dumps({"unique_id": f"seed-{index}", "message": "x", "source": "godot"}),
        )
    full = _submit(client, "full")
    assert full.status_code == 503
    assert full.json()["code"] == "queue_full"
    assert full.json()["detail"] == "Request queue is full"
    assert int(full.headers["Retry-After"]) == 7
    assert full.headers["X-Queue-Depth"] == str(queue_limit)
    assert full.headers["X-Queue-Limit"] == str(queue_limit)
    fake.delete(online_queue)
    fake.delete(f"{main.CLIENT_RATE_KEY_PREFIX}:legacy")

    monkeypatch.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", 2)
    assert _submit(client, "one").status_code == 200
    assert _submit(client, "two").status_code == 200
    limited = _submit(client, "three")
    assert limited.status_code == 429
    assert limited.json()["code"] == "rate_limited"
    assert limited.json()["detail"] == "Request rate limit exceeded"
    assert int(limited.headers["Retry-After"]) >= 1
    assert limited.headers["X-RateLimit-Limit"] == "2"
    assert limited.headers["X-RateLimit-Remaining"] == "0"
    assert int(limited.headers["X-RateLimit-Reset"]) >= 1
    assert "X-Queue-Depth" in limited.headers
    assert "X-Queue-Limit" in limited.headers

    fake.delete(f"{main.CLIENT_RATE_KEY_PREFIX}:legacy")
    assert _submit(client, "reset").status_code == 200

    monkeypatch.setattr(fake, "incr", Mock(side_effect=ConnectionError("redis down")))
    down = _submit(client, "down")
    assert down.status_code == 503
    assert down.json()["code"] == "queue_unavailable"
    assert "Retry-After" in down.headers
    assert down.headers["X-Queue-Limit"] == str(main._queue_limit(main.DESKTOP_RESPONSE_QUEUE))


def test_queue_eval_redis_failure_returns_admission_code(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(fake, "eval", Mock(side_effect=ConnectionError("down")))
    response = _submit(client, "unavailable")
    assert response.status_code == 503
    assert response.json()["code"] == "queue_unavailable"
    assert response.headers["Retry-After"] == str(main._ADMISSION_RETRY_AFTER_MIN_S)
    assert "X-Queue-Depth" in response.headers
    assert response.headers["X-Queue-Limit"] == str(
        main._queue_limit(main.DESKTOP_RESPONSE_QUEUE)
    )


def test_rate_limit_is_per_caller_label_and_resets(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(main, "CLIENT_TOKENS", {"alpha": "token-alpha", "beta": "token-beta"})
    monkeypatch.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", 1)

    alpha_headers = {"X-Dorf-Token": "token-alpha"}
    beta_headers = {"X-Dorf-Token": "token-beta"}
    assert _submit(client, "alpha one", headers=alpha_headers).status_code == 200
    alpha_limited = _submit(client, "alpha two", headers=alpha_headers)
    assert alpha_limited.status_code == 429
    assert alpha_limited.json()["code"] == "rate_limited"
    assert int(alpha_limited.headers["Retry-After"]) <= main._CLIENT_RATE_WINDOW_S

    # A different caller label has its own fixed window.
    assert _submit(client, "beta one", headers=beta_headers).status_code == 200
    assert _submit(client, "beta two", headers=beta_headers).status_code == 429
    assert 0 < fake.ttl(f"{main.CLIENT_RATE_KEY_PREFIX}:alpha") <= main._CLIENT_RATE_WINDOW_S
    assert 0 < fake.ttl(f"{main.CLIENT_RATE_KEY_PREFIX}:beta") <= main._CLIENT_RATE_WINDOW_S

    fake.delete(f"{main.CLIENT_RATE_KEY_PREFIX}:alpha")
    assert _submit(client, "alpha reset", headers=alpha_headers).status_code == 200


def test_queue_cap_is_per_client_and_global(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(
        main,
        "CLIENT_TOKENS",
        {
            "alpha": "a-token",
            "beta": "b-token",
            "c": "c-token",
            "d": "d-token",
        },
    )
    monkeypatch.setattr(main, "_CLIENT_QUEUE_LIMIT", 1)
    monkeypatch.setattr(
        main,
        "_QUEUE_LIMITS",
        {**main._QUEUE_LIMITS, main.DESKTOP_RESPONSE_QUEUE: 3},
    )
    monkeypatch.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", 100)

    assert _submit(client, "a1", headers={"X-Dorf-Token": "a-token"}).status_code == 200
    capped = _submit(client, "a2", headers={"X-Dorf-Token": "a-token"})
    assert capped.status_code == 503
    assert capped.json()["code"] == "queue_full"
    assert capped.headers["X-Queue-Depth"] == "1"
    assert capped.headers["X-Queue-Limit"] == "1"

    # Another label still has room in the shared queue.
    assert _submit(client, "b1", headers={"X-Dorf-Token": "b-token"}).status_code == 200
    assert _submit(client, "b2", headers={"X-Dorf-Token": "b-token"}).status_code == 503

    # Fill the remaining global slot with a third label.
    assert _submit(client, "c1", headers={"X-Dorf-Token": "c-token"}).status_code == 200
    # Unknown token is rejected now that tokens are configured.
    assert _submit(client, "bad", headers={"X-Dorf-Token": "wrong"}).status_code == 401
    global_full = _submit(client, "d1", headers={"X-Dorf-Token": "d-token"})
    assert global_full.status_code == 503
    assert global_full.json()["code"] == "queue_full"
    assert global_full.headers["X-Queue-Limit"] == "3"
    assert global_full.headers["X-Queue-Depth"] == "3"

    stage_a = json.loads(fake.get(f"request_stage:{_last_stage_id(fake, 'alpha')}"))
    assert stage_a["caller"] == "alpha"


def _last_stage_id(fake, caller):
    for key in fake.scan_iter("request_stage:*"):
        entry = main._decode_marker(fake.get(key))
        if entry.get("caller") == caller:
            return entry["request_id"]
    raise AssertionError(f"no stage for caller {caller}")


def test_caller_labels_for_tokens_tailscale_and_legacy(api, monkeypatch):
    client, fake = api
    # Legacy unauthenticated local mode.
    legacy = _submit(client, "legacy query")
    assert legacy.status_code == 200
    legacy_id = legacy.json()["unique_id"]
    legacy_stage = json.loads(fake.get(f"request_stage:{legacy_id}"))
    assert legacy_stage["caller"] == "legacy"
    history = client.get("/api/requests").json()["requests"]
    assert history[0]["caller"] == "legacy"

    monkeypatch.setattr(main, "DORF_API_TOKEN", "legacy-token")
    monkeypatch.setattr(main, "CLIENT_TOKENS", {"phone": "phone-token"})
    assert _submit(client, "missing").status_code == 401
    assert _submit(client, "bad", headers={"X-Dorf-Token": "wrong"}).status_code == 401

    desktop = _submit(client, "desktop", headers={"X-Dorf-Token": "legacy-token"})
    assert desktop.status_code == 200
    desktop_id = desktop.json()["unique_id"]
    assert json.loads(fake.get(f"request_stage:{desktop_id}"))["caller"] == "desktop"

    phone = _submit(client, "phone", headers={"X-Dorf-Token": "phone-token"})
    assert phone.status_code == 200
    phone_id = phone.json()["unique_id"]
    assert json.loads(fake.get(f"request_stage:{phone_id}"))["caller"] == "phone"
    history = client.get(
        "/api/requests?limit=10", headers={"X-Dorf-Token": "legacy-token"}
    )
    assert history.status_code == 200
    labels = {entry["request_id"]: entry["caller"] for entry in history.json()["requests"]}
    assert labels[desktop_id] == "desktop"
    assert labels[phone_id] == "phone"

    monkeypatch.setattr(main, "DORF_API_TOKEN", None)
    monkeypatch.setattr(main, "CLIENT_TOKENS", {})
    monkeypatch.setattr(main, "DORF_TAILSCALE_LOGIN", "owner@example.com")
    identity = {"Tailscale-User-Login": "owner@example.com"}
    with TestClient(app, base_url="http://127.0.0.1:8100") as local:
        assert local.post("/api/process_query", json={"query": "tailscale"}).status_code == 401
        assert local.post(
            "/api/process_query",
            json={"query": "tailscale"},
            headers={"Tailscale-User-Login": "other@example.com"},
        ).status_code == 403
        accepted = local.post(
            "/api/process_query", json={"query": "tailscale"}, headers=identity
        )
        assert accepted.status_code == 200
        uid = accepted.json()["unique_id"]
        assert json.loads(fake.get(f"request_stage:{uid}"))["caller"] == "tailscale"
        state = local.get(f"/api/requests/{uid}", headers=identity).json()
        assert state["caller"] == "tailscale"


def test_client_tokens_env_is_used_at_request_time(api, monkeypatch):
    client, fake = api
    monkeypatch.setenv("DORF_CLIENT_TOKENS", '{"phone": "env-token"}')
    assert _submit(client, "missing").status_code == 401
    accepted = _submit(client, "env token", headers={"X-Dorf-Token": "env-token"})
    assert accepted.status_code == 200
    uid = accepted.json()["unique_id"]
    assert json.loads(fake.get(f"request_stage:{uid}"))["caller"] == "phone"


def test_tokens_are_not_leaked_in_responses_or_logs(api, monkeypatch, caplog):
    client, _ = api
    monkeypatch.setattr(main, "DORF_API_TOKEN", "desktop-secret-token")
    monkeypatch.setattr(main, "CLIENT_TOKENS", {"phone": "phone-secret-token"})
    caplog.set_level(logging.DEBUG, logger="dorf.api")
    bad = _submit(client, "bad", headers={"X-Dorf-Token": "wrong-secret-token"})
    assert bad.status_code == 401
    ok = _submit(client, "ok", headers={"X-Dorf-Token": "phone-secret-token"})
    assert ok.status_code == 200
    assert "secret-token" not in bad.text
    assert "secret-token" not in ok.text
    history = client.get("/api/requests", headers={"X-Dorf-Token": "phone-secret-token"})
    assert history.status_code == 200
    assert "secret-token" not in history.text
    capabilities = client.get("/api/capabilities")
    assert "secret-token" not in capabilities.text
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "secret-token" not in logged


def test_client_token_parser_supports_json_and_comma_list(caplog):
    caplog.set_level(logging.WARNING, logger="dorf.api")
    assert main._parse_client_tokens('{"phone": "t1", "desktop": "t2"}') == {
        "phone": "t1",
        "desktop": "t2",
    }
    assert main._parse_client_tokens("phone:t1,desktop=t2") == {
        "phone": "t1",
        "desktop": "t2",
    }
    assert main._parse_client_tokens(
        '["phone:t1", {"label": "tablet", "token": "t3"}]'
    ) == {"phone": "t1", "tablet": "t3"}
    assert main._parse_client_tokens("bad label:t1,missing") == {}
    assert "t1" not in "\n".join(record.getMessage() for record in caplog.records)


def test_adaptive_retry_after_clamps_depth_ratio(monkeypatch):
    monkeypatch.setattr(main, "_ADMISSION_RETRY_AFTER_MIN_S", 2)
    monkeypatch.setattr(main, "_ADMISSION_RETRY_AFTER_MAX_S", 10)
    assert main._adaptive_retry_after(None, 8) == 2
    assert main._adaptive_retry_after(0, 8) == 2
    assert main._adaptive_retry_after(4, 8) == 6
    assert main._adaptive_retry_after(8, 8) == 10
    assert main._adaptive_retry_after(99, 8) == 10
    assert main._adaptive_retry_after(4, 0) == 2


def test_capabilities_and_version_advertise_admission_quotas_and_ttls(api, monkeypatch):
    client, _ = api
    monkeypatch.setattr(main, "CLIENT_TOKENS", {"phone": "t"})
    monkeypatch.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", 7)
    monkeypatch.setattr(main, "_CLIENT_QUEUE_LIMIT", 3)
    caps = client.get("/api/capabilities").json()
    assert caps["capabilities"]["admission_feedback"] is True
    assert caps["capabilities"]["scoped_clients"] is True
    assert caps["capabilities"]["request_history"] is True
    assert caps["capabilities"]["per_client_rate_limit"] is True
    assert caps["request_history"] is True
    assert caps["admission"]["codes"] == main._ADMISSION_ERROR_CODES
    assert caps["admission"]["codes"]["queue_full"] == 503
    assert caps["admission"]["codes"]["worker_offline"] == 503
    assert caps["admission"]["codes"]["rate_limited"] == 429
    assert caps["rate_limits"]["per_client_per_minute"] == 7
    assert caps["rate_limits"]["client_queue_limit"] == 3
    assert caps["limits"]["client_rate_limit_per_minute"] == 7
    assert caps["limits"]["client_queue_limit"] == 3
    assert caps["limits"]["request_history_ttl_s"] == main._REQUEST_HISTORY_TTL_S
    assert caps["ttls"]["response_ttl_s"] == main._RESPONSE_TTL_S
    assert caps["history"]["endpoint"] == "/api/requests"
    assert caps["clients"]["named_token_count"] == 1
    assert caps["purge_status_codes"]["purged"] == 200

    version = client.get("/api/version").json()
    assert version["limits"]["client_rate_limit_per_minute"] == 7
    assert version["admission"]["codes"]["rate_limited"] == 429
    assert version["history"]["ttl_s"] == main._REQUEST_HISTORY_TTL_S
