import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import Mock

import matplotlib.pyplot as plt
import pandas as pd
import pytest

from bot import metrics


@pytest.fixture
def archive(tmp_path, monkeypatch):
    path = tmp_path / "metrics.db"
    monkeypatch.setattr(metrics, "METRICS_DB", path)
    # Exercise the real scheduled callback without starting the background loop.
    cog = metrics.Metrics.__new__(metrics.Metrics)
    cog.ensure_tables()
    clock = Mock()
    monkeypatch.setattr(metrics, "datetime", clock)

    def run(day):
        clock.now.return_value = datetime(2026, 1, day, tzinfo=timezone.utc)
        asyncio.run(cog.aggregate_metrics())

    with closing(sqlite3.connect(path)) as db:
        yield db, run


def test_successive_cutoffs_preserve_totals_across_years(archive):
    db, run = archive
    with db:
        db.execute("INSERT INTO weekly_metrics (week, type, count) VALUES ('2025-52', 'message', 8)")
        db.executemany(
            "INSERT INTO bot_usage (timestamp, type, name) VALUES (?, ?, ?)",
            [
                ("2025-12-31 23:59:59", "message", None),
                ("2026-01-01 00:00:00", "message", None),
                ("2026-01-01 00:00:01", "message", None),
                ("2026-01-01 14:00:00", "command", "derf"),
                ("2026-01-02 00:00:00", "command", "nic"),
                ("2026-01-02 00:00:01", "message", None),
            ],
        )
    run(8)
    assert db.execute("SELECT COUNT(*) FROM bot_usage").fetchone() == (4,)
    run(9)
    run(9)
    assert db.execute("SELECT week, type, name, count FROM weekly_metrics ORDER BY 1, 2, 3").fetchall() == [
        ("2025-52", "message", None, 9),
        ("2026-00", "command", "derf", 1),
        ("2026-00", "command", "nic", 1),
        ("2026-00", "message", None, 2),
    ]
    assert db.execute("SELECT timestamp FROM bot_usage").fetchall() == [("2026-01-02 00:00:01",)]


def test_duplicate_legacy_rows_receive_the_increment_only_once(archive):
    db, run = archive
    with db:
        db.executemany(
            "INSERT INTO weekly_metrics (week, type, count) VALUES ('2026-00', 'message', ?)",
            [(3,), (4,)],
        )
        db.execute("INSERT INTO bot_usage (type, timestamp) VALUES ('message', '2026-01-01 00:00:00')")
    run(8)
    run(8)
    assert db.execute("SELECT SUM(count) FROM weekly_metrics").fetchone() == (8,)
    assert db.execute("SELECT COUNT(*) FROM bot_usage").fetchone() == (0,)


def test_failed_purge_rolls_back_archive(archive):
    db, run = archive
    with db:
        db.execute("INSERT INTO bot_usage (type, timestamp) VALUES ('message', '2026-01-01 00:00:00')")
        db.execute("""
            CREATE TRIGGER refuse_purge BEFORE DELETE ON bot_usage
            BEGIN SELECT RAISE(ABORT, 'purge failed'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="purge failed"):
        run(8)
    assert db.execute("SELECT COUNT(*) FROM bot_usage").fetchone() == (1,)
    assert db.execute("SELECT COUNT(*) FROM weekly_metrics").fetchone() == (0,)


def test_concurrent_plots_do_not_retain_figures():
    cog = metrics.Metrics.__new__(metrics.Metrics)
    baseline = plt.get_fignums()

    def render(kind):
        data = pd.DataFrame({"count": [1, 2]})
        if kind == "bar":
            data = data["count"]
        image = cog._render_plot(data, "Activity", "Day", "Count", kind)
        try:
            assert image.fp.read(8) == b"\x89PNG\r\n\x1a\n"
        finally:
            image.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(render, [None, "bar", None]))
    assert plt.get_fignums() == baseline


def test_failed_plot_does_not_retain_figure():
    cog = metrics.Metrics.__new__(metrics.Metrics)
    baseline = plt.get_fignums()
    data = Mock()
    data.plot.side_effect = ValueError("invalid data")
    with pytest.raises(ValueError, match="invalid data"):
        cog._render_plot(data, "Activity", "Day", "Count")
    assert plt.get_fignums() == baseline
