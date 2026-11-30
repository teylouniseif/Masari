"""MAS-35: noticing an outage."""

from datetime import datetime

from investment_strategies import heartbeat


def test_no_missed_runs_between_consecutive_monitors():
    assert heartbeat.missed_monitor_runs(datetime(2026, 12, 1, 10, 0), datetime(2026, 12, 1, 10, 15)) == 0


def test_overnight_gap_is_not_an_outage():
    assert heartbeat.missed_monitor_runs(datetime(2026, 11, 30, 15, 45), datetime(2026, 12, 1, 9, 30)) == 0


def test_weekend_is_not_an_outage():
    assert heartbeat.missed_monitor_runs(datetime(2026, 11, 27, 15, 45), datetime(2026, 11, 30, 9, 30)) == 0


def test_the_november_outage():
    # Last run Nov 18 23:30, next Nov 27 10:00: Nov 19, 20, 23, 24, 25 and 26
    # (Thanksgiving, counted: holidays err toward alerting) at 26 slots each
    # (09:30-15:45), plus 09:30 and 09:45 on Nov 27.
    missed = heartbeat.missed_monitor_runs(datetime(2026, 11, 18, 23, 30), datetime(2026, 11, 27, 10, 0))
    assert missed == 26 * 6 + 2


def test_ping_is_a_noop_without_url(monkeypatch, tmp_path):
    monkeypatch.delenv("MASARI_HEARTBEAT_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    assert heartbeat.ping() is False


def test_ping_posts_to_url_with_suffix(monkeypatch):
    calls = []
    monkeypatch.setenv("MASARI_HEARTBEAT_URL", "https://hc.example/abc")
    monkeypatch.setattr(heartbeat.requests, "post", lambda url, data, timeout: calls.append(url))
    assert heartbeat.ping("/1")
    assert calls == ["https://hc.example/abc/1"]
