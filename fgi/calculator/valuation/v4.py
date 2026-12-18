"""V4 = 波动率维度的反向滚动百分位（QVIX 为主，RV20 兜底）。

口径与取数（ADR-0006）
----------------------
V4 的主口径是 50ETF 期权隐含波动率。2026-11-18 及以前的历史来自库内 ``v4_qvix``
（期权论坛 QVIX，已停更）；2026-11-19 起改用上交所官方逐合约 IV（``query.sse.com.cn``
期权风险指标）复刻的 30 天 ATM IV，落在 ``v4_iv``。切换点 ``V4_CUTOVER_DATE`` 之前的
日期只读 ``v4_qvix``，之后只读 ``v4_iv``（两者拼接成连续序列算百分位，过期冻结的
QVIX 行绝不会被当作切换日之后的值）。

因此 V4 与 M3/F3 同形（ADR-0005）：历史一律从库内读，只用数据源补当天。SSE 虽能按
``trade_date`` 查历史，但历史缺口只由显式离线脚本回填，计算器本身不为任意历史日期联网。

兜底：新源若长期没有数据（> ``RV_FALLBACK_AFTER_DAYS`` 个自然日），当日改用
「上证综指 20 日年化已实现波动率」的百分位，状态记 ``substituted``。
只对当天生效——历史缺口不拿代理去填，否则分数会在两种度量之间来回跳。
与 QVIX 在 2015-02~2026-11 的 2847 个共同交易日上相关性 0.815。

方向不变：波动率高（恐慌）→ 得分低；波动率低（平静）→ 得分高。
"""

import logging
from datetime import date as date_cls
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from fgi.calculator.common import lookback_start, mark_success, missing, save_score
from fgi.calculator.status import StatusRecorder
from fgi.collector.base import DataSourceStatus
from fgi.collector.fallback import DataSourceManager
from fgi.common.utils import rolling_percentile
from fgi.config.settings import PERCENTILE_WINDOW_YEARS
from fgi.indicators.registry import raw_key, raw_keys
from fgi.storage.database import Database

K = raw_keys("v4")
# 取数链名。与 raw_key 不同名：链指「怎么取」，键指「落在哪一列」。
CHAIN = "v4_vol"

logger = logging.getLogger(__name__)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
# 已实现波动率窗口（交易日）；年化系数用 252。
RV_WINDOW = 20
# QVIX 分钟文件冻结、上交所官方 IV 自这天起成为主源（ADR-0006）。
V4_CUTOVER_DATE = "2026-11-19"
# 主源停更超过这么多自然日，才允许当日用代理兜底（短期停更交给 forward-fill）。
RV_FALLBACK_AFTER_DAYS = 21


def v4_raw_key(date: str) -> str:
    """V4 IV 在 ``raw_data`` 里的键：切换点前 ``v4_qvix``，之后 ``v4_iv``。"""
    return K["iv"] if date >= V4_CUTOVER_DATE else K["legacy_qvix"]


def _latest_business_day(today: date_cls) -> date_cls:
    """最近一个工作日（周末回退到周五）；交易日历由调用方负责，这里只处理周末。"""
    while today.weekday() >= 5:
        today -= timedelta(days=1)
    return today


def _is_live_target(date: str) -> bool:
    """是否为当前这趟运行的目标日（今天，或周末/跨午夜延迟时的最近工作日）。

    历史日期只能从库内读；回填由 ``scripts/backfill_v4_iv.py`` 显式联网完成。
    """
    today = datetime.now(SHANGHAI_TZ).date()
    return date in {today.isoformat(), _latest_business_day(today).isoformat()}


def _as_close_frame(raw: pd.DataFrame) -> pd.DataFrame | None:
    if raw.empty:
        return None
    return raw.assign(close=raw["value"])[["date", "close"]]


class V4Calculator:
    """V4：波动率反向百分位（QVIX 为主，长期停更时当日用 RV20 兜底）。"""

    def __init__(
        self,
        data_manager: DataSourceManager,
        db: Database,
        status: StatusRecorder | None = None,
    ):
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
        if lookback_days is None:
            lookback_days = self._window + 60
        start_date = lookback_start(date, lookback_days)

        db_data = self._db.get_raw_data(K["iv"], start_date, date)
        fetched_freshly = False

        # DB-first：只有当前运行的目标日（上海今天/跨午夜的昨天）才允许补数；
        # 任意历史缺口留给显式离线回填，计算器不为历史日期联网。
        if date >= V4_CUTOVER_DATE and _is_live_target(date) and not self._has_value(db_data, date):
            result = self._data_manager.fetch(CHAIN, "fetch_v4_iv", date, date)
            if result.status == DataSourceStatus.HEALTHY and result.data is not None:
                fetched_freshly = True
                for _, row in result.data.iterrows():
                    self._db.upsert_raw_data(date, K["iv"], float(row["close"]))
                self._db.commit()
                db_data = self._db.get_raw_data(K["iv"], start_date, date)

        series = self._combined_series(start_date, date)
        scored = self._score_series(series, date)
        if scored is not None:
            score, percentile = scored
            save_score(self._db, date, "v4", score, {K["percentile"]: percentile})
            mark_success(self._status, "v4", "database", fetched_freshly)
            return {"v4": score, "percentile": percentile, "status": "normal"}

        # 兜底前先确认「不是今天的取数失败，而是这条源长期没数据」。
        if self._may_use_proxy(series, date):
            logger.warning(
                "v4: IV stale since %s, substituting 20-day realized volatility for %s",
                series["date"].max() if not series.empty else "never",
                date,
            )
            return self._run_proxy(date, lookback_days)

        return missing(self._status, "v4", "No IV data", "database")

    # ------------------------------------------------------------------ IV

    def _combined_series(self, start_date: str, date: str) -> pd.DataFrame:
        """按切换点取数：之前读库里的 QVIX 历史，之后只读 v4_iv。"""
        frames = []
        legacy_end = min(
            date, (pd.Timestamp(V4_CUTOVER_DATE) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        )
        if start_date <= legacy_end:
            legacy = _as_close_frame(
                self._db.get_raw_data(K["legacy_qvix"], start_date, legacy_end)
            )
            if legacy is not None:
                frames.append(legacy)
        current_start = max(start_date, V4_CUTOVER_DATE)
        if current_start <= date:
            current = _as_close_frame(self._db.get_raw_data(K["iv"], current_start, date))
            if current is not None:
                frames.append(current)
        if not frames:
            return pd.DataFrame(columns=["date", "close"])
        df = pd.concat(frames, ignore_index=True)
        df["date"] = pd.to_datetime(df["date"])
        df["close"] = pd.to_numeric(df["close"], errors="coerce")
        df = df.dropna(subset=["close"])
        df = df[df["close"] > 0].sort_values("date")
        return df.drop_duplicates("date", keep="last").reset_index(drop=True)

    def _has_value(self, db_data: pd.DataFrame, date: str) -> bool:
        """当天必须有非空正值：历史 NULL 行（数据中断留下的污染行）不能骗过取数。"""
        if db_data.empty or date not in db_data["date"].values:
            return False
        value = db_data[db_data["date"] == date]["value"].iloc[0]
        return bool(pd.notna(value) and value > 0)

    def _score_series(self, df: pd.DataFrame, date: str) -> tuple[float, float] | None:
        if df.empty:
            return None
        df = df.sort_values("date").reset_index(drop=True)
        df["percentile"] = rolling_percentile(df["close"], window=self._window)
        today = df[df["date"] == pd.Timestamp(date)]
        if today.empty:
            return None
        percentile = today["percentile"].iloc[0]
        if pd.isna(percentile):
            return None
        return float(self.calculate_score(percentile)), float(percentile)

    def _may_use_proxy(self, series: pd.DataFrame, date: str) -> bool:
        """代理只对当前运行目标日生效，且要求主源已经长期没有新数据。"""
        if not _is_live_target(date):
            return False
        if series.empty:
            return True
        last = pd.Timestamp(series["date"].max()).date()
        return (date_cls.fromisoformat(date) - last).days > RV_FALLBACK_AFTER_DAYS

    # ------------------------------------------------------------------ 代理兜底

    def _run_proxy(self, date: str, lookback_days: int) -> dict:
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
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        self._status.record("v4", "substituted", "rv20_proxy", f"rv20 proxy; calculated_at={ts}")
        return {"v4": score, "status": "substituted", "percentile": percentile}
