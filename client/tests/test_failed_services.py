import bot.tools.failed_services as fs


def test_no_failed_units():
    assert fs._parse("", "local") == "local: no failed services"


def test_failed_units_with_journal_context():
    output = "nginx.service loaded failed failed A high performance web server\n---\nDec 01 10:00:00 ymir nginx[123]: bind() failed (98)"
    report = fs._parse(output, "ymir")
    assert "ymir: 1 failed unit(s)" in report
    assert "nginx.service" in report
    assert "recent errors:" in report
    assert "bind() failed" in report


def test_failed_units_without_journal():
    output = "cron.service loaded failed failed Regular background program\n---\n"
    report = fs._parse(output, "local")
    assert "local: 1 failed unit(s)" in report
    assert "recent errors:" not in report
