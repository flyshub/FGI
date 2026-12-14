import socket
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
from requests.exceptions import Timeout

from fgi.collector.base import DataSource, DataSourceResult, DataSourceStatus

# 默认 socket 超时（秒）。akshare 内部走 requests 不透传 timeout 时，
# socket.setdefaulttimeout 仍能兜底，避免单条 TCP 连接永久挂起。
DEFAULT_SOCKET_TIMEOUT = 30

# 防止在模块 import 时产生全局副作用：socket.setdefaulttimeout 改为
# 在 AKShareSource 首次实例化时设置（同一进程多次实例化只设一次）。
_SOCKET_TIMEOUT_APPLIED = False


def _retry(fn, retries=5, delay=3):
    """Retry with exponential backoff. socket.setdefaulttimeout bounds each call."""
    last_err = None
    for i in range(retries):
        try:
            return fn()
        except (ConnectionError, Timeout, ValueError, OSError) as e:
            last_err = e
            if i < retries - 1:
                time.sleep(delay * (2**i))
    assert last_err is not None
    raise last_err


# --- QVIX：上游日线聚合文件已停更，改从分钟文件取当日收盘 ---
# 只取 50ETF（V4 的历史口径就是它）；文件每天被覆盖，没有日期列。
QVIX_MINUTE_URL = "http://1.optbbs.com/d/csv/d/vix50.csv"
QVIX_SOURCE = "optbbs"
QVIX_MIN_ROWS = 100  # 一个交易日约 240 个分钟点，明显更少说明没更新完整
QVIX_CLOSE_BY = "14:57:00"  # 最后一条至少要落到尾盘
TZ = "Asia/Shanghai"


def _fetch_qvix_minute(url: str = QVIX_MINUTE_URL) -> pd.DataFrame:
    """抓分钟级 QVIX，返回当日有效点（列：time, qvix）。

    文件形如 ``Time,QVIX,Pre,max,min``，尾部还有若干只有时间、没有数值的模板行，
    所以「最后一行」不等于「最后一个报价」——先丢掉空值再取末尾。
    """
    df = pd.read_csv(url, encoding="utf-8-sig")
    df.columns = [c.strip() for c in df.columns]
    df = df[["Time", "QVIX"]].copy()
    df.columns = ["time", "qvix"]
    df["time"] = df["time"].astype(str).str.strip().str.zfill(8)
    df["qvix"] = pd.to_numeric(df["qvix"], errors="coerce")
    return df.dropna(subset=["qvix"]).reset_index(drop=True)


class AKShareSource(DataSource):
    def __init__(self, cache_ttl: float = 6 * 3600, cache_max: int = 500):
        global _SOCKET_TIMEOUT_APPLIED
        if not _SOCKET_TIMEOUT_APPLIED:
            # 给 requests/socket 设全局默认超时，避免单条 TCP 连接永久挂起。
            # 放在 __init__ 而非模块顶层，避免 import 时的全局副作用。
            socket.setdefaulttimeout(DEFAULT_SOCKET_TIMEOUT)
            _SOCKET_TIMEOUT_APPLIED = True
        self._client = None
        self._cache = {}
        self._cache_ttl = cache_ttl
        self._cache_max = cache_max

    def _get_client(self):
        if self._client is None:
            import akshare as ak

            self._client = ak
        return self._client

    def _cached(self, key, fn):
        """实例级缓存：TTL 过期、条数上限（超了清最旧）、失败/空结果不缓存。"""
        now = time.time()
        entry = self._cache.get(key)
        if entry is not None and now - entry[0] < self._cache_ttl:
            return entry[1]
        result = fn()
        if result is None:
            return None
        if isinstance(result, pd.DataFrame | list | dict) and len(result) == 0:
            return result
        self._cache[key] = (now, result)
        if len(self._cache) > self._cache_max:
            oldest = min(self._cache, key=lambda k: self._cache[k][0])
            del self._cache[oldest]
        return result

    def fetch_daily(self, symbol: str, start_date: str, end_date: str) -> DataSourceResult:
        try:
            ak = self._get_client()
            full_symbol = f"sh{symbol}" if symbol.startswith("6") else f"sz{symbol}"
            df = self._cached(
                ("index", full_symbol),
                lambda: _retry(lambda: ak.stock_zh_index_daily(symbol=full_symbol)),
            )
            if df is None or df.empty:
                return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", "No data")
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            mask = (df["date"] >= start_date) & (df["date"] <= end_date)
            df = df.loc[mask].copy()
            return DataSourceResult(df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_index_daily(self, symbol: str, start_date: str, end_date: str) -> DataSourceResult:
        try:
            ak = self._get_client()
            df = self._cached(
                ("index", symbol), lambda: _retry(lambda: ak.stock_zh_index_daily(symbol=symbol))
            )
            if df is None or df.empty:
                return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", "No data")
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            mask = (df["date"] >= start_date) & (df["date"] <= end_date)
            df = df.loc[mask].copy()
            return DataSourceResult(df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_margin_data(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch 融资融券余额 via Eastmoney (沪+深合计), 比 SSE API 更稳定."""
        try:
            ak = self._get_client()
            # 东财 API 返回全量历史，_cached 节省重复请求。
            # 融资余额单位：亿元（与 market_cap 一致）。
            df = self._cached(
                ("margin_em",), lambda: _retry(lambda: ak.stock_margin_account_info())
            )
            if df is None or df.empty:
                return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", "No data")
            df = df.rename(columns={"日期": "date"})
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            # 东财融资余额单位已是亿元；但原 SSE 返回元，历史代码 /1e8。
            # 这里将东财的亿元值转换为 SSE 等效的"元"表示以保持 F1 公式兼容。
            df["融资余额"] = pd.to_numeric(df["融资余额"], errors="coerce") * 1e8
            mask = (df["date"] >= start_date) & (df["date"] <= end_date)
            df = df.loc[mask].copy()
            if df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No data in range"
                )
            return DataSourceResult(df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_northbound_data(self, start_date: str, end_date: str) -> DataSourceResult:
        try:
            ak = self._get_client()
            frames = []
            for symbol in ["沪股通", "深股通"]:
                try:
                    sub = _retry(lambda s=symbol: ak.stock_hsgt_hist_em(symbol=s))
                    if sub is not None and not sub.empty:
                        sub = sub.rename(columns={"日期": "date", "当日成交净买额": "net_buy"})
                        sub["date"] = pd.to_datetime(sub["date"]).dt.strftime("%Y-%m-%d")
                        sub["channel"] = symbol
                        frames.append(sub)
                except Exception:
                    continue

            if not frames:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No data for any channel"
                )

            df = pd.concat(frames, ignore_index=True)
            df["net_buy"] = pd.to_numeric(df["net_buy"], errors="coerce")
            daily = df.groupby("date", as_index=False)["net_buy"].sum(min_count=1)
            mask = (daily["date"] >= start_date) & (daily["date"] <= end_date)
            daily = daily.loc[mask].copy()
            daily = daily.dropna(subset=["net_buy"])
            if daily.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No data in date range"
                )
            return DataSourceResult(daily, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_zt_pool(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch 涨停板池. Iterates each date in range (API only supports single date)."""
        try:
            ak = self._get_client()
            dates = pd.date_range(start=start_date, end=end_date, freq="B")
            frames = []
            for d in dates:
                ds = d.strftime("%Y%m%d")
                df = self._cached(
                    ("zt", ds), lambda ds=ds: _retry(lambda ds=ds: ak.stock_zt_pool_em(date=ds))
                )
                if df is not None and not df.empty:
                    df = df.rename(columns={"代码": "symbol", "名称": "name"})
                    df["date"] = d.strftime("%Y-%m-%d")
                    frames.append(df)
            if not frames:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No data for any date"
                )
            result = pd.concat(frames, ignore_index=True)
            return DataSourceResult(result, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_market_overview(self, start_date: str, end_date: str) -> DataSourceResult:
        try:
            import levistock as lk

            dates = pd.date_range(start=start_date, end=end_date, freq="B")
            frames = []
            for d in dates:
                ds = d.strftime("%Y-%m-%d")
                data = self._cached(
                    ("kph", ds),
                    lambda ds=ds: _retry(
                        lambda ds=ds: lk.market_emotion_kph(date=ds), retries=2, delay=2
                    ),
                )
                if data and "rise_num" in data and "fall_num" in data:
                    frames.append(
                        {
                            "date": ds,
                            "bullish_count": int(data["rise_num"]),
                            "bearish_count": int(data["fall_num"]),
                        }
                    )
            if not frames:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No data for any date"
                )
            result_df = pd.DataFrame(frames)
            return DataSourceResult(result_df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_cyb_daily(self, start_date: str, end_date: str) -> DataSourceResult:
        """创业板指成交量（股）。新浪 stock_zh_index_daily 稳定可用；
        东财 index_zh_a_hist 自 2026-07 起对指数行情接口全面反爬，不可用。"""
        try:
            ak = self._get_client()
            df = self._cached(
                ("cyb",), lambda: _retry(lambda: ak.stock_zh_index_daily(symbol="sz399006"))
            )
            if df is None or df.empty:
                return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", "No data")
            df = df.copy()
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            df["volume"] = pd.to_numeric(df["volume"], errors="coerce")
            df = df.dropna(subset=["volume"])
            df = df[df["volume"] > 0]
            mask = (df["date"] >= start_date) & (df["date"] <= end_date)
            result_df = df.loc[mask, ["date", "volume"]].copy()
            if result_df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No data in range"
                )
            return DataSourceResult(result_df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_sentiment_data(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch 市场情绪数据 (涨跌家数) using levistock."""
        try:
            import levistock as lk

            data = lk.market_emotion_cls()
            if not data or "up_down_dis" not in data:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No sentiment data"
                )

            up_down = data["up_down_dis"]
            result_df = pd.DataFrame(
                [
                    {
                        "date": pd.Timestamp.now().strftime("%Y-%m-%d"),
                        "rise_num": int(up_down.get("rise_num", 0)),
                        "fall_num": int(up_down.get("fall_num", 0)),
                        "flat_num": int(up_down.get("flat_num", 0)),
                        "up_num": int(up_down.get("up_num", 0)),
                        "down_num": int(up_down.get("down_num", 0)),
                    }
                ]
            )
            return DataSourceResult(result_df, DataSourceStatus.HEALTHY, "levistock")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "levistock", str(e))

    def fetch_option_volume(self, start_date: str, end_date: str) -> DataSourceResult:
        try:
            ak = self._get_client()
            effective_start = max(
                pd.Timestamp(start_date), pd.Timestamp(end_date) - pd.Timedelta(days=500)
            )
            dates = pd.date_range(start=effective_start, end=end_date, freq="B")
            frames = []
            for d in dates:
                ds = d.strftime("%Y%m%d")
                df = self._cached(
                    ("opt", ds),
                    lambda ds=ds: _retry(
                        lambda ds=ds: ak.option_daily_stats_sse(date=ds), retries=2, delay=2
                    ),
                )
                if df is not None and not df.empty:
                    row = df[df["合约标的代码"] == "510050"]
                    if not row.empty:
                        frames.append(
                            {
                                "date": d.strftime("%Y-%m-%d"),
                                "call_volume": float(row["认购成交量"].iloc[0]),
                                "put_volume": float(row["认沽成交量"].iloc[0]),
                            }
                        )
            if not frames:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No option data for any date"
                )
            result_df = pd.DataFrame(frames)
            return DataSourceResult(result_df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_pe_data(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch 沪深300 PE-TTM (daily interpolated from monthly source).

        The upstream ``stock_index_pe_lg`` returns month-end data (~66 points / 5
        years).  ``rolling_percentile`` requires ≥ 252 data points, so raw monthly
        data produces NaN percentiles.  This method interpolates daily PE values:

            daily_pe = month_end_pe × (daily_index_close / month_end_index_close)

        using daily 沪深300 close prices from ``stock_zh_index_daily``.

        If the index data is unavailable, falls back to the original monthly data.
        """
        try:
            ak = self._get_client()
            df_full = self._cached(
                ("pe", "沪深300"), lambda: _retry(lambda: ak.stock_index_pe_lg(symbol="沪深300"))
            )
            if df_full is None or df_full.empty:
                return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", "No PE data")
            df_full = df_full.rename(columns={"日期": "date"})
            df_full["date"] = pd.to_datetime(df_full["date"]).dt.strftime("%Y-%m-%d")

            # Filter output range
            mask = (df_full["date"] >= start_date) & (df_full["date"] <= end_date)
            df = df_full.loc[mask].copy()
            if df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No PE data in range"
                )

            # --- Daily interpolation via 沪深300 index close ---
            # Fetch PE + index data with 60-day lookback so merge_asof has a
            # prior month-end anchor for dates before the first in-range PE record.
            from datetime import datetime, timedelta

            lookback_date = (
                datetime.strptime(start_date, "%Y-%m-%d") - timedelta(days=60)
            ).strftime("%Y-%m-%d")
            pe_lookback = df_full[
                (df_full["date"] >= lookback_date) & (df_full["date"] <= end_date)
            ].copy()

            # Index data also needs lookback for month-end close alignment
            idx_result = self.fetch_index_daily("sh000300", lookback_date, end_date)
            if (
                idx_result.status == DataSourceStatus.HEALTHY
                and idx_result.data is not None
                and not idx_result.data.empty
            ):
                idx_df = idx_result.data[["date", "close"]].rename(columns={"close": "index_close"})
                # Build month-end lookup: date → (pe_value, index_close at month-end)
                me = pe_lookback[["date", "滚动市盈率"]].copy()
                me = me.rename(columns={"滚动市盈率": "me_pe"})
                me = pd.merge(me, idx_df, on="date", how="left")
                me["index_close"] = me["index_close"].ffill()
                me = me.dropna(subset=["index_close"])

                if not me.empty:
                    daily = idx_df.copy()
                    daily["_dt"] = pd.to_datetime(daily["date"])
                    me["_dt"] = pd.to_datetime(me["date"])
                    merged = pd.merge_asof(
                        daily.sort_values("_dt"),
                        me[["_dt", "me_pe", "index_close"]].rename(
                            columns={"index_close": "me_index_close"}
                        ),
                        on="_dt",
                        direction="backward",
                    )
                    valid = merged["me_pe"].notna() & merged["me_index_close"].notna()
                    merged.loc[valid, "滚动市盈率"] = (
                        merged.loc[valid, "me_pe"]
                        * merged.loc[valid, "index_close"]
                        / merged.loc[valid, "me_index_close"]
                    )
                    daily_pe = merged[["date", "滚动市盈率"]].copy()
                    daily_pe["滚动市盈率"] = pd.to_numeric(daily_pe["滚动市盈率"], errors="coerce")
                    daily_pe = daily_pe.dropna(subset=["滚动市盈率"])
                    # Filter to requested date range
                    daily_pe = daily_pe[
                        (daily_pe["date"] >= start_date) & (daily_pe["date"] <= end_date)
                    ]
                    if not daily_pe.empty:
                        return DataSourceResult(daily_pe, DataSourceStatus.HEALTHY, "akshare")

            # Fallback: return original monthly data
            return DataSourceResult(df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_pb_data(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch 沪深300 PB (price-to-book) history via stock_index_pb_lg."""
        try:
            ak = self._get_client()
            df = self._cached(
                ("pb", "沪深300"), lambda: _retry(lambda: ak.stock_index_pb_lg(symbol="沪深300"))
            )
            if df is None or df.empty:
                return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", "No PB data")
            df = df.rename(columns={"日期": "date"})
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            mask = (df["date"] >= start_date) & (df["date"] <= end_date)
            df = df.loc[mask].copy()
            if df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No PB data in range"
                )
            return DataSourceResult(df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def health_check(self) -> DataSourceStatus:
        try:
            ak = self._get_client()
            _retry(lambda: ak.stock_zh_index_daily(symbol="sh000001"))
            return DataSourceStatus.HEALTHY
        except Exception:
            return DataSourceStatus.FAILED

    def fetch_fund_position(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch 基金股票仓位 (weekly data, forward-filled to daily)."""
        try:
            ak = self._get_client()
            df = self._cached(
                ("fund_position",), lambda: _retry(lambda: ak.fund_stock_position_lg())
            )
            if df is None or df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No fund position data"
                )
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            mask = (df["date"] >= start_date) & (df["date"] <= end_date)
            df = df.loc[mask].copy()
            if df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No fund position data in range"
                )
            return DataSourceResult(df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_industry_fund_flow(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch 主力净流入历史 (daily, 120 天历史, via stock_market_fund_flow).

        单位：元（正值=主力净流入，负值=主力净流出）。
        """
        try:
            ak = self._get_client()
            df = _retry(lambda: ak.stock_market_fund_flow())
            if df is None or df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No industry fund flow data"
                )
            result_df = pd.DataFrame(
                {
                    "date": df["日期"].astype(str),
                    "net_flow": pd.to_numeric(df["主力净流入-净额"], errors="coerce"),
                }
            )
            result_df = result_df.dropna(subset=["net_flow"])
            mask = (result_df["date"] >= start_date) & (result_df["date"] <= end_date)
            result_df = result_df.loc[mask].copy().reset_index(drop=True)
            return DataSourceResult(result_df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_market_cap(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch 全A总市值 (沪+深合计, monthly, from macro_china_stock_market_cap)."""
        try:
            ak = self._get_client()
            df = self._cached(
                ("market_cap",), lambda: _retry(lambda: ak.macro_china_stock_market_cap())
            )
            if df is None or df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No market cap data"
                )
            df["date"] = (
                df["数据日期"]
                .str.extract(r"(\d{4})年(\d{2})月份")
                .apply(lambda x: f"{x[0]}-{x[1]}-01", axis=1)
            )
            # 沪+深合计总市值（亿元），与 F1 numerator 沪深合计融资余额口径一致
            sh = pd.to_numeric(df["市价总值-上海"], errors="coerce").fillna(0)
            sz = pd.to_numeric(df["市价总值-深圳"], errors="coerce").fillna(0)
            df["market_cap"] = sh + sz
            result_df = df[["date", "market_cap"]].dropna(subset=["market_cap"]).copy()
            mask = (result_df["date"] >= start_date) & (result_df["date"] <= end_date)
            result_df = result_df.loc[mask].copy()
            if result_df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No market cap data in range"
                )
            return DataSourceResult(result_df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_qvix(self, start_date: str, end_date: str) -> DataSourceResult:
        """50ETF 期权隐含波动率指数 QVIX 当日收盘。

        上游日线文件 ``d/csv/d/k.csv`` 自 2026-11-19 起停更（末日整行空白、部分口径列
        坏成 Excel 错误值），akshare 的十个 ``index_option_*_qvix`` 因此全部冻在 11-18。
        同站的分钟文件 ``d/csv/d/vix50.csv`` 仍在更新，取当日最后一个非空 QVIX 作为收盘。

        该文件没有日期列、每个交易日被覆盖，所以只能服务「今天」：历史一律由库内
        ``v4_qvix`` 序列提供（否则回填会把今天的值写到旧日期上）。
        """
        try:
            today = datetime.now(ZoneInfo(TZ)).date().isoformat()
            if end_date != today:
                return DataSourceResult(
                    None,
                    DataSourceStatus.FAILED,
                    QVIX_SOURCE,
                    f"only today's close is available, asked for {end_date}",
                )
            df = self._cached(("qvix_minute",), lambda: _retry(lambda: _fetch_qvix_minute()))
            if df is None or df.empty:
                return DataSourceResult(None, DataSourceStatus.FAILED, QVIX_SOURCE, "No QVIX data")

            # 收盘哨兵：上游静默停更时文件仍可下载，只是停在旧数据上。
            # 当日有效点太少、或最后一条早于 14:57，都按失败处理——宁可 missing，
            # 也不要把「昨天的收盘」记成今天。
            if len(df) < QVIX_MIN_ROWS or df["time"].iloc[-1] < QVIX_CLOSE_BY:
                return DataSourceResult(
                    None,
                    DataSourceStatus.FAILED,
                    QVIX_SOURCE,
                    f"minute file looks stale ({len(df)} pts, last {df['time'].iloc[-1]})",
                )
            result_df = pd.DataFrame({"date": [end_date], "close": [float(df["qvix"].iloc[-1])]})
            return DataSourceResult(result_df, DataSourceStatus.HEALTHY, QVIX_SOURCE)
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, QVIX_SOURCE, str(e))

    def fetch_bond_yield(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch 中国10年期国债收益率 (daily, from bond_zh_us_rate)."""
        try:
            ak = self._get_client()
            df = self._cached(("bond_yield",), lambda: _retry(lambda: ak.bond_zh_us_rate()))
            if df is None or df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No bond yield data"
                )
            df["date"] = pd.to_datetime(df["日期"]).dt.strftime("%Y-%m-%d")
            df["yield_10y"] = pd.to_numeric(df["中国国债收益率10年"], errors="coerce")
            result_df = df[["date", "yield_10y"]].dropna(subset=["yield_10y"]).copy()
            mask = (result_df["date"] >= start_date) & (result_df["date"] <= end_date)
            result_df = result_df.loc[mask].copy()
            if result_df.empty:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "akshare", "No bond yield data in range"
                )
            return DataSourceResult(result_df, DataSourceStatus.HEALTHY, "akshare")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "akshare", str(e))

    def fetch_zt_daily_summary(self, start_date: str, end_date: str) -> DataSourceResult:
        """Fetch daily 涨停板 summary via levistock."""
        try:
            import time

            import levistock as lk

            dates = pd.date_range(start=start_date, end=end_date, freq="B")
            frames = []
            last_seal_fund = 0.0  # 跨日备用
            for i, d in enumerate(dates):
                ds = d.strftime("%Y-%m-%d")
                if i % 20 == 0 and i > 0:
                    time.sleep(0.5)
                try:
                    emotion = self._cached(
                        ("mph", ds), lambda ds=ds: lk.market_emotion_kph(date=ds)
                    )
                except Exception:
                    continue
                if not isinstance(emotion, dict):
                    continue
                zt_count = emotion.get("sjzt", emotion.get("zt", 0))
                zt_count = int(zt_count) if zt_count else 0

                # seal_fund 来自 limit_up_his_kph：当天 API 会拒绝（"日期必须小于今天"），
                # 回退到昨天（T+1 延迟）而非 0，避免情绪维度被错误压低。
                seal_fund = 0.0
                try:
                    limit_up_list = self._cached(
                        ("zs", ds), lambda ds=ds: lk.limit_up_his_kph(date=ds)
                    )
                except Exception:
                    limit_up_list = None
                if isinstance(limit_up_list, list):
                    seal_fund = sum(item.get("seal_money", 0) for item in limit_up_list)
                    last_seal_fund = seal_fund

                frames.append(
                    {
                        "date": ds,
                        "limit_up_count": int(zt_count),
                        "seal_fund_sum": float(seal_fund if seal_fund > 0 else last_seal_fund),
                    }
                )
            if not frames:
                return DataSourceResult(
                    None, DataSourceStatus.FAILED, "levistock", "No zt data for any date"
                )
            result_df = pd.DataFrame(frames)
            return DataSourceResult(result_df, DataSourceStatus.HEALTHY, "levistock")
        except Exception as e:
            return DataSourceResult(None, DataSourceStatus.FAILED, "levistock", str(e))
