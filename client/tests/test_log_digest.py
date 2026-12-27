import json

from bot.log_digest import recent_error_digest


def test_digest_aggregates_errors_from_text_and_json_without_payloads(tmp_path):
    text_line = "2026-12-27 12:00:00,000 - bot.lms - ERROR - model.failed stage=respond_chat error=TimeoutError"
    payload_line = "2026-12-27 12:00:01,000 - bot.sdcog - ERROR - image.job_failed request_id=1 error=OSError private-prompt-marker"
    json_line = json.dumps(
        {
            "ts": "2026-12-27T12:00:02+00:00",
            "level": "ERROR",
            "logger": "bot.lms",
            "message": "model.failed private-answer-marker",
            "request_id": "req-1",
        }
    )
    info_line = "2026-12-27 12:00:03,000 - bot.test - INFO - all good"
    (tmp_path / "bot.log").write_text(
        "\n".join([text_line, payload_line, json_line, info_line]), encoding="utf-8"
    )
    (tmp_path / "bot.log.1").write_text(
        "2026-12-27 11:00:00,000 - bot.lms - ERROR - model.failed stage=respond_chat\n",
        encoding="utf-8",
    )

    digest = recent_error_digest(base_dir=tmp_path)

    assert digest["total_lines"] == 4
    assert digest["files_scanned"] == ["bot.log.1", "bot.log"]
    groups = {(g["logger"], g["event"]): g for g in digest["groups"]}
    assert groups[("bot.lms", "model.failed")]["count"] == 3
    assert groups[("bot.sdcog", "image.job_failed")]["count"] == 1
    rendered = json.dumps(digest)
    assert "private-prompt-marker" not in rendered
    assert "private-answer-marker" not in rendered
    assert "req-1" not in rendered


def test_digest_bounds_bytes_groups_and_handles_missing_files(tmp_path):
    lines = [
        f"2026-12-27 12:00:{i:02d},000 - bot.log{i % 5} - ERROR - event.{i}"
        for i in range(30)
    ]
    (tmp_path / "bot.log").write_text("\n".join(lines), encoding="utf-8")
    digest = recent_error_digest(base_dir=tmp_path, max_bytes=1200, max_groups=3)
    assert len(digest["groups"]) <= 3
    assert digest["total_lines"] < 30

    empty = recent_error_digest(base_dir=tmp_path / "missing")
    assert empty == {"total_lines": 0, "groups": [], "files_scanned": []}


def test_digest_sanitizes_unstructured_event_names(tmp_path):
    line = "2026-12-27 12:00:00,000 - bot.test - CRITICAL - private prompt here"
    (tmp_path / "bot.log").write_text(line, encoding="utf-8")
    digest = recent_error_digest(base_dir=tmp_path)
    assert digest["groups"][0]["event"] == "private"
    assert "prompt here" not in json.dumps(digest)
