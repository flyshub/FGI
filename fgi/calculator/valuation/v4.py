"""V4 = 波动率维度的反向滚动百分位。

口径切换（ADR-0006）
-------------------
上游 QVIX（50ETF 期权隐含波动率，optbbs 的 k.csv）自 2026-11-19 起停更：
整行空白、其后无新行，akshare 的 10 个 QVIX 函数全部停在 2026-11-18。
免费源里没有带历史的隐含波动率替代（上交所每日统计无 IV、东财只有当日快照），
因此自 ``CUTOVER_DATE`` 起改用「上证综指 20 日年化已实现波动率」代理：
与 QVIX 在 2015-02~2026-11 的 2847 个共同交易日上相关性 0.815，量级一致。

切点之前的历史分数保持原始 QVIX 口径不变（ADR-0004）：legacy 分支只读库内
``v4_qvix``，不再联网。两条分支的百分位各自在自己的序列里算，不发生混合。

方向不变：波动率高（恐慌）→ 得分低；波动率低（平静）→ 得分高。
"""

from datetime import datetime

import numpy as np
import pandas as pd

from fgi.calculator.common import missing, save_score
from fgi.calculator.status import StatusRecorder
from fgi.collector.fallback import DataSourceManager
from fgi.common.utils import rolling_percentile
from fgi.config.settings import PERCENTILE_WINDOW_YEARS
from fgi.indicators.registry import raw_key, raw_keys
from fgi.storage.database import Database

K = raw_keys("v4")

# 代理口径生效日（含）。此前的 V4 分数冻结在 QVIX 口径上。
CUTOVER_DATE = "2026-12-15"
# 已实现波动率窗口（交易日）；年化系数用 252。
RV_WINDOW = 20
# 冻结的历史源键：只读，不再写入，故不登记在 registry 的写入表里。
LEGACY_QVIX_KEY = "v4_qvix"


class V4Calculator:
    """V4：波动率反向百分位（切点前 QVIX，切点后 20 日已实现波动率）。"""

    def __init__(
        self,
        data_manager: DataSourceManager,
        db: Database,
        status: StatusRecorder | None = None,
    ):
        # data_manager 保留在签名里：FGICalculator 用统一签名构造所有指标；
        # 但 V4 自代理切换起不再有数据源，只用库内数据。
        self._data_manager = data_manager
        self._db = db
        self._status = status if status is not None else StatusRecorder(db)
        self._window = PERCENTILE_WINDOW_YEARS * 252

    def calculate_score(self, percentile: float) -> float:
        # 反向：高百分位（波动率历史高位）→ 低分 = 恐慌
        return (1.0 - percentile) * 100

    def calculate_realized_volatility(self, close: pd.Series) -> pd.Series:
        """20 日年化已实现波动率（%）：log 收益的样本标准差 × √252 × 100。"""
        log_return = np.log(close / close.shift(1))
        return log_return.rolling(RV_WINDOW, min_periods=RV_WINDOW).std() * np.sqrt(252) * 100

    def run(self, date: str, lookback_days: int = None) -> dict:
        self._status.begin(date)
        if date < CUTOVER_DATE:
            return self._run_legacy(date, lookback_days)
        return self._run_proxy(date, lookback_days)

    # ------------------------------------------------------------------ 代理口径

    def _run_proxy(self, date: str, lookback_days: int | None) -> dict:
        if lookback_days is None:
            lookback_days = self._window + RV_WINDOW + 60
        start_date = (pd.Timestamp(date) - pd.Timedelta(days=lookback_days * 1.5)).strftime(
            "%Y-%m-%d"
        )

        # M3 在 FGICalculator 里先于 V4 运行，m3_close 是上证综指日收盘（DB-first）。
        raw = self._db.get_raw_data(raw_key("m3", "close"), start_date, date)
        if raw.empty:
            return missing(self._status, "v4", "No index close data", "database")

        df = pd.DataFrame({"date": pd.to_datetime(raw["date"]), "close": raw["value"]})
        df = df.dropna(subset=["close"])
        df = df[df["close"] > 0].sort_values("date").reset_index(drop=True)
        df["rv"] = self.calculate_realized_volatility(df["close"])

        # 落库已实现波动率序列：派生量、可重算，供百分位窗口使用。
        for _, row in df.dropna(subset=["rv"]).iterrows():
            self._db.upsert_raw_data(row["date"].strftime("%Y-%m-%d"), K["rv"], float(row["rv"]))
        self._db.commit()

        df = df.dropna(subset=["rv"]).reset_index(drop=True)
        if df.empty:
            return missing(self._status, "v4", "Insufficient history", "database")

        df["percentile"] = rolling_percentile(df["rv"], window=self._window)
        today = df[df["date"] == pd.Timestamp(date)]
        if today.empty:
            return missing(self._status, "v4", "No data for date", "database")

        percentile = today["percentile"].iloc[0]
        if pd.isna(percentile):
            return missing(self._status, "v4", "Insufficient history", "database")

        score = float(self.calculate_score(percentile))
        save_score(self._db, date, "v4", score, {K["percentile"]: percentile})
        self._record_success(date, "rv20")
        return {"v4": score, "status": "normal", "percentile": percentile}

    # ------------------------------------------------------------------ 历史口径

    def _run_legacy(self, date: str, lookback_days: int | None) -> dict:
        """2026-12-15 之前的日期：原始 QVIX 口径，只读库内已冻结的历史。"""
        if lookback_days is None:
            lookback_days = self._window + 60
        start_date = (pd.Timestamp(date) - pd.Timedelta(days=lookback_days * 1.5)).strftime(
            "%Y-%m-%d"
        )

        raw = self._db.get_raw_data(LEGACY_QVIX_KEY, start_date, date)
        if raw.empty:
            return missing(self._status, "v4", "No QVIX data", "database")

        df = pd.DataFrame({"date": pd.to_datetime(raw["date"]), "close": raw["value"]})
        df = df.dropna(subset=["close"])
        df = df[df["close"] > 0].sort_values("date").reset_index(drop=True)
        if df.empty:
            return missing(self._status, "v4", "No QVIX data", "database")

        df["percentile"] = rolling_percentile(df["close"], window=self._window)
        today = df[df["date"] == pd.Timestamp(date)]
        if today.empty:
            return missing(self._status, "v4", "No data for date", "database")

        percentile = today["percentile"].iloc[0]
        if pd.isna(percentile):
            return missing(self._status, "v4", "Insufficient data", "database")

        score = float(self.calculate_score(percentile))
        save_score(self._db, date, "v4", score, {K["percentile"]: percentile})
        self._record_success(date, "legacy_qvix")
        return {"v4": score, "status": "normal", "percentile": percentile}

    def _record_success(self, date: str, measure: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        self._status.record("v4", "normal", "database", f"{measure}; calculated_at={ts}")
