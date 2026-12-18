"""新鲜度巡检：raw_data 里预期逐日更新的序列停了多久。"""

import tempfile
from pathlib import Path

import pytest

from fgi.output.freshness import (
    STALE_TRADING_DAYS,
    daily_series_raw_keys,
    stale_series,
)
from fgi.storage.database import Database


@pytest.fixture
def db():
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        path = Path(tmp.name)
    database = Database(path)
    with database:
        database.init_schema()
        yield database
    path.unlink(missing_ok=True)


TRADING_DAYS = [f"2026-11-{d:02d}" for d in range(2, 31) if d not in (7, 8, 14, 15, 21, 22, 28, 29)]


def _seed(db, key: str, dates: list[str], value: float = 1.0) -> None:
    for date in dates:
        db.upsert_raw_data(date, key, value)
    db.commit()


class TestDailySeriesRawKeys:
    def test_derived_from_registry_and_excludes_monthly(self):
        keys = daily_series_raw_keys()
        assert "m3_close" in keys
        assert "f1_margin_balance" in keys
        assert "v4_iv" in keys
        assert "v4_qvix" not in keys
        # 月度快照与一次性回填序列不参与日频巡检
        assert "f1_market_cap" not in keys
        assert "v1_pe_ttm" not in keys
        assert "v1_pb" not in keys


class TestStaleSeries:
    def test_fresh_series_not_reported(self, db):
        _seed(db, "m3_close", TRADING_DAYS)
        assert stale_series(db, "2026-11-30", TRADING_DAYS) == []

    def test_series_behind_threshold_reported(self, db):
        _seed(db, "m3_close", TRADING_DAYS[:-10])  # 落后 10 个交易日
        stale = stale_series(db, "2026-11-30", TRADING_DAYS)
        assert [item["raw_key"] for item in stale] == ["m3_close"]
        assert stale[0]["stale_trading_days"] == 10
        assert stale[0]["last_date"] == TRADING_DAYS[-11]

    def test_exactly_threshold_not_reported(self, db):
        _seed(db, "m3_close", TRADING_DAYS[:-STALE_TRADING_DAYS])
        assert stale_series(db, "2026-11-30", TRADING_DAYS) == []

    def test_series_never_populated_ignored(self, db):
        # 库里完全没有该序列：属于「本来就缺」，交给 missing / health_gate
        assert stale_series(db, "2026-11-30", TRADING_DAYS) == []

    def test_sorted_by_gap_desc(self, db):
        _seed(db, "m3_close", TRADING_DAYS[:-8])
        _seed(db, "m1_zt_count", TRADING_DAYS[:-12])
        stale = stale_series(db, "2026-11-30", TRADING_DAYS)
        assert [item["raw_key"] for item in stale] == ["m1_zt_count", "m3_close"]
