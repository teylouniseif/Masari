"""MAS-6: the scan and the monitor must not overwrite each other's saves."""

import json
import multiprocessing
import time
from datetime import datetime

import pytest

from investment_strategies.options_buy_strategy import OptionsBuyStrategy
from investment_strategies.state_store import atomic_write_json, state_lock
from tests.fakes import FakeBroker, make_position


def strategy():
    return OptionsBuyStrategy(FakeBroker(), decisions_log=None, exits_log=None)


def seed(path):
    s = strategy()
    s.open_positions = [make_position("AAA", "AAA261218C00100000")]
    s.save_positions(path)


def test_interleaved_scan_and_monitor_lose_nothing(tmp_path):
    path = str(tmp_path / "state.json")
    seed(path)

    # The scan loads at :00 and spends minutes scanning without the lock.
    scan = strategy()
    scan.load_positions(path)

    # Meanwhile the monitor closes AAA under the lock and saves.
    with state_lock(path):
        monitor = strategy()
        monitor.load_positions(path)
        pos = monitor.open_positions[0]
        monitor.close_position({"position": pos, "current_price": 3.0, "exit_reason": "Stop Loss Hit"})
        monitor.save_positions(path)

    # The scan then places an order: under the lock, after reloading.
    with state_lock(path):
        scan.load_positions(path)
        scan.open_positions.append(make_position("BBB", "BBB261218P00050000", "put"))
        scan.save_positions(path)

    data = json.load(open(path))
    assert [p["symbol"] for p in data["open_positions"]] == ["BBB"]
    assert [(p["symbol"], p["exit_reason"]) for p in data["closed_positions"]] == [("AAA", "Stop Loss Hit")]


def _hold_lock(path, seconds, ready):
    with state_lock(path):
        ready.set()
        time.sleep(seconds)


def test_lock_excludes_another_process(tmp_path):
    path = str(tmp_path / "state.json")
    ready = multiprocessing.Event()
    child = multiprocessing.Process(target=_hold_lock, args=(path, 2.0, ready))
    child.start()
    assert ready.wait(5)
    with pytest.raises(TimeoutError):
        with state_lock(path, timeout_seconds=0.5):
            pass
    child.join()
    with state_lock(path, timeout_seconds=1):
        pass


def test_atomic_write_leaves_old_file_on_failure(tmp_path):
    path = str(tmp_path / "state.json")
    atomic_write_json(path, {"ok": 1})

    class Boom:
        pass

    def bad_default(value):
        raise TypeError("not serialisable")

    with pytest.raises(TypeError):
        atomic_write_json(path, {"bad": Boom()}, default=bad_default)
    assert json.load(open(path)) == {"ok": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_round_trip_keeps_meta_and_unfilled(tmp_path):
    path = str(tmp_path / "state.json")
    s = strategy()
    s.unfilled_entries = [{"option_symbol": "X", "style": "ask"}]
    s.state_meta = {"last_monitor_at": datetime(2026, 11, 30, 10, 0).isoformat()}
    s.save_positions(path)
    t = strategy()
    t.load_positions(path)
    assert t.unfilled_entries == s.unfilled_entries
    assert t.state_meta["last_monitor_at"] == "2026-11-30T10:00:00"
