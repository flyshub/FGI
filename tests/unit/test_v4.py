"""V4Calculator 单元测试。

口径：2026-12-15 起为「上证综指 20 日年化已实现波动率」代理，之前为 QVIX（冻结）。
"""

import math
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from fgi.calculator.valuation.v4 import CUTOVER_DATE, RV_WINDOW, V4Calculator
from fgi.collector.fallback import DataSourceManager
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


@pytest.fixture
def v4_calculator(db):
    # V4 代理口径不再有数据源：DataManager 留空即可。
    return V4Calculator(DataSourceManager(), db)


def _seed(db, key: str, series: pd.Series) -> None:
    for date, value in series.items():
        db.upsert_raw_data(date, key, float(value))
    db.commit()


def _business_days(n: int, start: str = "2018-01-01") -> pd.Index:
    return pd.date_range(start, periods=n, freq="B").strftime("%Y-%m-%d")


def _index_closes(n: int, end: str = CUTOVER_DATE) -> pd.Series:
    """温和上涨、有小波动的指数收盘序列（避免滚动百分位退化），末尾落在 end。"""
    rng = np.random.default_rng(42)
    rets = rng.normal(0.0002, 0.008, n)
    return pd.Series(
        3000.0 * np.exp(np.cumsum(rets)),
        index=pd.date_range(end=end, periods=n, freq="B").strftime("%Y-%m-%d"),
    )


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


class TestProxyPath:
    """CUTOVER_DATE 之后：20 日已实现波动率 + 反向百分位。"""

    def test_run_normal_and_writes_rv(self, v4_calculator, db):
        closes = _index_closes(1300)
        _seed(db, "m3_close", closes)
        target = closes.index[-1]

        result = v4_calculator.run(target)

        assert result["status"] == "normal"
        assert 0 <= result["v4"] <= 100
        scores = db.get_scores(target, target)
        assert len(scores) == 1 and scores.iloc[0]["V4"] == pytest.approx(result["v4"])
        rv_rows = db.get_raw_data("v4_rv", target, target)
        assert len(rv_rows) == 1 and 0 < rv_rows.iloc[0]["value"] < 200

    def test_volatility_spike_yields_low_score(self, v4_calculator, db):
        """末尾剧烈震荡 → 已实现波动率冲到历史高位 → 反向得分接近 0。"""
        closes = _index_closes(1300)
        dates = closes.index
        spiked = closes.copy()
        # 恒定涨跌不算波动（样本标准差为 0），必须用大幅来回震荡。
        rng = np.random.default_rng(7)
        big = rng.normal(0.0, 0.035, 40)
        spiked.iloc[-40:] = closes.iloc[-41] * np.exp(np.cumsum(big))
        _seed(db, "m3_close", spiked)

        result = v4_calculator.run(dates[-1])

        assert result["status"] == "normal"
        assert result["v4"] < 10, f"波动率飙升应得低分，实际 {result['v4']}"

    def test_insufficient_history_missing(self, v4_calculator, db):
        closes = _index_closes(120)  # 不足 252 个百分位样本
        _seed(db, "m3_close", closes)
        result = v4_calculator.run(closes.index[-1])
        assert result["status"] == "missing"

    def test_no_index_data_missing(self, v4_calculator):
        result = v4_calculator.run("2026-12-16")
        assert result["status"] == "missing"

    def test_cutover_date_uses_proxy(self, v4_calculator, db):
        assert CUTOVER_DATE == "2026-12-15"
        closes = _index_closes(1300, end=CUTOVER_DATE)
        _seed(db, "m3_close", closes)
        result = v4_calculator.run(CUTOVER_DATE)
        assert result["status"] == "normal"


class TestLegacyPath:
    """CUTOVER_DATE 之前：QVIX 口径，只读冻结的历史，不联网。"""

    def test_legacy_reads_frozen_qvix(self, v4_calculator, db):
        dates = _business_days(1300, start="2018-01-01")
        n = len(dates)
        qvix = pd.Series(18.0 + 5.0 * np.sin(np.linspace(0, 8 * np.pi, n)), index=dates)
        _seed(db, "v4_qvix", qvix)

        target = dates[-1]
        assert target < CUTOVER_DATE

        result = v4_calculator.run(target)

        assert result["status"] == "normal"
        assert 0 <= result["v4"] <= 100
        # legacy 分支不写代理序列
        assert db.get_raw_data("v4_rv", target, target).empty

    def test_legacy_qvix_spike_yields_low_score(self, v4_calculator, db):
        dates = _business_days(1400, start="2018-01-01")
        n = len(dates)
        baseline = 18.0 + np.sin(np.linspace(0, 4 * np.pi, n - 100))
        spike = np.linspace(18, 60, 100)
        _seed(db, "v4_qvix", pd.Series(np.concatenate([baseline, spike]), index=dates))

        result = v4_calculator.run(dates[-1])

        assert result["status"] == "normal"
        assert result["v4"] < 10

    def test_legacy_without_qvix_missing(self, v4_calculator):
        assert v4_calculator.run("2026-12-14")["status"] == "missing"
