"""只重算指定区间的 V4 与受影响的 FGI/health（不碰其余指标值/状态）.

用法: python scripts/recompute_v4.py <start> <end> [--db PATH]

先确保 raw_data.v4_iv 已回填（scripts/backfill_v4_iv.py），再跑本脚本。
每个日期只替换 V4、FGI 系列、health 与 mad；其余 11 个指标保留原值，其他日期不动。
"""

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fgi.calculator.fgi import DIMENSION_WEIGHTS, FGICalculator
from fgi.calculator.valuation.v4 import V4Calculator
from fgi.collector.fallback import DataSourceManager
from fgi.common.utils import (
    adjust_fgi_with_mad_pct,
    apply_consistency_adjustment,
    calculate_fgi,
    extract_indicator_score,
    rolling_percentile,
)
from fgi.config.settings import DB_PATH
from fgi.storage.database import Database

INDICATORS = ("M1", "M2", "M3", "M4", "S2", "S3", "V1", "V2", "V4", "F1", "F2", "F3")


def _recompute_day(db: Database, calc: FGICalculator, v4: V4Calculator, date: str):
    v4_result = v4.run(date)
    if v4_result.get("status") != "normal":
        raise RuntimeError(f"V4 status={v4_result.get('status')} (raw_data.v4_iv missing?)")

    history = db.get_scores(date, date)
    if history.empty:
        raise RuntimeError("no existing score row")
    row = history.iloc[0]
    statuses = dict(db.get_indicator_status(date))
    results = {}
    for name in INDICATORS:
        score = row.get(name)
        score = None if pd.isna(score) else float(score)
        status = statuses.get(name.lower(), "normal" if score is not None else "missing")
        results[name] = {"score": score, "status": status}
    results["V4"] = v4_result

    calc._apply_forward_fill(results, date)
    dimension_scores = {
        dim: calc.calculate_dimension_score(results, dim) for dim in DIMENSION_WEIGHTS
    }
    raw_fgi = calculate_fgi(dimension_scores)
    all_scores = [
        float(score)
        for name in INDICATORS
        if (score := extract_indicator_score(results[name], name)) is not None
    ]
    _, mad = apply_consistency_adjustment(raw_fgi, all_scores)
    db.upsert_raw_data(date, "mad", float(mad))
    db.commit()

    fgi_final = raw_fgi
    if raw_fgi is not None:
        mad_history = db.get_raw_data("mad", "2015-01-01", date)
        if len(mad_history) > 252:
            mad_series = pd.Series(mad_history["value"].values, index=mad_history["date"])
            mad_pct = rolling_percentile(mad_series, window=1260).iloc[-1]
            if not pd.isna(mad_pct):
                fgi_final = adjust_fgi_with_mad_pct(raw_fgi, mad, float(mad_pct))

    health = calc.calculate_health(results, date)
    db.upsert_score(
        date,
        {
            "FGI_raw": raw_fgi,
            "FGI_final": fgi_final,
            "FGI_legacy": raw_fgi,
            "FGI_current": fgi_final,
            "health_score": health,
        },
    )
    db.commit()
    calc._status.flush(date)
    return raw_fgi, fgi_final, health


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start")
    parser.add_argument("end")
    parser.add_argument("--db", default=str(DB_PATH))
    args = parser.parse_args(argv)

    failed = 0
    with Database(args.db) as db:
        dates = db.get_scores(args.start, args.end)["date"].tolist()
        calc = FGICalculator(DataSourceManager(), db)
        v4 = V4Calculator(DataSourceManager(), db, calc._status)
        for date in dates:
            try:
                raw, final, health = _recompute_day(db, calc, v4, date)
                print(f"{date} FGI_raw={raw:.2f} FGI_final={final:.2f} health={health:.2f}")
            except Exception as exc:
                failed += 1
                print(f"{date} ERROR {type(exc).__name__}: {exc}")
    if failed:
        print(f"FAILED: {failed} date(s) not recomputed")
        return 1
    print(f"DONE: recomputed {len(dates)} date(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
