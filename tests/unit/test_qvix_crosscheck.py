"""V4 隐含波动率交叉校验：用上交所官方逐合约 IV 复刻 30 天 ATM 波动率与库内值比对。"""

import logging
import tempfile
from pathlib import Path

import pytest
import requests

from fgi.collector import sse_source
from fgi.collector.base import DataSourceStatus
from fgi.collector.sse_source import SSESource
from fgi.output import qvix_crosscheck as qc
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


def _row(prod, cp, ym, strike, iv_pct, delta, adj=""):
    """构造一行上交所期权风险指标（IV 字段是小数，转成百分数要约 *100）。"""
    return {
        "CONTRACT_ID": f"{prod}{cp}{ym}{adj}{int(round(strike * 1000)):05d}",
        "IMPLC_VOLATLTY": str(iv_pct / 100),
        "DELTA_VALUE": str(delta),
    }


def _chain(ym, atm_call, atm_put):
    """三档行权价（2.9 / 3.0 / 3.1），F=3.0 处 call/put 均值 = (atm_call+atm_put)/2。"""
    rows = []
    for cp, iv, base_delta in (("C", atm_call, 0.5), ("P", atm_put, -0.5)):
        rows.append(_row("510050", cp, ym, 2.9, iv - 1, base_delta + (0.1 if cp == "C" else -0.1)))
        rows.append(_row("510050", cp, ym, 3.0, iv, base_delta))
        rows.append(_row("510050", cp, ym, 3.1, iv + 1, base_delta - (0.1 if cp == "C" else -0.1)))
    return rows


def _two_expiry_rows():
    return _chain("2612", 14.0, 16.0) + _chain("2701", 12.0, 14.0)


class TestSse30dIv:
    def test_query_url_is_https(self):
        assert sse_source.SSE_QUERY_URL.startswith("https://")

    def test_interpolates_30_day_between_two_expiries(self):
        # 2026-12-14：2612 到期 12-23（T=9），2701 到期 2027-01-27（T=44）→ w=(44-30)/(44-9)=0.4
        rows = _two_expiry_rows()
        # ATM(2612)=15, ATM(2701)=13 → 0.4*15 + 0.6*13 = 13.8
        assert sse_source.sse_30d_iv(rows, "2026-12-14") == pytest.approx(13.8)

    def test_extrapolates_when_nearest_expiry_beyond_30_days(self):
        # 2026-12-24：2701 T=34，2703 T=90 → w=(90-30)/(90-34)=60/56
        rows = _chain("2701", 14.0, 16.0) + _chain("2703", 12.0, 14.0)
        w = 60 / 56
        assert sse_source.sse_30d_iv(rows, "2026-12-24") == pytest.approx(w * 15 + (1 - w) * 13)

    def test_extrapolates_when_both_expiries_below_30_days(self, monkeypatch):
        # 人为布局：T1=10, T2=20（月频到期实际不会两档都 ≤30 天，但公式必须连续）
        # w=(20-30)/(20-10)=-1 → -1*15 + 2*13 = 11（旧实现会错取 T1 的 15）
        from datetime import date

        expiries = {"2612": date(2026, 12, 24), "2701": date(2027, 1, 3)}
        monkeypatch.setattr(sse_source, "monthly_expiry", lambda ym: expiries[ym])
        assert sse_source.sse_30d_iv(_two_expiry_rows(), "2026-12-14") == pytest.approx(11.0)

    def test_drops_non_50etf_and_invalid_iv(self):
        rows = _chain("2701", 14.0, 16.0) + _chain("2703", 12.0, 14.0)
        rows += _chain("2701", 99.0, 99.0)  # 其它产品的合约由 prod 过滤
        for r in rows[-6:]:
            r["CONTRACT_ID"] = "159901" + r["CONTRACT_ID"][6:]
        rows.append(_row("510050", "C", "2706", 3.0, 0.0, 0.5))  # IV=0 → 忽略
        # 2701 T=44 ATM=15，2703 T=100 ATM=13 → w=(100-30)/(100-44)=1.25 → 15.5
        assert sse_source.sse_30d_iv(rows, "2026-12-14") == pytest.approx(15.5)

    def test_single_expiry_returns_none(self):
        assert sse_source.sse_30d_iv(_chain("2701", 14.0, 16.0), "2026-12-14") is None

    def test_empty_or_no_50etf_returns_none(self):
        assert sse_source.sse_30d_iv([], "2026-12-14") is None
        rows = _chain("2701", 14.0, 16.0) + _chain("2703", 12.0, 14.0)
        for r in rows:
            r["CONTRACT_ID"] = "159901" + r["CONTRACT_ID"][6:]
        assert sse_source.sse_30d_iv(rows, "2026-12-14") is None

    def test_missing_field_raises_instead_of_hiding_schema_change(self):
        rows = _two_expiry_rows()
        for r in rows:
            del r["CONTRACT_ID"]
        with pytest.raises(KeyError):
            sse_source.sse_30d_iv(rows, "2026-12-14")

    def test_expiry_is_fourth_wednesday(self):
        from datetime import date

        assert sse_source.monthly_expiry("2612") == date(2026, 12, 23)
        assert sse_source.monthly_expiry("2701") == date(2027, 1, 27)
        assert sse_source.monthly_expiry("2703") == date(2027, 3, 24)


class TestSSESource:
    def test_fetch_v4_iv_returns_single_day_close(self, monkeypatch):
        monkeypatch.setattr(sse_source, "fetch_sse_risk_indicator", lambda d: _two_expiry_rows())
        result = SSESource().fetch_v4_iv("2026-12-14", "2026-12-14")
        assert result.status == DataSourceStatus.HEALTHY
        assert result.data is not None
        assert result.data.iloc[0]["date"] == "2026-12-14"
        assert result.data.iloc[0]["close"] == pytest.approx(13.8)

    def test_network_error_returns_failed(self, monkeypatch):
        def boom(d):
            raise requests.ConnectionError("down")

        monkeypatch.setattr(sse_source, "fetch_sse_risk_indicator", boom)
        result = SSESource().fetch_v4_iv("2026-12-14", "2026-12-14")
        assert result.status == DataSourceStatus.FAILED

    def test_schema_error_propagates(self, monkeypatch):
        rows = _two_expiry_rows()
        for r in rows:
            del r["CONTRACT_ID"]
        monkeypatch.setattr(sse_source, "fetch_sse_risk_indicator", lambda d: rows)
        with pytest.raises(KeyError):
            SSESource().fetch_v4_iv("2026-12-14", "2026-12-14")

    def test_multi_day_rejected(self):
        result = SSESource().fetch_v4_iv("2026-12-14", "2026-12-15")
        assert result.status == DataSourceStatus.FAILED


class TestRunCheck:
    def test_within_threshold_not_mismatch(self, db):
        db.upsert_raw_data("2026-12-14", "v4_iv", 14.75)
        db.commit()
        result = qc.run_check(db, "2026-12-14", fetch=lambda date: _two_expiry_rows())
        assert result["checked"] is True
        assert result["mismatch"] is False
        assert result["stored"] == pytest.approx(14.75)
        assert result["sse"] == pytest.approx(13.8)
        assert result["diff"] == pytest.approx(-0.95)

    def test_beyond_threshold_is_mismatch(self, db):
        db.upsert_raw_data("2026-12-14", "v4_iv", 9.0)
        db.commit()
        result = qc.run_check(db, "2026-12-14", fetch=lambda date: _two_expiry_rows())
        assert result["mismatch"] is True
        assert result["diff"] == pytest.approx(4.8)

    def test_exactly_threshold_not_mismatch(self, db):
        db.upsert_raw_data("2026-12-14", "v4_iv", 13.8 - qc.XCHECK_THRESHOLD)
        db.commit()
        result = qc.run_check(db, "2026-12-14", fetch=lambda date: _two_expiry_rows())
        assert result["mismatch"] is False

    def test_legacy_date_reads_qvix_key(self, db):
        db.upsert_raw_data("2026-11-18", "v4_qvix", 14.75)
        db.commit()
        result = qc.run_check(db, "2026-11-18", fetch=lambda date: _two_expiry_rows())
        assert result["checked"] is True
        assert result["stored"] == pytest.approx(14.75)

    def test_no_stored_qvix_skipped(self, db):
        result = qc.run_check(db, "2026-12-14", fetch=lambda date: _two_expiry_rows())
        assert result["checked"] is False
        assert result["mismatch"] is False
        assert result["sse_error"] is False
        assert "v4 IV" in result["reason"]

    @pytest.mark.parametrize(
        "exc",
        [
            requests.ConnectionError("sse unreachable"),
            requests.Timeout("slow"),
            ValueError("Expecting value: line 1 column 1"),
        ],
    )
    def test_environment_failure_skipped_not_mismatch(self, db, exc):
        db.upsert_raw_data("2026-12-14", "v4_iv", 14.75)
        db.commit()

        def boom(date):
            raise exc

        result = qc.run_check(db, "2026-12-14", fetch=boom)
        assert result["checked"] is False
        assert result["mismatch"] is False
        assert result["sse_error"] is True
        assert result["reason"].startswith("sse unavailable:")

    def test_empty_sse_rows_skipped(self, db):
        db.upsert_raw_data("2026-12-14", "v4_iv", 14.75)
        db.commit()
        result = qc.run_check(db, "2026-12-14", fetch=lambda date: [])
        assert result["checked"] is False
        assert result["sse_error"] is True
        assert "no rows" in result["reason"]

    def test_insufficient_contracts_skipped(self, db):
        db.upsert_raw_data("2026-12-14", "v4_iv", 14.75)
        db.commit()
        result = qc.run_check(db, "2026-12-14", fetch=lambda date: _chain("2701", 14.0, 16.0))
        assert result["checked"] is False
        assert result["sse_error"] is True
        assert "enough" in result["reason"]

    def test_schema_break_propagates_not_swallowed(self, db):
        # 缺字段是上游改契约或解析 bug：不能当作「跳过」吞掉
        db.upsert_raw_data("2026-12-14", "v4_iv", 14.75)
        db.commit()
        rows = _two_expiry_rows()
        for r in rows:
            del r["CONTRACT_ID"]
        with pytest.raises(KeyError):
            qc.run_check(db, "2026-12-14", fetch=lambda date: rows)


class TestMain:
    def test_emits_github_output_lines(self, db, monkeypatch, capsys):
        db.upsert_raw_data("2026-12-14", "v4_iv", 9.0)
        db.commit()
        monkeypatch.setattr(qc, "fetch_sse_risk_indicator", lambda date: _two_expiry_rows())
        rc = qc.main(["--date", "2026-12-14", "--db", str(db.path)])
        out = capsys.readouterr().out
        assert rc == 0
        assert "mismatch=true" in out
        assert "checked=true" in out
        assert "sse_error=false" in out
        assert "stored=9.00" in out and "sse=13.80" in out and "diff=+4.80" in out

    def test_skip_is_observable_in_output_and_log(self, db, monkeypatch, capsys, caplog):
        db.upsert_raw_data("2026-12-14", "v4_iv", 14.75)
        db.commit()
        monkeypatch.setattr(qc, "fetch_sse_risk_indicator", lambda date: [])
        with caplog.at_level(logging.WARNING, logger="fgi.output.qvix_crosscheck"):
            rc = qc.main(["--date", "2026-12-14", "--db", str(db.path)])
        out = capsys.readouterr().out
        assert rc == 0
        assert "mismatch=false" in out
        assert "checked=false" in out
        assert "sse_error=true" in out
        assert "crosscheck_detail=skipped:sse returned no rows" in out
        assert "skipped" in caplog.text
