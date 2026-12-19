"""Pure rendering functions for FGI daily push notification.

No database access, no HTTP — pure data → Markdown/HTML transformation.
All data must be pre-fetched and passed in.
"""

from __future__ import annotations

import html
import re

from fgi.output.decision_matrix import QUADRANT_EMOJI, QUADRANT_TABLE


def _h(s: str | float | None) -> str:
    """Escape dynamic strings before inserting into HTML/Markdown output."""
    if s is None:
        return ""
    return html.escape(str(s))


# --- Static mapping data ---

INDICATOR_NAMES = {
    "M1": "涨停板家数",
    "M2": "散户意愿",
    "M3": "偏离60日均线",
    "M4": "创业板成交活跃度",
    "S2": "股吧热度",
    "S3": "涨停封单量",
    "V1": "沪深300风险溢价",
    "V2": "ΔERP Z-score",
    "V4": "期权隐含波动率",
    "F1": "融资余额占比",
    "F2": "基金股票仓位",
    "F3": "主力资金板块偏好",
}

DIMENSION_NAMES = {
    "momentum": "动量",
    "sentiment": "情绪",
    "valuation": "估值",
    "volatility": "波动率",
    "funding": "资金",
}

DIMENSION_INDICATORS = {
    "momentum": ["M1", "M2", "M3", "M4"],
    "sentiment": ["S2", "S3"],
    "valuation": ["V1", "V2"],
    "volatility": ["V4"],
    "funding": ["F1", "F2", "F3"],
}

_DIM_COLORS = {
    "momentum": "#E8F4FD",
    "sentiment": "#FDE8E8",
    "valuation": "#E8F5E9",
    "volatility": "#F3E8FD",
    "funding": "#FFF8E1",
}

STATUS_LABELS = {
    "normal": "",  # 不展示，默认就是好
    "degraded": "⚠️",  # 数据降级（2+天延迟）
    "missing": "❌",  # 数据缺失
}

FGI_LEVELS = [
    (20, "极度恐惧"),
    (40, "恐惧"),
    (60, "中性"),
    (80, "贪婪"),
]

_CHANGE_DEFS = {
    "涨停板家数": "当日沪深两市涨停个股数量的5年滚动百分位。读数高=打板情绪火热；读数低=市场冷清。",
    "散户意愿": "融资余额占流通市值比例的5年滚动百分位，反映散户杠杆入市意愿。读数高=散户看多；读数低=散户离场。",
    "偏离60日均线": "收盘价与60日均线偏离度的5年滚动百分位。读数高=正偏离(趋势过强)；读数低=负偏离(超跌)。",
    "创业板成交活跃度": "创业板成交量占全市场成交量的5年滚动百分位。读数高=资金集中于创业板；读数低=资金流出。",
    "股吧热度": "东方财富个股吧发帖量的5年滚动百分位。读数高=讨论活跃情绪高涨；读数低=市场关注度低。",
    "涨停封单量": "当日涨停个股封单总金额的5年滚动百分位。读数高=封板意愿强；读数低=封板资金弱。",
    "沪深300风险溢价": "沪深300市盈率倒数减10年期国债收益率(ERP)的5年滚动百分位反向得分。读数高=股票性价比强；读数低=债券相对有吸引力。",
    "ΔERP Z-score": "ERP的日度Z-score，衡量股债性价比偏离历史均值的标准差倍数。正值=股票性价比偏强；负值=债券偏强。",
    "期权隐含波动率": "50ETF期权隐含波动率的5年滚动百分位反向得分。高波动=恐慌；低波动=平静。",
    "融资余额占比": "融资余额占全市场流通市值的5年滚动百分位。读数高=杠杆资金看好后市；读数低=杠杆资金收缩。",
    "基金股票仓位": "公募基金股票仓位百分比的5年滚动百分位。读数高=机构看多；读数低=机构减仓。",
    "主力资金板块偏好": "主力资金在行业板块间净流入的集中度百分位。读数高=集中布局某板块；读数低=分散或整体流出。",
}

_SUBSTITUTE_DESC = {
    "F3": "用上证指数当日涨跌幅 × 成交量估算主力资金净流向，替代 AKShare stock_market_fund_flow 的真实资金流数据",
}

_INDICATOR_DIM = {}
for _dim, _inds in DIMENSION_INDICATORS.items():
    for _name in _inds:
        _INDICATOR_DIM[_name] = DIMENSION_NAMES[_dim]


# --- Pure rendering functions ---


def fgi_level(fgi: float) -> str:
    for threshold, label in FGI_LEVELS:
        if fgi < threshold:
            return label
    return "极度贪婪"


def score_bar(score: float, width: int = 8) -> str:
    """mini bar chart for score (0-100)."""
    score = max(0.0, min(100.0, score))
    filled = max(0, min(width, round(score / 100 * width)))
    return "█" * filled + "░" * (width - filled)


def data_cell(source_date: str, status: str) -> str:
    """Format data column with optional annotation for filled/proxied data."""
    if not source_date:
        return ""
    note = ""
    if status == "degraded":
        note = '<span style="color:#999;font-size:0.85em">（前向填充）</span>'
    elif status == "substituted":
        note = '<span style="color:#999;font-size:0.85em">（替代指标）</span>'
    return f"{_h(source_date)}{note}"


def fgi_trend(fgi: float, prev_scores: dict | None) -> str:
    prev_fgi = prev_scores.get("FGI_final") if prev_scores else None
    if prev_fgi is None:
        return ""
    delta = fgi - prev_fgi
    if abs(delta) < 0.5:
        return f"→ {prev_fgi:.1f} → {fgi:.1f}（持平）"
    arrow = "🔼" if delta > 0 else "🔽"
    return f"{arrow} {delta:+.1f}（昨日: {prev_fgi:.1f} · 今日: {fgi:.1f}）"


def fgi_header(
    fgi: float,
    health: float,
    date_str: str,
    indicator_results: dict | None = None,
    prev_scores: dict | None = None,
    hist_fgi_percentile: tuple[str, str] | None = None,
    movers: list | None = None,
) -> str:
    level = fgi_level(fgi)
    bar = score_bar(fgi, 20)
    pos, extreme_note = hist_fgi_percentile or ("暂无历史参考", "")
    trend = fgi_trend(fgi, prev_scores)

    issues = []
    if indicator_results:
        for name, r in indicator_results.items():
            st = r.get("status") if isinstance(r, dict) else None
            label = _h(INDICATOR_NAMES.get(name, name))
            if st == "degraded":
                issues.append(f"{label} 前向填充")
            elif st == "missing":
                issues.append(f"{label} 缺失")
            elif st == "substituted":
                issues.append(f"{label} 替代估算")

    from fgi.config.settings import HEALTHY_THRESHOLD

    health_label = f"**{health:.0f}** / 100"
    if issues:
        health_label += "（" + " · ".join(issues) + "）"
    if health < HEALTHY_THRESHOLD:
        health_label += " ⚠️ 数据质量异常，仅供参考"

    rows = [
        f"| 当前情绪 | **{level}** |",
    ]
    if trend:
        rows.append(f"| 趋势 | {trend} |")
    rows += [
        f"| 数据健康度 | {health_label} |",
        f"| 历史位置 | {_h(pos)} |",
    ]
    if extreme_note:
        rows.append(f"| 注意 | {_h(extreme_note)} |")

    return "\n".join(
        [
            f"## 📊 A股恐贪指数 · {_h(date_str)}",
            "",
            f"### FGI: {fgi:.1f}",
            "",
            f"`{bar} `",
            "",
            "| 项目 | 值 |",
            "|------|----|",
            *rows,
        ]
    )


def decision_matrix_section(dm: dict) -> str:
    """决策矩阵块：3×3 网格 + 软性建议。"""
    fgi = dm.get("fgi")
    sent = dm.get("sentiment_tier", "")
    val = dm.get("valuation_tier", "")
    val_pct = dm.get("valuation_pct")
    pe_pct = dm.get("pe_pct")
    pb_pct = dm.get("pb_pct")
    quadrant = dm.get("quadrant", "")
    advice = dm.get("advice", "")

    fgi_str = f"{fgi:.1f}" if fgi is not None else "—"
    val_pct_str = f"{val_pct * 100:.0f}%" if val_pct is not None else "—"
    pe_pct_str = f"{pe_pct * 100:.0f}%" if pe_pct is not None else "—"
    pb_pct_str = f"{pb_pct * 100:.0f}%" if pb_pct is not None else "—"

    emoji = QUADRANT_EMOJI.get(quadrant, "❓")

    # 3x3 矩阵，当前象限高亮
    def cell(s: str, v: str, hl: bool) -> str:
        bg = "#FFE082" if hl else "#Fff"
        s_str = f"<strong>{_h(s)}</strong>" if hl else _h(s)
        v_str = f"<strong>{_h(v)}</strong>" if hl else _h(v)
        return f'<td style="padding:6px 10px;border:1px solid #e0e0e0;background:{bg};text-align:center;color:#222">{s_str}<br><span style="font-size:0.85em;color:#444">{v_str}</span></td>'

    cur_sent = sent
    cur_val = val
    sents_raw = ["恐惧", "中性", "贪婪"]
    sents_display = ["恐惧(<35)", "中性(35-65)", "贪婪(>65)"]
    vals = ["低估", "合理", "高估"]
    html = [
        '<table style="width:100%">',
        '<tr style="background:#ececec"><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#222;font-weight:700">情绪＼估值<sup>沪深300</sup></th>'
        '<th style="padding:6px 10px;border:1px solid #e0e0e0;color:#222;font-weight:700">低估(&lt;25%)</th>'
        '<th style="padding:6px 10px;border:1px solid #e0e0e0;color:#222;font-weight:700">合理(25-75%)</th>'
        '<th style="padding:6px 10px;border:1px solid #e0e0e0;color:#222;font-weight:700">高估(&gt;75%)</th></tr>',
    ]
    for si, s in enumerate(sents_raw):
        cells = [
            f'<td style="padding:6px 10px;border:1px solid #e0e0e0;background:#ececec;font-weight:700;color:#222">{_h(sents_display[si])}</td>'
        ]
        for v in vals:
            q, _ = QUADRANT_TABLE.get((s, v), ("?", ""))
            cells.append(cell(q, "", s == cur_sent and v == cur_val))
        html.append("<tr>" + "".join(cells) + "</tr>")
    html.append("</table>")

    lines = [
        "### 🎯 情绪-估值决策矩阵",
        "",
        "\n".join(html),
        "",
        f"- 当前象限：{emoji} **{_h(quadrant)}**（情绪 {_h(sent)} · 估值 {_h(val)}）",
        f"- 情绪 FGI：{_h(fgi_str)}",
        f"- 估值分位（沪深300）：{_h(val_pct_str)}（PE {_h(pe_pct_str)} · PB {_h(pb_pct_str)}）",
        f"- 建议：{_h(advice)}",
        "",
        "<sub>※ 决策矩阵为情绪-估值辅助工具，软性建议不构成投资指令</sub>",
    ]
    return "\n".join(lines)


def build_fgi_markdown(
    fgi_raw: float,
    dimension_scores: dict,
    indicator_results: dict,
    health: float,
    date_str: str,
    prev_scores: dict | None = None,
    fgi_percentile_result: tuple[str, str] | None = None,
    movers: list | None = None,
    decision_matrix: dict | None = None,
    signal_card: str = "",
) -> str:
    """主渲染函数：接收预计算数据，返回完整 Markdown 内容。"""
    parts = [
        fgi_header(
            fgi_raw, health, date_str, indicator_results, prev_scores, fgi_percentile_result, movers
        ),
        "",
        "---",
        "",
    ]

    # --- 决策矩阵 ---
    if decision_matrix:
        parts.append(decision_matrix_section(decision_matrix))
        parts.append("")

    # --- 历史信号参考 ---
    if signal_card:
        parts.append(signal_card)

    parts.append("")
    parts.append("---")
    parts.append("")

    # --- 指标明细 (HTML table with colored rows) ---
    parts.append("### 🔍 各维度指标明细")
    parts.append("")

    html = [
        '<table style="width:100%">',
        '<tr style="background:#ececec"><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">维度</th><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">名称</th><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">得分</th><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">数据</th><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">状态</th></tr>',
    ]
    from fgi.common.utils import extract_indicator_score

    for dim in DIMENSION_INDICATORS:
        bg = f' style="background:{_DIM_COLORS[dim]}"'
        dim_label = DIMENSION_NAMES[dim]
        for i, name in enumerate(DIMENSION_INDICATORS[dim]):
            r = indicator_results.get(name, {})
            score = extract_indicator_score(r, name)
            s_str = f"{score:.0f}" if score is not None else '<span style="color:#999">—</span>'
            status = r.get("status", "?")
            src_date = r.get("source_date") or date_str
            tag = STATUS_LABELS.get(status, "")
            dim_cell = f"<b>{_h(dim_label)}</b>" if i == 0 else ""
            data_cell_val = data_cell(src_date, status)
            html.append(
                f'<tr{bg}><td style="padding:6px 10px;border:1px solid #e0e0e0;font-weight:700;color:#222">{dim_cell}</td><td style="padding:6px 10px;border:1px solid #e0e0e0;color:#333">{_h(INDICATOR_NAMES[name])}</td><td style="padding:6px 10px;border:1px solid #e0e0e0;text-align:center;font-weight:600;color:#222;white-space:nowrap">{s_str}</td><td style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-size:0.9em">{data_cell_val}</td><td style="padding:6px 10px;border:1px solid #e0e0e0;text-align:center">{tag}</td></tr>'
            )
    html.append("</table>")
    parts.append("\n".join(html))

    # --- 维度汇总 ---
    parts.append("")
    parts.append("### 📐 维度汇总")
    parts.append("")
    dhtml = [
        '<table style="width:100%">',
        '<tr style="background:#ececec"><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">维度</th><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">得分</th><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">权重</th></tr>',
    ]
    for dim in DIMENSION_INDICATORS:
        bg = f' style="background:{_DIM_COLORS[dim]}"'
        score = dimension_scores.get(dim)
        s_str = f"{score:.1f}" if score is not None else '<span style="color:#999">—</span>'
        dhtml.append(
            f'<tr{bg}><td style="padding:6px 10px;border:1px solid #e0e0e0;color:#333;font-weight:700">{_h(DIMENSION_NAMES[dim])}</td><td style="padding:6px 10px;border:1px solid #e0e0e0;text-align:center;font-weight:600;color:#222;white-space:nowrap">{s_str}</td><td style="padding:6px 10px;border:1px solid #e0e0e0;text-align:center;color:#333">20%</td></tr>'
        )
    dhtml.append("</table>")
    parts.append("\n".join(dhtml))

    # --- 极端信号 + 说明 ---
    extreme_high = []
    extreme_low = []
    for name, label in INDICATOR_NAMES.items():
        s = extract_indicator_score(indicator_results.get(name, {}), name)
        if s is not None:
            if s >= 85:
                extreme_high.append((name, label, s))
            elif s <= 15:
                extreme_low.append((name, label, s))

    if extreme_high or extreme_low:
        parts.append("")
        parts.append("### ⚡ 极端信号")
        parts.append("")
        if extreme_high:
            parts.append(
                "🔴 **极度贪婪（≥85）**: "
                + " · ".join(f"{_h(l)}（{s:.0f}）" for _, l, s in extreme_high)
            )
        if extreme_low:
            parts.append(
                "🟢 **极度恐惧（≤15）**: "
                + " · ".join(f"{_h(l)}（{s:.0f}）" for _, l, s in extreme_low)
            )
        parts.append("")
        parts.append(
            "**说明：** "
            + "；".join(
                [
                    "、".join(f"{_h(l)}" for _, l, _ in extreme_high)
                    + "高于 85 分阈值，属于"
                    + "、".join(sorted({_h(_INDICATOR_DIM[n]) for n, _, _ in extreme_high}))
                    + "历史高位区间"
                    if extreme_high
                    else "",
                    "、".join(f"{_h(l)}" for _, l, _ in extreme_low)
                    + "低于 15 分阈值，属于"
                    + "、".join(sorted({_h(_INDICATOR_DIM[n]) for n, _, _ in extreme_low}))
                    + "历史低位区间"
                    if extreme_low
                    else "",
                ]
            )
        )

    # --- 最大变动 ---
    if movers:
        parts.append("")
        parts.append("### 📈 最大变动")
        parts.append("")
        mhtml = [
            '<table style="width:100%">',
            '<tr style="background:#ececec"><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">指标</th><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">变动</th><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">昨日→今日</th><th style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-weight:700">口径</th></tr>',
        ]
        for diff, _name, label, delta, yesterday, today in movers:
            arrow = "🔼" if delta > 0 else "🔽"
            defn = _CHANGE_DEFS.get(label, "")
            mhtml.append(
                f'<tr style="background:#fff"><td style="padding:6px 10px;border:1px solid #e0e0e0;color:#333">{_h(label)}</td><td style="padding:6px 10px;border:1px solid #e0e0e0;text-align:center;color:#222;font-weight:600;white-space:nowrap">{arrow} {diff:.0f}</td><td style="padding:6px 10px;border:1px solid #e0e0e0;text-align:center;color:#333;white-space:nowrap">{yesterday:.0f}→{today:.0f}</td><td style="padding:6px 10px;border:1px solid #e0e0e0;color:#555;font-size:0.9em">{_h(defn)}</td></tr>'
            )
        mhtml.append("</table>")
        parts.append("\n".join(mhtml))

    # --- 当日总结 ---
    level = fgi_level(fgi_raw)
    pos_label, _ = fgi_percentile_result or ("暂无历史参考", "")

    dim_avgs = {}
    for dim in DIMENSION_INDICATORS:
        vals = [
            extract_indicator_score(indicator_results.get(n, {}), n)
            for n in DIMENSION_INDICATORS[dim]
        ]
        vals_clean = [v for v in vals if v is not None]
        dim_avgs[dim] = sum(vals_clean) / len(vals_clean) if vals_clean else None

    parts.append("")
    parts.append("### 📝 当日总结")
    parts.append("")
    dim_line = " · ".join(
        f"{_h(DIMENSION_NAMES[d])} {dim_avgs[d]:.0f}"
        for d in DIMENSION_INDICATORS
        if dim_avgs[d] is not None
    )
    parts.append(f"- FGI {fgi_raw:.1f}（{level}），{_h(pos_label)}")
    parts.append(f"- 维度：{dim_line}")

    if movers:
        mover_str = " · ".join(
            f"{_h(_name)} {'🔼' if d > 0 else '🔽'}{abs(d):.0f}" for _, _name, _, d, _, _ in movers
        )
        parts.append(f"- 最大变动：{mover_str}")

    parts.append(f"- 极端指标：🔴极度贪婪 {len(extreme_high)}个 · 🟢极度恐惧 {len(extreme_low)}个")

    degraded_inds = [(n, indicator_results.get(n, {})) for n in INDICATOR_NAMES]
    degraded = [
        (INDICATOR_NAMES[n], r.get("source_date", ""))
        for n, r in degraded_inds
        if r.get("status") == "degraded"
    ]
    if degraded:
        for name, sd in degraded:
            parts.append(f"- 前向填充：{_h(name)}（源数据至 {_h(sd)}）")

    substituted = [
        (INDICATOR_NAMES[n], n) for n, r in degraded_inds if r.get("status") == "substituted"
    ]
    if substituted:
        for name, code in substituted:
            desc = _SUBSTITUTE_DESC.get(code, "代理估算")
            parts.append(f"- 替代指标：{_h(name)}：{_h(desc)}")

    parts.append("")
    parts.append("---")
    parts.append("")
    parts.append(
        "📊 查看历史走势与详细图表：[https://flyshub.github.io/FGI/](https://flyshub.github.io/FGI/)"
    )

    return "\n".join(parts)


# --- HTML rendering (PushPlus mobile template) ---

_LEVEL_COLORS = {
    "极度恐惧": "#16a34a",
    "恐惧": "#22c55e",
    "中性": "#d97706",
    "贪婪": "#ef4444",
    "极度贪婪": "#dc2626",
}

_HTML_DIM_COLORS = {
    "momentum": "#2563eb",
    "sentiment": "#db2777",
    "valuation": "#16a34a",
    "volatility": "#7c3aed",
    "funding": "#d97706",
}

_HTML_DIM_TINTS = {
    "momentum": "#eff6ff",
    "sentiment": "#fdf2f8",
    "valuation": "#f0fdf4",
    "volatility": "#f5f3ff",
    "funding": "#fffbeb",
}


def _clamp(v: float | None) -> float:
    if v is None:
        return 0.0
    return max(0.0, min(100.0, float(v)))


def _pill(text: str, bg: str, fg: str) -> str:
    return (
        f'<span style="display:inline-block;padding:2px 7px;border-radius:999px;'
        f'background:{bg};color:{fg};font-size:10px;font-weight:600;white-space:nowrap">'
        f"{_h(text)}</span>"
    )


def _status_pill(status: str) -> str:
    if status == "degraded":
        label, color = "前向填充", "#9a3412"
    elif status == "missing":
        label, color = "缺失", "#991b1b"
    elif status == "substituted":
        label, color = "替代估算", "#5b21b6"
    else:
        label, color = "正常", "#166534"
    return f'<span style="font-size:10px;color:{color};white-space:nowrap;">{label}</span>'


def _section(title: str, body: str) -> str:
    return (
        '<div style="margin-top:12px;padding:14px;border-radius:14px;background:#ffffff;'
        'border:1px solid #e2e8f0;">'
        f'<div style="margin:0 0 10px;font-size:14px;font-weight:700;color:#0f172a;">{title}</div>'
        f"{body}</div>"
    )


def _signal_card_html(markdown_text: str) -> str:
    """把历史信号参考的轻量 Markdown 转成内联样式 HTML。"""
    if not markdown_text.strip():
        return ""

    def inline(s: str) -> str:
        return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)

    def table_cells(line: str) -> list[str]:
        return [c.strip() for c in line.strip().strip("|").split("|")]

    parts: list[str] = []
    table_rows: list[str] = []

    def flush_table() -> None:
        nonlocal table_rows
        if not table_rows:
            return
        rows = [c for c in table_rows if c]
        table_rows = []
        if not rows:
            return
        th = "".join(
            f'<th style="padding:5px 8px;border:1px solid #e2e8f0;background:#f8fafc;'
            f'color:#64748b;font-size:11px;font-weight:600;text-align:left;">{inline(c)}</th>'
            for c in table_cells(rows[0])
        )
        body_rows = []
        for r in rows[1:]:
            if re.fullmatch(r"\|?[\s:|-]+\|?", r):
                continue
            tds = "".join(
                f'<td style="padding:5px 8px;border:1px solid #e2e8f0;color:#334155;'
                f'font-size:11px;">{inline(c)}</td>'
                for c in table_cells(r)
            )
            body_rows.append(f"<tr>{tds}</tr>")
        parts.append(
            '<table width="100%" cellspacing="0" cellpadding="0" '
            'style="width:100%;border-collapse:collapse;margin:6px 0;">'
            f"<tr>{th}</tr>" + "".join(body_rows) + "</table>"
        )

    for raw in markdown_text.splitlines():
        line = raw.strip()
        if not line:
            flush_table()
            continue
        if line.startswith("|"):
            table_rows.append(line)
            continue
        flush_table()
        if line == "---":
            continue
        if line.startswith("### "):
            parts.append(
                f'<div style="font-size:13px;font-weight:700;color:#0f172a;margin:0 0 6px;">'
                f"{inline(line[4:])}</div>"
            )
        elif line.startswith("> "):
            parts.append(
                '<div style="margin:6px 0;padding:8px 10px;border-radius:8px;background:#fff7ed;'
                'border:1px solid #fed7aa;color:#9a3412;font-size:11px;line-height:1.5;">'
                f"{inline(line[2:])}</div>"
            )
        elif line.startswith("<sub>"):
            parts.append(
                f'<div style="margin:4px 0;color:#64748b;font-size:10px;line-height:1.5;">'
                f"{inline(line)}</div>"
            )
        else:
            parts.append(
                f'<div style="margin:4px 0;color:#334155;font-size:11px;line-height:1.55;">'
                f"{inline(line)}</div>"
            )
    flush_table()
    return (
        '<div style="margin-top:12px;padding:14px;border-radius:14px;background:#f8fafc;'
        'border:1px solid #e2e8f0;">' + "".join(parts) + "</div>"
    )


def build_fgi_html(
    fgi_raw: float,
    dimension_scores: dict,
    indicator_results: dict,
    health: float,
    date_str: str,
    prev_scores: dict | None = None,
    fgi_percentile_result: tuple[str, str] | None = None,
    movers: list | None = None,
    decision_matrix: dict | None = None,
    signal_card: str = "",
    stale_note: str = "",
    footer_ts: str = "",
) -> str:
    """移动端 PushPlus HTML 主模板：内联样式，不依赖外部 CSS。"""
    from fgi.common.utils import extract_indicator_score
    from fgi.config.settings import HEALTHY_THRESHOLD

    level = fgi_level(fgi_raw)
    level_color = _LEVEL_COLORS.get(level, "#64748b")
    trend = fgi_trend(fgi_raw, prev_scores) or "—"
    pos, extreme_note = fgi_percentile_result or ("暂无历史参考", "")

    issues = []
    for name, r in (indicator_results or {}).items():
        st = r.get("status") if isinstance(r, dict) else None
        label = INDICATOR_NAMES.get(name, name)
        if st == "degraded":
            issues.append(f"{label} 前向填充")
        elif st == "missing":
            issues.append(f"{label} 缺失")
        elif st == "substituted":
            issues.append(f"{label} 替代估算")

    health_color = "#22c55e" if health >= HEALTHY_THRESHOLD else "#f59e0b"
    health_text = f"{health:.0f} / 100"
    if issues:
        health_text += f"（{' · '.join(issues)}）"
    if health < HEALTHY_THRESHOLD:
        health_text += " · 数据质量异常"

    out: list[str] = []
    out.append(
        '<div style="margin:0;padding:0;background:#f1f5f9;color:#0f172a;width:100%;'
        "box-sizing:border-box;overflow-x:hidden;"
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC',"
        "'Microsoft YaHei',sans-serif;\">"
        '<div style="max-width:680px;width:100%;margin:0 auto;padding:12px;box-sizing:border-box;">'
    )
    if stale_note:
        out.append(
            '<div style="margin-bottom:10px;padding:10px 12px;border-radius:10px;'
            "background:#fff7ed;border:1px solid #fed7aa;color:#9a3412;font-size:12px;"
            'line-height:1.5;">⚠️ ' + _h(stale_note) + "</div>"
        )

    # Hero
    out.append(
        '<div style="padding:20px;border-radius:16px;background:#111c33;color:#ffffff;">'
        f'<div style="font-size:11px;color:#9fb0c9;letter-spacing:1px;">A股恐贪指数 · {_h(date_str)}</div>'
        '<div style="margin-top:10px;">'
        f'<span style="font-size:46px;font-weight:800;line-height:1;">{fgi_raw:.1f}</span>'
        f'<span style="display:inline-block;margin-left:10px;padding:4px 12px;border-radius:999px;'
        f"background:{level_color};color:#ffffff;font-size:12px;font-weight:700;"
        f'vertical-align:middle;">{_h(level)}</span></div>'
        '<div style="margin-top:16px;height:10px;border-radius:999px;background:#2b3a55;overflow:hidden;">'
        f'<div style="width:{_clamp(fgi_raw):.1f}%;height:10px;border-radius:999px;'
        f'background:{level_color};"></div></div>'
        '<table width="100%" cellspacing="0" cellpadding="0" style="width:100%;margin-top:4px;">'
        '<tr><td style="font-size:10px;color:#8ea0ba;">0 极度恐惧</td>'
        '<td align="center" style="font-size:10px;color:#8ea0ba;">50 中性</td>'
        '<td align="right" style="font-size:10px;color:#8ea0ba;">100 极度贪婪</td></tr></table>'
        '<table width="100%" cellspacing="0" cellpadding="0" '
        'style="width:100%;margin-top:14px;border-collapse:separate;border-spacing:0 8px;">'
        '<tr><td width="50%" style="padding-right:4px;vertical-align:top;">'
        '<div style="padding:9px 10px;border-radius:10px;background:rgba(255,255,255,0.08);">'
        '<div style="font-size:10px;color:#9fb0c9;">趋势</div>'
        f'<div style="margin-top:3px;font-size:12px;line-height:1.4;">{_h(trend)}</div></div></td>'
        '<td width="50%" style="padding-left:4px;vertical-align:top;">'
        '<div style="padding:9px 10px;border-radius:10px;background:rgba(255,255,255,0.08);">'
        '<div style="font-size:10px;color:#9fb0c9;">数据健康度</div>'
        f'<div style="margin-top:3px;font-size:12px;line-height:1.4;color:{health_color};">'
        f"{_h(health_text)}</div></div></td></tr>"
        '<tr><td colspan="2" style="padding:0;vertical-align:top;">'
        '<div style="padding:9px 10px;border-radius:10px;background:rgba(255,255,255,0.08);">'
        '<div style="font-size:10px;color:#9fb0c9;">历史位置</div>'
        f'<div style="margin-top:3px;font-size:12px;line-height:1.4;">{_h(pos)}</div>'
        + (
            f'<div style="margin-top:2px;font-size:11px;color:#fcd34d;">⚠️ {_h(extreme_note)}</div>'
            if extreme_note
            else ""
        )
        + "</div></td></tr></table></div>"
    )

    # Decision matrix
    if decision_matrix:
        dm = decision_matrix
        fgi_v = dm.get("fgi")
        sent = dm.get("sentiment_tier", "")
        val = dm.get("valuation_tier", "")
        val_pct = dm.get("valuation_pct")
        pe_pct = dm.get("pe_pct")
        pb_pct = dm.get("pb_pct")
        quadrant = dm.get("quadrant", "")
        advice = dm.get("advice", "")
        emoji = QUADRANT_EMOJI.get(quadrant, "❓")
        fgi_str = f"{fgi_v:.1f}" if fgi_v is not None else "—"
        val_pct_str = f"{val_pct * 100:.0f}%" if val_pct is not None else "—"
        pe_pct_str = f"{pe_pct * 100:.0f}%" if pe_pct is not None else "—"
        pb_pct_str = f"{pb_pct * 100:.0f}%" if pb_pct is not None else "—"
        sents_raw = ["恐惧", "中性", "贪婪"]
        sents_display = ["恐惧<br>&lt;35", "中性<br>35-65", "贪婪<br>&gt;65"]
        vals = ["低估", "合理", "高估"]
        vals_display = ["低估<br>&lt;25%", "合理<br>25-75%", "高估<br>&gt;75%"]
        matrix = [
            '<table width="100%" cellspacing="0" cellpadding="0" '
            'style="width:100%;border-collapse:collapse;font-size:10px;margin:0;">'
            '<tr><th style="padding:6px 4px;border:1px solid #e2e8f0;background:#f8fafc;'
            'color:#64748b;font-weight:600;text-align:center;">情绪＼估值<sup>沪深300</sup></th>'
        ]
        for v_disp in vals_display:
            matrix.append(
                '<th style="padding:6px 4px;border:1px solid #e2e8f0;background:#f8fafc;'
                f'color:#64748b;font-weight:600;text-align:center;">{v_disp}</th>'
            )
        matrix.append("</tr>")
        for si, s in enumerate(sents_raw):
            cells = [
                '<th style="padding:6px 4px;border:1px solid #e2e8f0;background:#f8fafc;'
                f'color:#64748b;font-weight:600;text-align:center;">{sents_display[si]}</th>'
            ]
            for v in vals:
                q, _ = QUADRANT_TABLE.get((s, v), ("?", ""))
                hl = s == sent and v == val
                bg = "#fef3c7" if hl else "#ffffff"
                border = "2px solid #d97706" if hl else "1px solid #e2e8f0"
                color = "#92400e" if hl else "#475569"
                weight = "700" if hl else "400"
                cells.append(
                    f'<td style="padding:8px 3px;border:{border};background:{bg};text-align:center;'
                    f'color:{color};font-weight:{weight};font-size:11px;">{q}</td>'
                )
            matrix.append("<tr>" + "".join(cells) + "</tr>")
        matrix.append("</table>")
        matrix.append(
            '<div style="margin-top:10px;padding:10px 12px;border-radius:10px;background:#f8fafc;'
            'border-left:3px solid #d97706;">'
            f'<div style="font-size:13px;font-weight:700;color:#0f172a;">当前象限：{emoji} {_h(quadrant)}</div>'
            f'<div style="margin-top:4px;font-size:11px;color:#475569;">'
            f"情绪 {_h(sent) or '—'} · 估值 {_h(val) or '—'}</div>"
            f'<div style="margin-top:2px;font-size:11px;color:#475569;">'
            f"FGI {_h(fgi_str)} · 估值分位 {_h(val_pct_str)}（PE {_h(pe_pct_str)} · PB {_h(pb_pct_str)}）</div>"
            f'<div style="margin-top:6px;font-size:12px;color:#92400e;font-weight:600;">'
            f"建议：{_h(advice)}</div></div>"
            '<div style="margin-top:6px;font-size:10px;color:#94a3b8;">'
            "※ 决策矩阵为情绪-估值辅助工具，软性建议不构成投资指令</div>"
        )
        out.append(_section("🎯 情绪-估值决策矩阵", "".join(matrix)))

    # Dimension summary
    dim_parts: list[str] = []
    for dim in DIMENSION_INDICATORS:
        score = dimension_scores.get(dim) if dimension_scores else None
        score_text = f"{score:.1f}" if score is not None else "—"
        color = _HTML_DIM_COLORS.get(dim, "#64748b")
        width = _clamp(score)
        dim_parts.append(
            '<div style="margin-bottom:8px;">'
            '<table width="100%" cellspacing="0" cellpadding="0" style="width:100%;font-size:12px;"><tr>'
            f'<td style="color:#334155;font-weight:600;">{_h(DIMENSION_NAMES[dim])}</td>'
            f'<td align="right" style="font-weight:700;">{score_text}'
            '<span style="font-size:10px;font-weight:400;color:#94a3b8;"> · 权重 20%</span></td>'
            "</tr></table>"
            '<div style="height:6px;border-radius:999px;background:#e2e8f0;overflow:hidden;">'
            f'<div style="width:{width:.1f}%;height:6px;border-radius:999px;background:{color};"></div>'
            "</div></div>"
        )
    out.append(_section("📐 五维概览", "".join(dim_parts)))

    # Indicators
    cell = "padding:6px 4px;"
    ind_rows = [
        '<table width="100%" cellspacing="0" cellpadding="0" '
        'style="width:100%;border-collapse:collapse;font-size:12px;color:#1e293b;">'
        '<tr style="color:#64748b;font-size:10px;text-align:left;">'
        '<th style="padding:5px 4px;border-bottom:1px solid #e2e8f0;">指标</th>'
        '<th align="center" style="padding:5px 4px;border-bottom:1px solid #e2e8f0;">得分</th>'
        '<th align="center" style="padding:5px 4px;border-bottom:1px solid #e2e8f0;">状态</th></tr>'
    ]
    for dim in DIMENSION_INDICATORS:
        tint = _HTML_DIM_TINTS.get(dim, "#f8fafc")
        accent = _HTML_DIM_COLORS.get(dim, "#475569")
        ind_rows.append(
            f'<tr><td colspan="3" style="padding:6px 6px;background:{tint};color:{accent};'
            f'font-size:11px;font-weight:700;">{_h(DIMENSION_NAMES[dim])}</td></tr>'
        )
        for name in DIMENSION_INDICATORS[dim]:
            r = indicator_results.get(name, {})
            score = extract_indicator_score(r, name)
            score_html = (
                f"{float(score):.0f}"
                if score is not None
                else '<span style="color:#94a3b8;">—</span>'
            )
            status = r.get("status", "?")
            src_date = r.get("source_date") or date_str
            ind_rows.append(
                '<tr style="border-top:1px solid #f1f5f9;">'
                f'<td style="{cell}">{_h(INDICATOR_NAMES[name])} '
                f'<span style="color:#94a3b8;font-size:10px;">{_h(name)}</span></td>'
                f'<td align="center" style="{cell}font-weight:700;">{score_html}</td>'
                f'<td align="center" style="{cell}">{_status_pill(status)}'
                + (
                    f'<div style="font-size:9px;color:#94a3b8;">源至 {_h(src_date)}</div>'
                    if src_date
                    and src_date != date_str
                    and status in ("degraded", "forward_fill", "substituted")
                    else ""
                )
                + "</td></tr>"
            )
    ind_rows.append("</table>")
    out.append(_section("🔍 各维度指标明细", "".join(ind_rows)))

    # Extreme signals
    extreme_high: list[tuple[str, str, float]] = []
    extreme_low: list[tuple[str, str, float]] = []
    for name, label in INDICATOR_NAMES.items():
        raw_score = extract_indicator_score(indicator_results.get(name, {}), name)
        if raw_score is not None:
            s_val = float(raw_score)
            if s_val >= 85:
                extreme_high.append((name, label, s_val))
            elif s_val <= 15:
                extreme_low.append((name, label, s_val))
    if extreme_high or extreme_low:
        ext: list[str] = []
        if extreme_high:
            ext.append(
                '<div style="margin-bottom:6px;font-size:12px;line-height:1.6;">🔴 <strong>极度贪婪 ≥85</strong>：'
                + " · ".join(f"{_h(label)}（{s:.0f}）" for _, label, s in extreme_high)
                + "</div>"
            )
        if extreme_low:
            ext.append(
                '<div style="margin-bottom:6px;font-size:12px;line-height:1.6;">🟢 <strong>极度恐惧 ≤15</strong>：'
                + " · ".join(f"{_h(label)}（{s:.0f}）" for _, label, s in extreme_low)
                + "</div>"
            )
        notes = []
        if extreme_high:
            dims = "、".join(sorted({_INDICATOR_DIM[n] for n, _, _ in extreme_high}))
            notes.append(
                "、".join(_h(label) for _, label, _ in extreme_high)
                + f" 高于 85 分阈值，属于{dims}历史高位区间"
            )
        if extreme_low:
            dims = "、".join(sorted({_INDICATOR_DIM[n] for n, _, _ in extreme_low}))
            notes.append(
                "、".join(_h(label) for _, label, _ in extreme_low)
                + f" 低于 15 分阈值，属于{dims}历史低位区间"
            )
        ext.append(
            '<div style="font-size:11px;color:#64748b;line-height:1.55;">说明：'
            + "；".join(notes)
            + "</div>"
        )
        out.append(_section("⚡ 极端信号", "".join(ext)))

    # Movers
    if movers:
        mv_rows: list[str] = []
        for _diff, code, label, delta, yesterday, today in movers:
            arrow = "🔼" if delta > 0 else "🔽"
            defn = _CHANGE_DEFS.get(label, "")
            mv_rows.append(
                '<tr style="border-top:1px solid #f1f5f9;">'
                f'<td style="padding:7px 6px;font-size:12px;color:#1e293b;">'
                f"{_h(label)} "
                f'<span style="color:#94a3b8;font-size:10px;">{_h(code)}</span>'
                + (
                    f'<div style="margin-top:2px;font-size:10px;color:#94a3b8;line-height:1.45;">{_h(defn)}</div>'
                    if defn
                    else ""
                )
                + "</td>"
                f'<td align="center" style="padding:7px 4px;'
                f'font-size:12px;font-weight:700;white-space:nowrap;">{arrow} {delta:+.0f}</td>'
                f'<td align="right" style="padding:7px 4px;'
                f'font-size:11px;color:#475569;white-space:nowrap;">{yesterday:.0f} → {today:.0f}</td>'
                "</tr>"
            )
        mv_table = (
            '<table width="100%" cellspacing="0" cellpadding="0" style="width:100%;border-collapse:collapse;">'
            '<tr><th style="padding:5px 6px;border-bottom:1px solid #e2e8f0;color:#64748b;font-size:10px;'
            'text-align:left;">指标</th><th style="padding:5px 4px;border-bottom:1px solid #e2e8f0;'
            'color:#64748b;font-size:10px;text-align:center;">变动</th>'
            '<th style="padding:5px 4px;border-bottom:1px solid #e2e8f0;color:#64748b;font-size:10px;'
            'text-align:right;">昨日→今日</th></tr>' + "".join(mv_rows) + "</table>"
        )
        out.append(_section("📈 最大变动", mv_table))

    # Summary
    dim_avgs: dict[str, float | None] = {}
    for dim in DIMENSION_INDICATORS:
        vals = [
            extract_indicator_score(indicator_results.get(n, {}), n)
            for n in DIMENSION_INDICATORS[dim]
        ]
        clean = [float(v) for v in vals if v is not None]
        dim_avgs[dim] = sum(clean) / len(clean) if clean else None
    summary: list[str] = []
    summary.append(
        f'<div style="margin:4px 0;font-size:12px;line-height:1.6;">• FGI <strong>{fgi_raw:.1f}</strong>'
        f"（{_h(level)}），{_h(pos)}</div>"
    )
    dim_line = " · ".join(
        f"{_h(DIMENSION_NAMES[d])} {dim_avgs[d]:.0f}"
        for d in DIMENSION_INDICATORS
        if dim_avgs[d] is not None
    )
    if dim_line:
        summary.append(
            f'<div style="margin:4px 0;font-size:12px;line-height:1.6;">• 维度：{dim_line}</div>'
        )
    if movers:
        mover_str = " · ".join(
            f"{_h(label)} {('🔼' if delta > 0 else '🔽')}{abs(delta):.0f}"
            for _, _code, label, delta, _, _ in movers
        )
        summary.append(
            f'<div style="margin:4px 0;font-size:12px;line-height:1.6;">• 最大变动：{mover_str}</div>'
        )
    summary.append(
        f'<div style="margin:4px 0;font-size:12px;line-height:1.6;">• 极端指标：🔴 极度贪婪 {len(extreme_high)} 个 · '
        f"🟢 极度恐惧 {len(extreme_low)} 个</div>"
    )
    for name, label in INDICATOR_NAMES.items():
        r = indicator_results.get(name, {})
        if r.get("status") == "degraded":
            summary.append(
                f'<div style="margin:4px 0;font-size:11px;line-height:1.6;color:#9a3412;">'
                f"• 前向填充：{_h(label)}（源数据至 {_h(r.get('source_date', ''))}）</div>"
            )
    for name, label in INDICATOR_NAMES.items():
        r = indicator_results.get(name, {})
        if r.get("status") == "substituted":
            summary.append(
                f'<div style="margin:4px 0;font-size:11px;line-height:1.6;color:#5b21b6;">'
                f"• 替代指标：{_h(label)}：{_h(_SUBSTITUTE_DESC.get(name, '代理估算'))}</div>"
            )
    out.append(_section("📝 当日总结", "".join(summary)))

    if signal_card:
        out.append(_signal_card_html(signal_card))

    out.append(
        '<a href="https://flyshub.github.io/FGI/" style="display:block;margin-top:12px;'
        "padding:12px;border-radius:12px;background:#111c33;color:#ffffff;text-align:center;"
        'text-decoration:none;font-size:13px;font-weight:700;">查看历史走势与详细图表 →</a>'
    )
    footer = "数据仅供研究参考，不构成投资建议"
    if footer_ts:
        footer += f" · {_h(footer_ts)}"
    out.append(
        '<div style="margin-top:10px;text-align:center;font-size:10px;color:#94a3b8;'
        f'line-height:1.5;">{footer}</div>'
    )
    out.append("</div></div>")
    return "".join(out)
