import ssl as ssl_module

import bot.tools.ssl_expiry as se


def test_parse_not_after_handles_double_spaces():
    dt = se._parse_not_after("Jun  1 12:00:00 2030 GMT")
    assert (dt.year, dt.month, dt.day) == (2030, 6, 1)
    assert dt.tzinfo is not None


def test_query_target_computes_days_left(monkeypatch):
    der = b"\x30\x82"  # arbitrary DER bytes
    pem = ssl_module.DER_cert_to_PEM_cert(der)

    monkeypatch.setattr(se, "_fetch_certificate", lambda host, port: der)
    monkeypatch.setattr(
        se, "_openssl_expiry", lambda p: ("Jun  1 12:00:00 2099 GMT", "CN=example.com")
    )
    monkeypatch.setattr(se.ssl, "DER_cert_to_PEM_cert", lambda d: pem)

    report = se._query_target("example.com")
    assert "example.com:" in report
    assert "days left" in report
    assert "(expires Jun 01 2099)" in report


def test_query_target_marks_expired(monkeypatch):
    monkeypatch.setattr(se, "_fetch_certificate", lambda host, port: b"\x30\x82")
    monkeypatch.setattr(
        se, "_openssl_expiry", lambda p: ("Aug 20 12:00:00 2026 GMT", "CN=example.com")
    )
    monkeypatch.setattr(se.ssl, "DER_cert_to_PEM_cert", lambda d: "PEM")

    report = se._query_target("example.com")
    assert "EXPIRED" in report
    assert "days ago" in report


def test_query_target_port_defaults_to_443(monkeypatch):
    seen = {}

    def fake_fetch(host, port):
        seen["host"], seen["port"] = host, port
        return b"\x30\x82"

    monkeypatch.setattr(se, "_fetch_certificate", fake_fetch)
    monkeypatch.setattr(se, "_openssl_expiry", lambda p: ("Jun  1 12:00:00 2099 GMT", ""))
    monkeypatch.setattr(se.ssl, "DER_cert_to_PEM_cert", lambda d: "PEM")
    se._query_target("example.com")
    assert seen["port"] == 443


def test_sort_key_orders_expired_then_soonest_then_failures():
    assert se._sort_key("b.com: 40 days left (expires Aug 05 2027)") == 40
    assert se._sort_key("a.com: 5 days left (expires Jul 05 2027)") == 5
    assert se._sort_key("e.com: EXPIRED 103 days ago (was Aug 20 2026)") == -103
    assert se._sort_key("c.com: unreachable (timeout)") > se._sort_key(
        "b.com: 40 days left (expires Aug 05 2027)"
    )


def test_report_sorts_expired_first():
    lines = [
        "d.com: 40 days left (expires Aug 05 2027)",
        "e.com: EXPIRED 3 days ago (was Nov 28 2026)",
        "c.com: unreachable (timeout)",
    ]
    ordered = sorted(lines, key=se._sort_key)
    assert ordered[0].startswith("e.com:")
    assert ordered[1].startswith("d.com:")
    assert ordered[2].startswith("c.com:")


def test_failed_target_becomes_unreachable_line(monkeypatch):
    def boom(target):
        raise TimeoutError("connect timed out")

    monkeypatch.setattr(se, "_query_target", boom)
    report = se.collect_ssl_expiry(["dead.example.com"])
    assert report == "dead.example.com: unreachable (connect timed out)"
