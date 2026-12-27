from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from data.instruments import InstrumentMaster
from data.market_data import CandleAggregator, MarketDataEngine


def test_bucket_uses_ist_even_when_host_timezone_differs():
    agg = CandleAggregator("TEST", 60)
    # 09:15:42 IST must always bucket to 09:15 IST, regardless of host TZ.
    ts = datetime(2026, 12, 17, 9, 15, 42)
    assert agg._bucket(ts) == datetime(2026, 12, 17, 9, 15)


def test_bucket_normalizes_aware_timestamp_to_ist():
    agg = CandleAggregator("TEST", 60)
    aware = datetime(2026, 12, 17, 3, 45, 42, tzinfo=timezone.utc)
    assert agg._bucket(aware) == datetime(2026, 12, 17, 9, 15)


def test_seeded_aware_history_and_live_naive_tick_can_be_compared():
    master = InstrumentMaster()
    engine = MarketDataEngine("minute", master)
    history = pd.DataFrame(
        [{"open": 100, "high": 101, "low": 99, "close": 100, "volume": 10}],
        index=pd.DatetimeIndex([pd.Timestamp("2026-12-17 09:14:00", tz="Asia/Kolkata")]),
    )
    engine.seed_history("TEST", history)
    agg = engine._aggs["TEST"]
    assert agg.add_tick(101, 2, datetime(2026, 12, 17, 9, 14, 59)) is None
    completed = agg.add_tick(102, 5, datetime(2026, 12, 17, 9, 15, 1))
    assert completed is not None
    assert completed["timestamp"] == datetime(2026, 12, 17, 9, 14)
