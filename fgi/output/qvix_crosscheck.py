"""V4 的 QVIX 交叉校验：用上交所官方逐合约 IV 复刻 30 天 ATM 波动率与库内 QVIX 比对。

V4 的主序列 QVIX 来自期权论坛（optbbs）自算指数，方法未公开、没有第二方核对，
2026-11 它悄悄停更了三周才被发现（ADR-0006）。这里每天取上交所「期权风险指标」
（逐合约隐含波动率，2015-02-09 起免费公开）复刻一个 30 天 ATM 隐含波动率：
以 Δ≈0.5 的 call 行权价当 F，在 F 处对 call/put 的 IV 线性插值取均值，
再按剩余期限线性插到 30 天，与当天库里的 v4_qvix 比对。偏离超过阈值就开 issue。

只是提醒，不改任何数据（不写 raw_data、不参与打分）。
阈值依据：2026-08~11 共 70 个交易日实测 |SSE 复刻 − QVIX| 中位 0.76、p95 2.34、
最大 2.90，系统偏 −0.80（复刻法不做偏度加权），所以取 4.0 分：正常波动不会误报，
口径突变/值损坏/停更冻结才触发。SSE 接口不可用或当天库里没有 QVIX 时跳过，不误报。
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable
from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests

from fgi.config.settings import DB_PATH
from fgi.storage.database import Database

logger = logging.getLogger(__name__)

SSE_QUERY_URL = "http://query.sse.com.cn/commonQuery.do"
SSE_RISK_SQL_ID = "SSE_ZQPZ_YSP_GGQQZSXT_YSHQ_QQFXZB_DATE_L"
SSE_HEADERS = {"Referer": "http://www.sse.com.cn/", "User-Agent": "Mozilla/5.0"}
SSE_50ETF_PRODUCT = "510050"

# |SSE 复刻 − QVIX| 超过这个分差才报（单位：IV 百分点）。
XCHECK_THRESHOLD = 4.0

QVIX_RAW_KEY = "v4_qvix"


def monthly_expiry(yymm: str) -> date:
    """A 股期权到期日：到期月的第 4 个星期三。yymm 形如 '2612'。"""
    year, month = 2000 + int(yymm[:2]), int(yymm[2:])
    first = date(year, month, 1)
    wednesdays = [
        first + timedelta(days=i)
        for i in range(31)
        if (first + timedelta(days=i)).month == month and (first + timedelta(days=i)).weekday() == 2
    ]
    return wednesdays[3]


def _parse_contracts(rows: list[dict]) -> pd.DataFrame:
    """把 SSE 原始行解析成：prod / cp / ym / K，并带上 iv（%）与 delta。"""
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    parsed = (
        df["CONTRACT_ID"]
        .astype(str)
        .str.extract(r"^(?P<prod>\d{6})(?P<cp>[CP])(?P<ym>\d{4})[A-Z]?(?P<strike>\d+)$")
    )
    df = pd.concat([df.reset_index(drop=True), parsed.reset_index(drop=True)], axis=1)
    df["iv"] = pd.to_numeric(df["IMPLC_VOLATLTY"], errors="coerce") * 100
    df["delta"] = pd.to_numeric(df["DELTA_VALUE"], errors="coerce")
    df["K"] = pd.to_numeric(df["strike"], errors="coerce") / 1000
    return df


def sse_30d_iv(rows: list[dict], trade_date: str) -> float | None:
    """上交所官方逐合约 IV → 30 天 ATM 隐含波动率（百分点）。数据不足返回 None。"""
    df = _parse_contracts(rows)
    if df.empty:
        return None
    o = df[
        (df["prod"] == SSE_50ETF_PRODUCT) & (df["iv"] > 0) & df["delta"].notna() & df["K"].notna()
    ]
    calls = o[o["cp"] == "C"]
    if calls.empty:
        return None
    # F：Δ 最接近 0.5 的那个 call 行权价
    fwd = float(calls.loc[(calls["delta"] - 0.5).abs().idxmin(), "K"])
    day = date.fromisoformat(trade_date)

    per_expiry: dict[int, float] = {}
    for ym, group in o.groupby("ym"):
        t_days = (monthly_expiry(ym) - day).days
        if t_days < 5:
            continue
        c = group[group["cp"] == "C"].sort_values("K")
        p = group[group["cp"] == "P"].sort_values("K")
        if len(c) < 3 or len(p) < 3:
            continue
        atm = (np.interp(fwd, c["K"], c["iv"]) + np.interp(fwd, p["K"], p["iv"])) / 2
        per_expiry[t_days] = float(atm)

    if len(per_expiry) < 2:
        return None
    t1, t2 = sorted(per_expiry)[:2]
    w = (t2 - 30) / (t2 - t1) if t2 > 30 else 1.0
    return w * per_expiry[t1] + (1 - w) * per_expiry[t2]


def fetch_sse_risk_indicator(trade_date: str) -> list[dict]:
    """取某交易日上交所期权风险指标（逐合约 IV + Greeks）。网络错误向上抛，由调用方决定跳过。"""
    params = {
        "isPagination": "false",
        "sqlId": SSE_RISK_SQL_ID,
        "trade_date": trade_date.replace("-", ""),
        "contractSymbol": "",
    }
    response = requests.get(SSE_QUERY_URL, params=params, headers=SSE_HEADERS, timeout=20)
    response.raise_for_status()
    payload = response.json()
    return list(payload.get("result") or [])


def _stored_qvix(db: Database, target_date: str) -> float | None:
    raw = db.get_raw_data(QVIX_RAW_KEY, target_date, target_date)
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
    """当天库内 QVIX 与 SSE 官方 IV 复刻值比对。数据不全时 checked=False、绝不报错。"""
    qvix = _stored_qvix(db, target_date)
    if qvix is None:
        return {"checked": False, "mismatch": False, "reason": "no qvix stored for date"}

    handler = fetch or fetch_sse_risk_indicator
    try:
        rows = handler(target_date)
    except Exception as exc:  # 校验是提醒，连不上不应挡住主流程
        return {"checked": False, "mismatch": False, "reason": f"sse unavailable: {exc}"}

    if not rows:
        return {"checked": False, "mismatch": False, "reason": "sse returned no rows"}

    sse = sse_30d_iv(rows, target_date)
    if sse is None:
        return {"checked": False, "mismatch": False, "reason": "not enough sse contracts"}

    diff = sse - qvix
    return {
        "checked": True,
        "mismatch": abs(diff) > threshold,
        "qvix": qvix,
        "sse": sse,
        "diff": diff,
        "reason": "",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cross-check stored QVIX vs SSE official IV")
    parser.add_argument("--date", required=True, help="Target date (YYYY-MM-DD)")
    parser.add_argument("--db", default=str(DB_PATH))
    args = parser.parse_args(argv)

    with Database(args.db) as db:
        result = run_check(db, args.date)

    mismatch = bool(result["mismatch"])
    if mismatch:
        logger.warning(
            "QVIX cross-check mismatch on %s: qvix=%.2f sse=%.2f diff=%+.2f",
            args.date,
            result["qvix"],
            result["sse"],
            result["diff"],
        )
    detail = (
        f"qvix={result['qvix']:.2f},sse={result['sse']:.2f},diff={result['diff']:+.2f}"
        if result["checked"]
        else f"skipped:{result['reason']}"
    )
    sys.stdout.write(f"mismatch={'true' if mismatch else 'false'}\n")
    sys.stdout.write(f"crosscheck_detail={detail}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
