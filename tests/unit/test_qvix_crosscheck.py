"""V4 QVIX 交叉校验：用上交所官方逐合约 IV 复刻 30 天 ATM 波动率与库内 QVIX 比对。"""

import tempfile
from pathlib import Path

import pytest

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


class TestSse30dIv:
    def test_interpolates_30_day_between_two_expiries(self):
        # 2026-12-14：2612 到期 12-23（T=9），2701 到期 2027-01-27（T=44）→ w=(44-30)/(44-9)=0.4
        rows = _chain("2612", 14.0, 16.0) + _chain("2701", 12.0, 14.0)
        # ATM(2612)=15, ATM(2701)=13 → 0.4*15 + 0.6*13 = 13.8
        assert qc.sse_30d_iv(rows, "2026-12-14") == pytest.approx(13.8)

    def test_extrapolates_when_nearest_expiry_beyond_30_days(self):
        # 2026-12-24：2701 T=34，2703 T=90 → w=(90-30)/(90-34)=60/56
        rows = _chain("2701", 14.0, 16.0) + _chain("2703", 12.0, 14.0)
        w = 60 / 56
        assert qc.sse_30d_iv(rows, "2026-12-24") == pytest.approx(w * 15 + (1 - w) * 13)

    def test_drops_non_50etf_and_invalid_iv(self):
        rows = _chain("2701", 14.0, 16.0) + _chain("2703", 12.0, 14.0)
        rows += _chain("2701", 99.0, 99.0)  # 其它产品的合约由 prod 过滤
        for r in rows[-6:]:
            r["CONTRACT_ID"] = "159901" + r["CONTRACT_ID"][6:]
        rows.append(_row("510050", "C", "2706", 3.0, 0.0, 0.5))  # IV=0 → 忽略
        # 2701 T=44 ATM=15，2703 T=100 ATM=13 → w=(100-30)/(100-44)=1.25 → 15.5
        assert qc.sse_30d_iv(rows, "2026-12-14") == pytest.approx(15.5)

    def test_single_expiry_returns_none(self):
        assert qc.sse_30d_iv(_chain("2701", 14.0, 16.0), "2026-12-14") is None

    def test_empty_or_no_50etf_returns_none(self):
        assert qc.sse_30d_iv([], "2026-12-14") is None
        rows = _chain("2701", 14.0, 16.0) + _chain("2703", 12.0, 14.0)
        for r in rows:
            r["CONTRACT_ID"] = "159901" + r["CONTRACT_ID"][6:]
        assert qc.sse_30d_iv(rows, "2026-12-14") is None

    def test_expiry_is_fourth_wednesday(self):
        from datetime import date

        assert qc.monthly_expiry("2612") == date(2026, 12, 23)
        assert qc.monthly_expiry("2701") == date(2027, 1, 27)
        assert qc.monthly_expiry("2703") == date(2027, 3, 24)


class TestRunCheck:
    def test_within_threshold_not_mismatch(self, db):
        db.upsert_raw_data("2026-12-14", "v4_qvix", 14.75)
        db.commit()
        result = qc.run_check(
            db,
            "2026-12-14",
            fetch=lambda date: _chain("2612", 14.0, 16.0) + _chain("2701", 12.0, 14.0),
        )
        assert result["checked"] is True
        assert result["mismatch"] is False
        assert result["qvix"] == pytest.approx(14.75)
        assert result["sse"] == pytest.approx(13.8)
        assert result["diff"] == pytest.approx(-0.95)

    def test_beyond_threshold_is_mismatch(self, db):
        db.upsert_raw_data("2026-12-14", "v4_qvix", 9.0)
        db.commit()
        result = qc.run_check(
            db,
            "2026-12-14",
            fetch=lambda date: _chain("2612", 14.0, 16.0) + _chain("2701", 12.0, 14.0),
        )
        assert result["mismatch"] is True
        assert result["diff"] == pytest.approx(4.8)

    def test_exactly_threshold_not_mismatch(self, db):
        db.upsert_raw_data("2026-12-14", "v4_qvix", 13.8 - qc.XCHECK_THRESHOLD)
        db.commit()
        result = qc.run_check(
            db,
            "2026-12-14",
            fetch=lambda date: _chain("2612", 14.0, 16.0) + _chain("2701", 12.0, 14.0),
        )
        assert result["mismatch"] is False

    def test_no_stored_qvix_skipped(self, db):
        result = qc.run_check(
            db,
            "2026-12-14",
            fetch=lambda date: _chain("2612", 14.0, 16.0) + _chain("2701", 12.0, 14.0),
        )
        assert result["checked"] is False
        assert result["mismatch"] is False
        assert "qvix" in result["reason"]

    def test_fetch_failure_skipped_not_mismatch(self, db):
        db.upsert_raw_data("2026-12-14", "v4_qvix", 14.75)
        db.commit()

        def boom(date):
            raise ConnectionError("sse unreachable")

        result = qc.run_check(db, "2026-12-14", fetch=boom)
        assert result["checked"] is False
        assert result["mismatch"] is False
        assert "unreachable" in result["reason"]


class TestMain:
    def test_emits_github_output_lines(self, db, monkeypatch, capsys):
        db.upsert_raw_data("2026-12-14", "v4_qvix", 9.0)
        db.commit()
        monkeypatch.setattr(
            qc,
            "fetch_sse_risk_indicator",
            lambda date: _chain("2612", 14.0, 16.0) + _chain("2701", 12.0, 14.0),
        )
        rc = qc.main(["--date", "2026-12-14", "--db", str(db.path)])
        out = capsys.readouterr().out
        assert rc == 0
        assert "mismatch=true" in out
        assert "qvix=9.00" in out and "sse=13.80" in out and "diff=+4.80" in out
