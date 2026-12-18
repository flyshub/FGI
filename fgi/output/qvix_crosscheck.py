"""V4 的隐含波动率交叉校验：用上交所官方逐合约 IV 复刻 30 天 ATM 波动率与库内值比对。

2026-11-19 起 V4 主源就是这份上交所官方 IV（ADR-0006）；此前是论坛 QVIX。
这里每天独立重算一次 SSE 30 天 ATM IV，与当天库里落的值（切换前 ``v4_qvix``、
切换后 ``v4_iv``）比对，偏离超过阈值就开 issue——防的是落库值被冻结/写坏/取错日期。

只是提醒，不改任何数据（不写 raw_data、不参与打分、不拦写回）。
阈值依据：2026-08~11 共 70 个交易日实测 |SSE 复刻 − QVIX| 中位 0.76、p95 2.34、
最大 2.90，系统偏 −0.80（复刻法不做偏度加权），所以取 4.0 分：正常波动不会误报，
口径突变/值损坏/停更冻结才触发。

异常口径（失败必须可见，不变式 2）：
- 当天库里没有 QVIX → 跳过（mismatch=false + 日志记原因），不误报；
- 网络/HTTP/坏 JSON（requests.RequestException / ValueError）、SSE 没返回行、
  合约不足以算出 30 天 IV → 跳过并记日志，但输出 `sse_error=true`，
  workflow 会以独立标题开单提醒「交叉校验没能跑成」（不误报成偏离，也不静默）；
- 返回结构异常（缺字段、payload 不是预期 dict 等）不吞：异常向上抛，步骤失败，
  由 workflow 的 failure() 分支开单。
- workflow 里该步骤放在写回（web/DB/artifact 上传）之后：只提醒、不拦当天数据写入。
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable

import pandas as pd
import requests

from fgi.calculator.valuation.v4 import V4_CUTOVER_DATE
from fgi.collector.sse_source import fetch_sse_risk_indicator, sse_30d_iv
from fgi.config.settings import DB_PATH
from fgi.storage.database import Database

logger = logging.getLogger(__name__)

# |SSE 复刻 − QVIX| 超过这个分差才报（单位：IV 百分点）。
XCHECK_THRESHOLD = 4.0

QVIX_RAW_KEY = "v4_qvix"
V4_IV_RAW_KEY = "v4_iv"


def _skip(reason: str, *, sse_error: bool = True) -> dict:
    return {"checked": False, "mismatch": False, "sse_error": sse_error, "reason": reason}


def _stored_value(db: Database, target_date: str) -> float | None:
    raw_key = V4_IV_RAW_KEY if target_date >= V4_CUTOVER_DATE else QVIX_RAW_KEY
    raw = db.get_raw_data(raw_key, target_date, target_date)
    if raw.empty:
        return None
    values = pd.to_numeric(raw["value"], errors="coerce").dropna()
    return float(values.iloc[-1]) if not values.empty else None


def run_check(
    db: Database,
    target_date: str,
    *,
    fetch: Callable[[str], list[dict]] | None = None,
    threshold: float = XCHECK_THRESHOLD,
) -> dict:
    """当天库内 V4 隐含波动率（QVIX 或 v4_iv）与 SSE 官方 IV 复刻值比对。

    环境类故障（取数网络/JSON、无数据、无 QVIX）返回 checked=False、mismatch=False；
    结构异常不吞，向上抛（步骤应失败并开单）。
    """
    stored = _stored_value(db, target_date)
    if stored is None:
        return _skip("no v4 IV stored for date", sse_error=False)

    handler = fetch or fetch_sse_risk_indicator
    try:
        rows = handler(target_date)
    except (requests.RequestException, ValueError) as exc:
        # 仅限网络/HTTP/坏 JSON：校验只是提醒，连不上不应挡住主流程（日志会记 skipped）
        return _skip(f"sse unavailable: {exc}")

    if not rows:
        return _skip("sse returned no rows")

    # 故意不包 try：缺字段等结构异常是上游改契约或解析 bug，必须让步骤失败可见
    sse = sse_30d_iv(rows, target_date)
    if sse is None:
        return _skip("not enough sse contracts")

    diff = sse - stored
    return {
        "checked": True,
        "mismatch": abs(diff) > threshold,
        "stored": stored,
        "sse": sse,
        "diff": diff,
        "reason": "",
        "sse_error": False,
    }


def _emit(line: str) -> None:
    """写一行到 stdout：workflow 用 ``>> $GITHUB_OUTPUT`` 读取。"""
    sys.stdout.write(line + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cross-check stored V4 IV vs SSE official IV")
    parser.add_argument("--date", required=True, help="Target date (YYYY-MM-DD)")
    parser.add_argument("--db", default=str(DB_PATH))
    args = parser.parse_args(argv)

    with Database(args.db) as db:
        result = run_check(db, args.date)

    mismatch = bool(result["mismatch"])
    checked = bool(result["checked"])
    if not checked:
        logger.warning("V4 IV cross-check skipped on %s: %s", args.date, result["reason"])
    elif mismatch:
        logger.warning(
            "V4 IV cross-check mismatch on %s: stored=%.2f sse=%.2f diff=%+.2f",
            args.date,
            result["stored"],
            result["sse"],
            result["diff"],
        )
    else:
        logger.info(
            "V4 IV cross-check ok on %s: stored=%.2f sse=%.2f diff=%+.2f",
            args.date,
            result["stored"],
            result["sse"],
            result["diff"],
        )

    detail = (
        f"stored={result['stored']:.2f},sse={result['sse']:.2f},diff={result['diff']:+.2f}"
        if checked
        else f"skipped:{result['reason']}"
    )
    _emit(f"mismatch={'true' if mismatch else 'false'}")
    _emit(f"checked={'true' if checked else 'false'}")
    _emit(f"sse_error={'true' if result.get('sse_error') else 'false'}")
    _emit(f"crosscheck_detail={detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
