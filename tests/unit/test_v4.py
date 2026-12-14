"""V4Calculator 单元测试。

口径：QVIX 为主（DB-first，只补当天），QVIX 长期停更时当日用 20 日已实现波动率兜底。
"""

import math
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from fgi.calculator.valuation.v4 import (
    RV_FALLBACK_AFTER_DAYS,
    RV_WINDOW,
    V4Calculator,
)
from fgi.collector.base import DataSourceResult, DataSourceStatus
from fgi.collector.fallback import DataSourceManager
from fgi.storage.database import Database

TODAY = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


@pytest.fixture
def db():
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        path = Path(tmp.name)
    database = Database(path)
    with database:
        database.init_schema()
        yield database
    path.unlink(missing_ok=True)


class StubManager:
    """记录取数调用；不碰网络。"""

    def __init__(self, result: DataSourceResult | None = None):
        self.result = result
        self.calls: list[tuple[str, str, tuple]] = []

    def fetch(self, indicator: str, method: str, *args) -> DataSourceResult:
        self.calls.append((indicator, method, args))
        if self.result is None:
            return DataSourceResult(None, DataSourceStatus.FAILED, "stub", "no data")
        return self.result


@pytest.fixture
def manager():
    return StubManager()


@pytest.fixture
def v4_calculator(db, manager):
    return V4Calculator(cast(DataSourceManager, manager), db)


def _seed(db, key: str, series: pd.Series) -> None:
    for date, value in series.items():
        db.upsert_raw_data(date, key, float(value))
    db.commit()


def _business_days(n: int, end: str) -> pd.Index:
    return pd.date_range(end=end, periods=n, freq="B").strftime("%Y-%m-%d")


def _qvix_series(n: int = 1300, end: str = TODAY) -> pd.Series:
    dates = _business_days(n, end=end)
    values = 18.0 + 5.0 * np.sin(np.linspace(0, 8 * np.pi, n))
    return pd.Series(values, index=dates)


def _index_closes(n: int = 1300, end: str = TODAY) -> pd.Series:
    rng = np.random.default_rng(42)
    rets = rng.normal(0.0002, 0.008, n)
    return pd.Series(
        3000.0 * np.exp(np.cumsum(rets)),
        index=_business_days(n, end=end),
    )


class TestQvixPath:
    """主口径：库内 QVIX 序列 + 反向滚动百分位。"""

    def test_reads_db_and_skips_fetch_when_today_present(self, v4_calculator, db, manager):
        qvix = _qvix_series()
        _seed(db, "v4_qvix", qvix)

        result = v4_calculator.run(TODAY)

        assert result["status"] == "normal"
        assert 0 <= result["v4"] <= 100
        assert manager.calls == [], "库里已有当天值，不应再取数"
        scores = db.get_scores(TODAY, TODAY)
        assert len(scores) == 1 and scores.iloc[0]["V4"] == pytest.approx(result["v4"])

    def test_fetches_today_when_missing(self, v4_calculator, db, manager):
        qvix = _qvix_series()[:-1]
        _seed(db, "v4_qvix", qvix)
        manager.result = DataSourceResult(
            pd.DataFrame({"date": [TODAY], "close": [14.75]}),
            DataSourceStatus.HEALTHY,
            "optbbs",
        )

        result = v4_calculator.run(TODAY)

        assert result["status"] == "normal"
        assert manager.calls == [("v4_vol", "fetch_qvix", (TODAY, TODAY))]
        stored = db.get_raw_data("v4_qvix", TODAY, TODAY)
        assert len(stored) == 1 and float(stored.iloc[0]["value"]) == pytest.approx(14.75)

    def test_fetch_failure_leaves_missing(self, v4_calculator, db):
        _seed(db, "v4_qvix", _qvix_series()[:-1])

        result = v4_calculator.run(TODAY)

        # 近端停更未到阈值：交给 forward-fill，不写代理
        assert result["status"] == "missing"
        assert db.get_raw_data("v4_rv", TODAY, TODAY).empty

    def test_qvix_spike_yields_low_score(self, v4_calculator, db, manager):
        qvix = _qvix_series()
        spike = pd.Series(np.linspace(18.0, 60.0, 40), index=qvix.index[-40:])
        qvix = pd.concat([qvix[:-40], spike])
        _seed(db, "v4_qvix", qvix)

        result = v4_calculator.run(TODAY)

        assert result["status"] == "normal"
        assert result["v4"] < 10

    def test_insufficient_history_missing(self, v4_calculator, db, manager):
        _seed(db, "v4_qvix", _qvix_series(n=120))

        assert v4_calculator.run(TODAY)["status"] == "missing"

    def test_does_not_refetch_historical_dates(self, v4_calculator, db, manager):
        """回填历史日期时库里有值就用库里的；只有缺当天才取数。"""
        qvix = _qvix_series()
        _seed(db, "v4_qvix", qvix)
        old = qvix.index[-30]

        assert v4_calculator.run(old)["status"] == "normal"
        assert manager.calls == []


class TestProxyFallback:
    """兜底：仅当天、且 QVIX 长期停更时，才改用 20 日已实现波动率。"""

    def test_long_outage_substitutes_rv(self, v4_calculator, db, manager):
        stale_end = (
            (datetime.fromisoformat(TODAY) - timedelta(days=RV_FALLBACK_AFTER_DAYS + 5))
            .date()
            .isoformat()
        )
        _seed(db, "v4_qvix", _qvix_series(end=stale_end))
        closes = _index_closes()
        _seed(db, "m3_close", closes)

        result = v4_calculator.run(TODAY)

        assert result["status"] == "substituted"
        assert 0 <= result["v4"] <= 100
        assert not db.get_raw_data("v4_rv", TODAY, TODAY).empty
        assert dict(db.get_indicator_status(TODAY))["v4"] == "substituted"

    def test_never_substitutes_historical_dates(self, v4_calculator, db, manager):
        """历史缺口只用 missing 表示，不拿代理回填，否则分数会来回跳。"""
        stale_end = (datetime.fromisoformat(TODAY) - timedelta(days=400)).date().isoformat()
        _seed(db, "v4_qvix", _qvix_series(end=stale_end))
        _seed(db, "m3_close", _index_closes())
        old = (datetime.fromisoformat(TODAY) - timedelta(days=30)).date().isoformat()

        assert v4_calculator.run(old)["status"] == "missing"

    def test_short_outage_does_not_substitute(self, v4_calculator, db, manager):
        short_end = (datetime.fromisoformat(TODAY) - timedelta(days=3)).date().isoformat()
        _seed(db, "v4_qvix", _qvix_series(end=short_end))
        _seed(db, "m3_close", _index_closes())

        assert v4_calculator.run(TODAY)["status"] == "missing"

    def test_outage_without_index_data_missing(self, v4_calculator, db, manager):
        stale_end = (
            (datetime.fromisoformat(TODAY) - timedelta(days=RV_FALLBACK_AFTER_DAYS + 5))
            .date()
            .isoformat()
        )
        _seed(db, "v4_qvix", _qvix_series(end=stale_end))

        assert v4_calculator.run(TODAY)["status"] == "missing"


class TestRealizedVolatility:
    def test_constant_growth_has_zero_vol(self, v4_calculator):
        closes = pd.Series([100.0 * (1.01**i) for i in range(30)])
        rv = v4_calculator.calculate_realized_volatility(closes)
        assert rv.iloc[-1] == pytest.approx(0.0, abs=1e-10)

    def test_alternating_one_percent(self, v4_calculator):
        """±1% 交替：样本标准差由 log 收益算出，年化 ×√252。"""
        closes = [100.0]
        for i in range(1, 30):
            closes.append(closes[-1] * (1.01 if i % 2 else 0.99))
        rv = v4_calculator.calculate_realized_volatility(pd.Series(closes))
        up, down = math.log(1.01), math.log(0.99)
        mean = (up + down) / 2
        sd = math.sqrt((RV_WINDOW / 2) * ((up - mean) ** 2 + (down - mean) ** 2) / (RV_WINDOW - 1))
        assert rv.iloc[-1] == pytest.approx(sd * math.sqrt(252) * 100, rel=1e-6)

    def test_first_window_is_nan(self, v4_calculator):
        closes = pd.Series([100.0 + i for i in range(25)])
        rv = v4_calculator.calculate_realized_volatility(closes)
        assert rv.iloc[:RV_WINDOW].isna().all()
        assert not math.isnan(rv.iloc[RV_WINDOW])
