"""PushPlus transport layer: token handling, HTTP failure paths, report assembly.

Rendering assertions live in test_renderer.py.
"""

import tempfile
from pathlib import Path

import pytest

from fgi.output import pushplus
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


class _Resp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class TestPost:
    def test_missing_token_never_calls_http(self, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("must not call requests.post without a token")

        monkeypatch.setattr(pushplus.requests, "post", boom)
        assert pushplus._post("", "t", "c") is False

    def test_success(self, monkeypatch):
        monkeypatch.setattr(pushplus.requests, "post", lambda *a, **k: _Resp(200, {"code": 200}))
        assert pushplus._post("tok", "t", "c") is True

    def test_api_level_error_is_failure(self, monkeypatch):
        # HTTP 200 但 code != 200：上游业务失败，必须当成失败
        monkeypatch.setattr(
            pushplus.requests, "post", lambda *a, **k: _Resp(200, {"code": 500}, "bad token")
        )
        assert pushplus._post("tok", "t", "c") is False

    def test_http_error_is_failure(self, monkeypatch):
        monkeypatch.setattr(pushplus.requests, "post", lambda *a, **k: _Resp(403, {}, "forbidden"))
        assert pushplus._post("tok", "t", "c") is False

    def test_network_error_is_failure(self, monkeypatch):
        def boom(*a, **k):
            raise ConnectionError("network down")

        monkeypatch.setattr(pushplus.requests, "post", boom)
        assert pushplus._post("tok", "t", "c") is False

    def test_friend_target_is_forwarded(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(
            pushplus.requests,
            "post",
            lambda url, json, timeout: seen.update(json) or _Resp(200, {"code": 200}),
        )
        pushplus._post("tok", "t", "c", to="friend")
        assert seen["to"] == "friend"


class TestBroadcast:
    def test_without_token_skips(self, monkeypatch):
        monkeypatch.delenv("FGI_PUSHPLUS_TOKEN", raising=False)
        assert pushplus._broadcast("t", "c") is False

    def test_primary_success(self, monkeypatch):
        monkeypatch.setenv("FGI_PUSHPLUS_TOKEN", "tok")
        monkeypatch.delenv("FGI_PUSHPLUS_FRIENDS", raising=False)
        calls = []
        monkeypatch.setattr(
            pushplus,
            "_post",
            lambda tok, title, content, to=None, template="html": calls.append(to) or True,
        )
        assert pushplus._broadcast("t", "c") is True
        assert calls == [None]

    def test_friends_failure_does_not_undo_primary(self, monkeypatch):
        monkeypatch.setenv("FGI_PUSHPLUS_TOKEN", "tok")
        monkeypatch.setenv("FGI_PUSHPLUS_FRIENDS", "friend")
        monkeypatch.setattr(
            pushplus, "_post", lambda tok, title, content, to=None, template="html": to is None
        )
        assert pushplus._broadcast("t", "c") is True

    def test_all_failures_return_false(self, monkeypatch):
        monkeypatch.setenv("FGI_PUSHPLUS_TOKEN", "tok")
        monkeypatch.delenv("FGI_PUSHPLUS_FRIENDS", raising=False)
        monkeypatch.setattr(pushplus, "_post", lambda *a, **k: False)
        assert pushplus._broadcast("t", "c") is False


class TestSendFgiReport:
    def _send(self, db, monkeypatch, transport_result=True):
        captured = {}

        def fake_broadcast(title, content, template="html"):
            captured["title"] = title
            captured["content"] = content
            return transport_result

        monkeypatch.setattr(pushplus, "_broadcast", fake_broadcast)
        ok = pushplus.send_fgi_report(
            db,
            fgi_raw=72.5,
            dimension_scores={"momentum": 70.0, "sentiment": None},
            indicator_results={
                "M1": {"score": 80.0, "status": "normal", "source_date": "2024-01-10"},
                "S2": {"score": None, "status": "missing", "source_date": None},
            },
            health=88.0,
            date_str="2024-01-10",
            decision_matrix=None,
        )
        return ok, captured

    def test_content_carries_date_score_and_health(self, db, monkeypatch):
        ok, captured = self._send(db, monkeypatch)

        assert ok is True
        assert "2024-01-10" in captured["title"]
        assert "72.5" in captured["content"]
        assert "88" in captured["content"]

    def test_missing_indicator_is_disclosed(self, db, monkeypatch):
        """缺失指标必须在正文里被点名，而不是悄悄少一行。"""
        _, captured = self._send(db, monkeypatch)
        assert "股吧热度 缺失" in captured["content"]

    def test_transport_failure_propagates(self, db, monkeypatch):
        ok, _ = self._send(db, monkeypatch, transport_result=False)
        assert ok is False


class TestPayloadTemplate:
    def test_post_uses_html_template(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(
            pushplus.requests,
            "post",
            lambda url, json, timeout: seen.update(json) or _Resp(200, {"code": 200}),
        )
        assert pushplus._post("tok", "t", "<div>hi</div>") is True
        assert seen["template"] == "html"

    def test_stale_report_note_and_footer_in_html(self, db, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            pushplus,
            "_broadcast",
            lambda title, content, template="html": (
                captured.update(content=content, template=template) or True
            ),
        )
        pushplus.send_fgi_report(
            db,
            fgi_raw=60.0,
            dimension_scores={},
            indicator_results={},
            health=90.0,
            date_str="2024-01-10",
            decision_matrix=None,
        )
        assert "不是今天" in captured["content"]
        assert "2024-01-10" in captured["content"]
        assert "background:#111c33" in captured["content"]

    def test_send_alert_uses_markdown_template(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            pushplus,
            "_broadcast",
            lambda title, content, template="html": (
                captured.update(content=content, template=template) or True
            ),
        )
        pushplus.send_alert("t", "**x**\nline")
        assert captured["template"] == "markdown"
        assert captured["content"] == "**x**\nline"

    def test_oversized_html_falls_back_to_markdown(self, db, monkeypatch):
        seen = {}

        def fake_broadcast(title, content, template="html"):
            seen["template"] = template
            seen["content"] = content
            return True

        monkeypatch.setattr(pushplus, "build_fgi_html", lambda *a, **k: "x" * 20001)
        monkeypatch.setattr(pushplus, "_broadcast", fake_broadcast)
        ok = pushplus.send_fgi_report(
            db,
            fgi_raw=60.0,
            dimension_scores={},
            indicator_results={},
            health=90.0,
            date_str="2024-01-10",
            decision_matrix=None,
        )
        assert ok is True
        assert seen["template"] == "markdown"
        assert "FGI: 60.0" in seen["content"]

    def test_oversized_html_drops_signal_card_before_markdown(self, db, monkeypatch):
        # 超限时先砍信号参考卡，仍能出 HTML 就不回落 Markdown
        seen = {}

        def fake_build(*a, **k):
            return "x" * (20001 if k.get("signal_card") else 15000)

        def fake_broadcast(title, content, template="html"):
            seen["template"] = template
            seen["content"] = content
            return True

        monkeypatch.setattr(pushplus, "_get_zone_context_card", lambda *a, **k: "card")
        monkeypatch.setattr(
            pushplus,
            "_get_most_changed_indicators",
            lambda *a, **k: [("M1", "M1", "M1", 1.0, 1.0, 2.0)],
        )
        monkeypatch.setattr(pushplus, "build_fgi_html", fake_build)
        monkeypatch.setattr(pushplus, "_broadcast", fake_broadcast)
        ok = pushplus.send_fgi_report(
            db,
            fgi_raw=60.0,
            dimension_scores={},
            indicator_results={},
            health=90.0,
            date_str="2024-01-10",
            decision_matrix=None,
        )
        assert ok is True
        assert seen["template"] == "html"
        assert len(seen["content"]) == 15000

    def test_oversized_html_drops_movers_as_second_step(self, db, monkeypatch):
        # 信号卡砍掉仍超限时，再砍最大变动；两者都砍才回落 Markdown
        seen = {}

        def fake_build(*a, **k):
            if k.get("signal_card") or k.get("movers"):
                return "x" * 20001
            return "x" * 12000

        def fake_broadcast(title, content, template="html"):
            seen["template"] = template
            seen["content"] = content
            return True

        monkeypatch.setattr(pushplus, "_get_zone_context_card", lambda *a, **k: "card")
        monkeypatch.setattr(
            pushplus,
            "_get_most_changed_indicators",
            lambda *a, **k: [("M1", "M1", "M1", 1.0, 1.0, 2.0)],
        )
        monkeypatch.setattr(pushplus, "build_fgi_html", fake_build)
        monkeypatch.setattr(pushplus, "_broadcast", fake_broadcast)
        ok = pushplus.send_fgi_report(
            db,
            fgi_raw=60.0,
            dimension_scores={},
            indicator_results={},
            health=90.0,
            date_str="2024-01-10",
            decision_matrix=None,
        )
        assert ok is True
        assert seen["template"] == "html"
        assert len(seen["content"]) == 12000

    def test_html_failure_retries_markdown(self, db, monkeypatch):
        calls = []

        def fake_broadcast(title, content, template="html"):
            calls.append(template)
            return template == "markdown"

        monkeypatch.setattr(pushplus, "_broadcast", fake_broadcast)
        ok = pushplus.send_fgi_report(
            db,
            fgi_raw=60.0,
            dimension_scores={},
            indicator_results={},
            health=90.0,
            date_str="2024-01-10",
            decision_matrix=None,
        )
        assert ok is True
        assert calls == ["html", "markdown"]

    def test_too_long_content_rejected_instead_of_truncated(self, monkeypatch):
        called = []
        monkeypatch.setattr(
            pushplus.requests, "post", lambda *a, **k: called.append(1) or _Resp(200, {"code": 200})
        )
        assert pushplus._post("tok", "t", "x" * 20001) is False
        assert called == []
