"""数据源新鲜度巡检：某条上游序列的最后一天离今天太远 = 这条源悄悄停了。

为什么单开一条巡检
------------------
V4 的 QVIX 在 2026-11-18 停更，之后三周没人发现：它不满足
`ERROR_SUPPRESS_THRESHOLD`（那是计算器崩溃），也不满足 health_gate 的
normal→missing 回归（它从第一天起就 missing），只是安静地让健康分掉了几分。
所以这里换成「看数据本身停在哪天」：raw_data 里每条预期逐日更新的序列，
最后一天距今超过 `STALE_TRADING_DAYS` 个交易日就报出来，由 workflow 开单。

序列清单从 registry 的取数映射派生（新增数据源默认纳入巡检），
只有天然的月度/低频快照列在 `NON_DAILY_RAW_KEYS` 里排除。
"""

from __future__ import annotations

import argparse
import bisect
import logging
import sys

from fgi.collector.trading_calendar import TradingCalendar
from fgi.indicators.registry import INDEX_DAILY_CHAINS, METHOD_RAW
from fgi.storage.database import Database

logger = logging.getLogger(__name__)

# 一周（7 个交易日）没有新数据就算停了：单日缺失是常态，两三天是上游延迟。
STALE_TRADING_DAYS = 7

# 上游本来就是月度/低频快照：落后几十天是正常的，不参与日频巡检。
NON_DAILY_RAW_KEYS = {
    "f1_market_cap",  # macro_china_stock_market_cap，月度
    "v1_pe_ttm",  # stock_index_pe_lg，月末 PE 锚点（日内由计算器插值）
    "v1_pb",  # 沪深300 PB，只由 scripts/backfill_pb_pe_percentile.py 一次性写入
}

EARLIEST_DATE = "2000-01-01"


def daily_series_raw_keys() -> list[str]:
    """预期逐日更新的上游序列（registry 派生，去掉月度快照）。"""
    keys: set[str] = set()
    for raw_keys, _fields in METHOD_RAW.values():
        keys.update(raw_keys)
    for raw_keys, _fields in INDEX_DAILY_CHAINS.values():
        keys.update(raw_keys)
    return sorted(keys - NON_DAILY_RAW_KEYS)


def stale_series(
    db: Database,
    target_date: str,
    trading_days: list[str],
    threshold: int = STALE_TRADING_DAYS,
) -> list[dict]:
    """返回最后一天距 target_date 超过 threshold 个交易日的序列（按缺口降序）。

    trading_days 必须是升序的真实交易日历；序列在库里完全没有数据时跳过
    （那是「本来就缺」，由 missing / health_gate 负责，不是「源停了」）。
    """
    days_to_target = bisect.bisect_right(trading_days, target_date)
    if days_to_target == 0:
        return []

    stale: list[dict] = []
    for raw_key in daily_series_raw_keys():
        raw = db.get_raw_data(raw_key, EARLIEST_DATE, target_date)
        if raw.empty:
            continue
        last_date = str(raw["date"].max())
        # 严格晚于 last_date 的交易日数量：last 当天不算滞后。
        gap = days_to_target - bisect.bisect_right(trading_days, last_date)
        if gap > threshold:
            stale.append({"raw_key": raw_key, "last_date": last_date, "stale_trading_days": gap})
    return sorted(stale, key=lambda item: item["stale_trading_days"], reverse=True)


def _emit(line: str) -> None:
    """写一行到 stdout：workflow 用 ``>> $GITHUB_OUTPUT`` 读取，必须不带 logging 前缀。"""
    sys.stdout.write(line + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Report raw data series that stopped updating")
    parser.add_argument("--date", required=True, help="Target date (YYYY-MM-DD)")
    args = parser.parse_args()

    from fgi.config.settings import DB_PATH

    # 日历不可用时巡检只能放弃：这是提醒机制，不该反过来挡住主流程。
    trading_days = TradingCalendar().load()
    if trading_days is None:
        logger.warning("trading calendar unavailable, skipping freshness check")
        _emit("stale=false")
        return 0

    with Database(DB_PATH) as db:
        stale = stale_series(db, args.date, trading_days)

    for item in stale:
        logger.warning(
            "stale source: %s last=%s (%d trading days behind)",
            item["raw_key"],
            item["last_date"],
            item["stale_trading_days"],
        )
    _emit(f"stale={'true' if stale else 'false'}")
    _emit(f"stale_indicators={','.join(item['raw_key'] for item in stale)}")
    _emit(
        "stale_detail="
        + ",".join(
            f"{item['raw_key']}({item['last_date']},{item['stale_trading_days']}d)"
            for item in stale
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
