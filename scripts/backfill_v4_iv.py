"""回填 V4 新主源 v4_iv（2026-11-19 起，上交所官方逐合约 IV 复刻 30 天 ATM）.

用法: python scripts/backfill_v4_iv.py [start] [end] [--db PATH]

只写 raw_data.v4_iv，不重算分数；随后用 `python scripts/recompute_v4.py <start> <end>`
只重算 V4 与受影响的 FGI/health（不要用 recompute_v2.py 重算全部指标）。
"""

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fgi.calculator.valuation.v4 import V4_CUTOVER_DATE
from fgi.collector.sse_source import fetch_sse_risk_indicator, sse_30d_iv
from fgi.config.settings import DB_PATH
from fgi.storage.database import Database


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", nargs="?", default=V4_CUTOVER_DATE)
    parser.add_argument("end", nargs="?", default=date.today().isoformat())
    parser.add_argument("--db", default=str(DB_PATH))
    args = parser.parse_args(argv)

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    written = 0
    errors = 0
    with Database(args.db) as db:
        day = start
        while day <= end:
            if day.weekday() < 5:
                iso = day.isoformat()
                try:
                    rows = fetch_sse_risk_indicator(iso)
                    iv = sse_30d_iv(rows, iso) if rows else None
                except Exception as exc:
                    print(f"{iso} ERROR {type(exc).__name__}: {exc}")
                    errors += 1
                    iv = None
                if iv is not None:
                    db.upsert_raw_data(iso, "v4_iv", float(iv))
                    db.commit()
                    written += 1
                    print(f"{iso} v4_iv={iv:.3f}")
            day += timedelta(days=1)
    print(f"DONE: wrote {written} rows to v4_iv, errors={errors}")
    if errors or written == 0:
        print("FAILED: backfill incomplete; fix errors and rerun")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
