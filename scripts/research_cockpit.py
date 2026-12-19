"""Research-only exposure backtest for a personal investment cockpit.

Reads the FGI SQLite DB, builds monthly signals from the trailing score
columns, and applies each exposure rule to next month's SSE Composite close.
No network, no production tables, no orders.

Usage:
    python scripts/research_cockpit.py --db data/fgi.db
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

CASH_ANNUAL = 0.02
COST_PER_TURNOVER = 0.001
PERIODS = [
    ("2016-2021", "2016-01-01", "2021-12-31"),
    ("2022-2024", "2022-01-01", "2024-12-31"),
    ("2025-2026", "2025-01-01", "2026-12-31"),
    ("full", "2016-01-01", "2026-12-31"),
]


def load_inputs(db_path: Path):
    con = sqlite3.connect(db_path)
    try:
        scores = pd.read_sql_query("select * from scores_daily order by date", con)
        raw = pd.read_sql_query(
            "select date, value as close from raw_data where indicator='m3_close' order by date",
            con,
        )
    finally:
        con.close()
    scores["date"] = pd.to_datetime(scores["date"])
    raw["date"] = pd.to_datetime(raw["date"])
    px = raw.dropna().set_index("date")["close"].astype(float).sort_index()
    px = px[px > 0]
    ret = px.pct_change().fillna(0.0)
    return scores.set_index("date").sort_index(), px, ret


def monthly_signal(scores: pd.DataFrame, px: pd.Index) -> pd.DataFrame:
    """Month-end score known at close, applied to the following month."""
    monthly = scores.resample("ME").last().shift(1)
    monthly.index = monthly.index.to_period("M")
    idx_period = px.to_period("M")
    out = pd.DataFrame(index=px)
    for col in monthly.columns:
        mapped = pd.Series(idx_period.map(monthly[col]).values, index=px)
        out[col] = mapped.ffill()
    return out


def run_rule(px: pd.Series, ret: pd.Series, exposure: pd.Series, start: str, end: str):
    idx = px.loc[start:end].index
    e = exposure.reindex(idx).ffill().fillna(0.0).clip(0.0, 1.0)
    prev = e.shift(1).fillna(e.iloc[0])
    turnover = (e - prev).abs()
    cash = CASH_ANNUAL / 252
    port = e * ret.reindex(idx) + (1 - e) * cash - turnover * COST_PER_TURNOVER
    nav = (1 + port).cumprod()
    ann = nav.iloc[-1] ** (252 / len(port)) - 1 if len(port) else np.nan
    vol = port.std() * np.sqrt(252)
    sharpe = ((port - cash).mean() / port.std() * np.sqrt(252)) if port.std() else np.nan
    mdd = (nav / nav.cummax() - 1).min()
    return {
        "ann": ann,
        "vol": vol,
        "sharpe": sharpe,
        "mdd": mdd,
        "avg_exposure": e.mean(),
        "turnover": turnover.sum(),
        "final": nav.iloc[-1],
        "n": len(port),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="data/fgi.db")
    args = parser.parse_args(argv)
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"missing DB: {db_path}")
        return 1

    scores, px, ret = load_inputs(db_path)
    sig = monthly_signal(scores, px.index)
    fgi = sig["FGI_final"] / 100.0
    v1 = sig["V1"] / 100.0
    f1 = sig["F1"] / 100.0

    def clip_exp(x):
        return x.clip(0.2, 1.0)

    valfund = clip_exp(0.5 + 0.5 * (0.5 - v1) + 0.3 * (0.5 - f1))
    rules = {
        "cash": pd.Series(0.0, index=px.index),
        "equity_100": pd.Series(1.0, index=px.index),
        "fgi_below_30": (fgi < 0.30).astype(float),
        "val+fund": valfund,
        "val+fund_cap95": (valfund * 0.95).clip(0.2, 0.95),
    }

    for pname, start, end in PERIODS:
        print(f"\n== {pname} ==")
        print("rule                  ann%   vol%  sharpe   mdd%   avg%   turn")
        for name, exp in rules.items():
            r = run_rule(px, ret, exp, start, end)
            print(
                f"{name:20s} {r['ann'] * 100:6.2f} {r['vol'] * 100:6.1f} "
                f"{r['sharpe']:7.2f} {r['mdd'] * 100:6.1f} "
                f"{r['avg_exposure'] * 100:6.1f} {r['turnover']:6.2f}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
