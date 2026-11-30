from datetime import datetime

from investment_strategies.alpaca_optionsplay_sandbox import AlpacaOptionsPlaySandboxExecutor
from investment_strategies.options_buy_strategy import OptionsBuyCriteria, OptionsBuyStrategy
from tests.fakes import FakeBroker


class FakeClock:
    def __init__(self, now=datetime(2026, 12, 1, 11, 0)):
        self.t = 0.0
        self.now = now
        self.on_sleep = None

    def sleep(self, seconds):
        self.t += max(seconds, 0.01)
        if self.on_sleep:
            self.on_sleep(self.t)

    def monotonic(self):
        return self.t


def build(broker=None, now=datetime(2026, 12, 1, 11, 0), **settings):
    broker = broker or FakeBroker()
    criteria = OptionsBuyCriteria()
    for k, v in settings.items():
        setattr(criteria, k, v)
    strategy = OptionsBuyStrategy(broker, criteria=criteria, decisions_log=None, exits_log=None)
    clock = FakeClock(now)
    executor = AlpacaOptionsPlaySandboxExecutor(
        broker, strategy=strategy, sleep=clock.sleep, clock=lambda: clock.now, monotonic=clock.monotonic
    )
    return broker, strategy, executor, clock
