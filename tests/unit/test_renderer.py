"""Tests for PushPlus markdown rendering, especially health_score<60 warning and FGI_LEVELS."""

from fgi.output.renderer import FGI_LEVELS, fgi_header, fgi_level, score_bar


class TestScoreBar:
    def test_score_bar_normal(self):
        assert score_bar(0.0) == "░░░░░░░░"
        assert score_bar(100.0) == "████████"
        assert score_bar(50.0) == "████░░░░"

    def test_score_bar_clamps_out_of_range(self):
        """分数越界应被截断到 [0,100]，避免填充条宽度溢出。"""
        assert score_bar(-10.0) == score_bar(0.0)
        assert score_bar(150.0) == score_bar(100.0)
        assert len(score_bar(999.0)) == 8


class TestFgiLevels:
    def test_fgi_levels_aligned_with_report_zones(self):
        """FGI_LEVELS thresholds should match signal_report zone boundaries: 20/40/60/80."""
        thresholds = [t for t, _ in FGI_LEVELS]
        assert thresholds == [20, 40, 60, 80], f"Expected [20,40,60,80], got {thresholds}"

    def test_extreme_fear(self):
        assert fgi_level(0) == "极度恐惧"
        assert fgi_level(10) == "极度恐惧"
        assert fgi_level(19.9) == "极度恐惧"

    def test_fear(self):
        assert fgi_level(20) == "恐惧"
        assert fgi_level(30) == "恐惧"

    def test_neutral(self):
        assert fgi_level(40) == "中性"
        assert fgi_level(55) == "中性"

    def test_greed(self):
        assert fgi_level(60) == "贪婪"
        assert fgi_level(79.9) == "贪婪"

    def test_extreme_greed(self):
        assert fgi_level(80) == "极度贪婪"
        assert fgi_level(95) == "极度贪婪"
        assert fgi_level(100) == "极度贪婪"


class TestFgiHeader:
    def test_high_health_no_warning(self):
        out = fgi_header(60.0, 85.0, "2026-07-23")
        assert "数据质量异常" not in out
        assert "**85** / 100" in out

    def test_low_health_appends_warning(self):
        out = fgi_header(60.0, 55.0, "2026-07-23")
        assert "⚠️ 数据质量异常，仅供参考" in out
        assert "**55** / 100" in out

    def test_boundary_60_not_warned(self):
        """health == 60 不触发告警（threshold=60，等号不触发）"""
        out = fgi_header(60.0, 60.0, "2026-07-23")
        assert "数据质量异常" not in out

    def test_boundary_59_warned(self):
        """health == 59 触发告警"""
        out = fgi_header(60.0, 59.0, "2026-07-23")
        assert "数据质量异常" in out

    def test_zero_health_warned(self):
        out = fgi_header(60.0, 0.0, "2026-07-23")
        assert "数据质量异常" in out


class TestBuildFgiHtml:
    def _data(self):
        indicator_results = {
            "M1": {"score": 55.0, "status": "normal", "source_date": "2026-12-18"},
            "M2": {"score": 90.0, "status": "normal", "source_date": "2026-12-18"},
            "M3": {"score": 40.0, "status": "degraded", "source_date": "2026-12-16"},
            "M4": {"score": None, "status": "missing", "source_date": None},
            "S2": {"score": 10.0, "status": "substituted", "source_date": "2026-12-18"},
            "S3": {"score": 50.0, "status": "normal", "source_date": "2026-12-18"},
            "V1": {"score": 60.0, "status": "normal", "source_date": "2026-12-18"},
            "V2": {"score": 50.0, "status": "normal", "source_date": "2026-12-18"},
            "V4": {"score": 80.0, "status": "normal", "source_date": "2026-12-18"},
            "F1": {"score": 30.0, "status": "normal", "source_date": "2026-12-18"},
            "F2": {"score": 50.0, "status": "normal", "source_date": "2026-12-18"},
            "F3": {"score": 50.0, "status": "normal", "source_date": "2026-12-18"},
        }
        dimension_scores = {
            "momentum": 50.0,
            "sentiment": 40.0,
            "valuation": 60.0,
            "volatility": 80.0,
            "funding": None,
        }
        decision_matrix = {
            "fgi": 54.5,
            "sentiment_tier": "中性",
            "valuation_tier": "高估",
            "valuation_pct": 0.76,
            "pe_pct": 0.70,
            "pb_pct": 0.82,
            "quadrant": "谨慎",
            "advice": "估值偏高，建议谨慎",
        }
        movers = [(8.0, "M2", "散户意愿", 8.0, 82.0, 90.0)]
        signal_card = (
            "### 📈 历史信号参考\n\n"
            "当前 FGI 处于 **中性** 区间，历史上出现 3 次。\n\n"
            "| 前瞻 | 上证综指平均涨跌 | 胜率 |\n|------|------|------|\n"
            "| 20日 | **+1.2%** | 67% |\n\n"
            "> ⚠️ 历史样本有限\n\n<sub>样本说明</sub>"
        )
        return indicator_results, dimension_scores, decision_matrix, movers, signal_card

    def test_contains_styled_sections_and_data(self):
        from fgi.output.renderer import build_fgi_html

        ind, dims, dm, movers, card = self._data()
        out = build_fgi_html(
            54.5,
            dims,
            ind,
            88.0,
            "2026-12-18",
            prev_scores={"FGI_final": 50.0},
            fgi_percentile_result=("位于历史中部（52%分位）", ""),
            movers=movers,
            decision_matrix=dm,
            signal_card=card,
            footer_ts="2026-12-18 14:51:00",
        )
        assert "background:#111c33" in out
        assert "54.5" in out
        assert "中性" in out
        assert "88 / 100" in out
        assert "位于历史中部（52%分位）" in out
        assert "🎯 情绪-估值决策矩阵" in out
        assert "当前象限：❓ 谨慎" in out or "谨慎" in out
        assert "估值偏高，建议谨慎" in out
        assert "📐 五维概览" in out
        assert "动量" in out and "波动率" in out
        assert "散户意愿" in out and "M2" in out
        assert "前向填充" in out and "缺失" in out and "替代估算" in out
        assert "2026-12-16" in out  # 数据日期列必须显示真实源日期
        assert "⚡ 极端信号" in out and "极度贪婪 ≥85" in out and "极度恐惧 ≤15" in out
        assert "📈 最大变动" in out and "散户意愿" in out
        assert "📝 当日总结" in out
        assert "📈 历史信号参考" in out
        assert "<strong>中性</strong>" in out
        assert "<table" in out
        assert "历史样本有限" in out
        assert "查看历史走势与详细图表" in out
        assert "2026-12-18 14:51:00" in out

    def test_stale_note_and_escaping(self):
        from fgi.output.renderer import build_fgi_html

        ind, dims, dm, movers, card = self._data()
        out = build_fgi_html(
            54.5,
            dims,
            ind,
            88.0,
            "2026-12-18",
            decision_matrix={**dm, "advice": "<script>alert(1)</script>"},
            stale_note="数据日期 2026-12-18，不是今天（2026-12-19）。",
        )
        assert "不是今天（2026-12-19）" in out
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out
        assert "<script>" not in out

    def test_none_decision_matrix_and_missing_dimension_ok(self):
        from fgi.output.renderer import build_fgi_html

        ind, dims, _, _, _ = self._data()
        out = build_fgi_html(20.0, dims, ind, 50.0, "2026-12-18")
        assert "情绪-估值决策矩阵" not in out
        assert "权重 20%" in out
        assert "数据质量异常" in out

    def test_forward_fill_and_error_are_not_shown_as_normal(self):
        from fgi.output.renderer import build_fgi_html

        ind, dims, _, _, _ = self._data()
        ind["M3"] = {"score": 40.0, "status": "forward_fill", "source_date": "2026-12-16"}
        ind["M4"] = {"score": None, "status": "error", "source_date": None}
        out = build_fgi_html(54.5, dims, ind, 70.0, "2026-12-18")
        assert "前向填充" in out
        assert "取数错误" in out
        assert "前向填充 缺失" not in out

    def test_unknown_status_is_not_shown_as_normal(self):
        from fgi.output.renderer import build_fgi_html

        ind, dims, _, _, _ = self._data()
        ind["M4"] = {"score": 50.0, "status": "weird", "source_date": "2026-12-18"}
        out = build_fgi_html(54.5, dims, ind, 70.0, "2026-12-18")
        assert "状态未知" in out

    def test_full_payload_fits_pushplus_limit(self):
        from fgi.output.renderer import build_fgi_html

        ind, dims, dm, movers, card = self._data()
        # 最坏情况：3 个最大变动、陈旧提示、极端信号、大量注意项
        movers = [
            (8.0, "M2", "散户意愿", 8.0, 82.0, 90.0),
            (-7.0, "V4", "期权隐含波动率", -7.0, 99.0, 92.0),
            (6.0, "S3", "涨停封单量", 6.0, 88.0, 94.0),
        ]
        ind["M2"]["score"] = 91.0
        ind["V4"]["score"] = 95.0
        ind["S3"]["score"] = 90.0
        out = build_fgi_html(
            54.5,
            dims,
            ind,
            88.0,
            "2026-12-18",
            prev_scores={"FGI_final": 50.0},
            fgi_percentile_result=("位于历史中部（52%分位）", "⚠️ 处于历史极低区间"),
            movers=movers,
            decision_matrix=dm,
            signal_card=card,
            stale_note="数据日期 2026-12-18，不是今天（2026-12-19）。行情源尚未更新或当日未生成。",
            footer_ts="2026-12-18 14:51:00",
        )
        assert len(out) <= 20000, f"PushPlus content exceeds 20000 chars: {len(out)}"
