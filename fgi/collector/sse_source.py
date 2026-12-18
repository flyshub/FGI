"""上交所期权风险指标（逐合约隐含波动率）取数与 30 天 ATM IV 复刻。

数据来源：`query.sse.com.cn` 的 `SSE_ZQPZ_YSP_GGQQZSXT_YSHQ_QQFXZB_DATE_L`（期权风险指标，
免费、2015-02-09 起、每个交易日约 770 张 50ETF 合约，字段 IMPLC_VOLATLTY / DELTA_VALUE）。
V4 的主数据源（2026-11-19 起）与交叉校验（见 fgi/output/qvix_crosscheck.py）共用这份取数逻辑。

复刻方法（ADR-0006 决策 7）：
- 只取 50ETF（510050）且 IV>0 的合约；
- F = Δ 最接近 0.5 的 call 行权价；在该行权价处分别对 call、put 的 IV 线性插值取均值；
- 每个到期月按剩余期限（第 4 个星期三到期，<5 天丢弃）得到 ATM IV，取最近两档，
  按 `weight_near = (T2 - 30) / (T2 - T1)` 线性插到 30 天（30 天在区间外时即线性外推）。

异常口径：
- 网络/HTTP/JSON 故障（requests.RequestException / ValueError）在 ``SSESource.fetch_v4_iv``
  返回 FAILED，让 V4 按缺失处理（必要时 RV20 兜底），由 health gate/freshness 盯住；
- 返回结构不对（缺字段等）不吞，直接抛出——结构异常必须可见（不变式 2）。
"""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests

from fgi.collector.base import DataSource, DataSourceResult, DataSourceStatus

SSE_QUERY_URL = "https://query.sse.com.cn/commonQuery.do"
SSE_RISK_SQL_ID = "SSE_ZQPZ_YSP_GGQQZSXT_YSHQ_QQFXZB_DATE_L"
SSE_HEADERS = {"Referer": "https://www.sse.com.cn/", "User-Agent": "Mozilla/5.0"}
SSE_50ETF_PRODUCT = "510050"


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
    """把 SSE 原始行解析成：prod / cp / ym / K，并带上 iv（%）与 delta。缺字段直接抛错。"""
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    missing = {"CONTRACT_ID", "IMPLC_VOLATLTY", "DELTA_VALUE"} - set(df.columns)
    if missing:
        raise KeyError(f"SSE rows missing columns: {sorted(missing)}")
    if df["CONTRACT_ID"].isna().any():
        raise ValueError("SSE rows missing CONTRACT_ID value")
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
    contracts = df[
        (df["prod"] == SSE_50ETF_PRODUCT) & (df["iv"] > 0) & df["delta"].notna() & df["K"].notna()
    ]
    calls = contracts[contracts["cp"] == "C"]
    if calls.empty:
        return None
    # F：Δ 最接近 0.5 的那个 call 行权价
    fwd = float(calls.loc[(calls["delta"] - 0.5).abs().idxmin(), "K"])
    day = date.fromisoformat(trade_date)

    per_expiry: dict[int, float] = {}
    for ym, group in contracts.groupby("ym"):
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
    # 统一公式：30 天在两档之间是内插，否则线性外推（两档都 ≤30 天时也外推到 30 天）
    weight_near = (t2 - 30) / (t2 - t1)
    return weight_near * per_expiry[t1] + (1 - weight_near) * per_expiry[t2]


def fetch_sse_risk_indicator(trade_date: str) -> list[dict]:
    """取某交易日上交所期权风险指标（逐合约 IV + Greeks）。网络/JSON 错误向上抛，由调用方决定跳过。"""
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


class SSESource(DataSource):
    """上交所官方期权风险指标数据源：为 V4 提供 30 天 ATM 隐含波动率（按交易日查询）。"""

    def fetch_daily(self, symbol: str, start_date: str, end_date: str) -> DataSourceResult:
        return DataSourceResult(None, DataSourceStatus.FAILED, "sse", "not supported")

    def fetch_index_daily(self, symbol: str, start_date: str, end_date: str) -> DataSourceResult:
        return DataSourceResult(None, DataSourceStatus.FAILED, "sse", "not supported")

    def health_check(self) -> DataSourceStatus:
        return DataSourceStatus.HEALTHY

    def fetch_v4_iv(self, start_date: str, end_date: str) -> DataSourceResult:
        """按交易日取 50ETF 期权逐合约 IV，复刻 30 天 ATM 隐含波动率（只有单日）。"""
        if start_date != end_date:
            return DataSourceResult(
                None, DataSourceStatus.FAILED, "sse", "only single trade date supported"
            )
        try:
            rows = fetch_sse_risk_indicator(end_date)
        except (requests.RequestException, ValueError) as exc:
            return DataSourceResult(None, DataSourceStatus.FAILED, "sse", str(exc))
        if not rows:
            return DataSourceResult(
                None, DataSourceStatus.FAILED, "sse", f"no SSE rows for {end_date}"
            )
        iv = sse_30d_iv(rows, end_date)
        if iv is None:
            return DataSourceResult(
                None, DataSourceStatus.FAILED, "sse", f"not enough SSE contracts for {end_date}"
            )
        df = pd.DataFrame({"date": [end_date], "close": [float(iv)]})
        return DataSourceResult(df, DataSourceStatus.HEALTHY, "sse")
