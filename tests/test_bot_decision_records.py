from uuid import uuid4

import pytest

from trade_compass_agent.bots.decisions import DecisionStore, build_decisions_block
from trade_compass_agent.bots.models import Action, MessageInput
from trade_compass_agent.bots.store import BotService


def test_confirmed_card_decision_suppresses_only_same_issue(client, tmp_path):
    svc = BotService(tmp_path / "data", tmp_path / "memory")
    primary = client.get("/api/bots").json()["primary_bot_id"]

    def ask(text, issue):
        svc.send(primary, MessageInput(request_id=uuid4().hex, content=text))
        claim = svc.claim("coordinate")
        svc.finish(claim, Action(kind="ask_user", text=text, question=text, dedupe_key=issue))

    ask("允许使用 20 个交易日的观察窗口吗？", "observe-window")
    card = svc.snapshot(primary)["attentions"][0]
    response = client.post(f"/api/bots/{primary}/attentions/{card['id']}/resolve", json={
        "request_id": uuid4().hex, "expected_revision": 1, "decision": "answer", "answer": "用 20 日",
        "record_decision": {"kind": "standing_decision", "scope_type": "attention_key",
                            "scope_value": "observe-window", "user_quote": "用 20 个交易日"},
    })
    assert response.status_code == 200
    svc.finish(svc.claim("coordinate"), Action(kind="reply", text="已收到。"))
    svc = BotService(tmp_path / "data", tmp_path / "memory")
    ask("以后使用哪段日线窗口？", "observe-window")
    ask("报告按自然周汇总吗？", "report-period")
    snapshot = client.get(f"/api/bots/{primary}").json()
    assert {row["dedupe_key"]: row["state"] for row in snapshot["attentions"]} == {
        "observe-window": "resolved", "report-period": "open",
    }
    assert snapshot["decisions"][0]["user_quote"] == "用 20 个交易日"


def test_stale_or_wrong_scope_confirmation_cannot_write_decision(client, tmp_path):
    svc = BotService(tmp_path / "data", tmp_path / "memory")
    primary = client.get("/api/bots").json()["primary_bot_id"]
    svc.send(primary, MessageInput(request_id=uuid4().hex, content="选择观察窗口"))
    svc.finish(svc.claim("coordinate"), Action(kind="ask_user", question="选择观察窗口", dedupe_key="window"))
    card = svc.snapshot(primary)["attentions"][0]
    url = f"/api/bots/{primary}/attentions/{card['id']}/resolve"
    assert client.post(url, json={
        "request_id": uuid4().hex, "expected_revision": 999, "decision": "reject",
        "record_decision": {"kind": "do_not_do", "scope_type": "attention_key",
                            "scope_value": "window", "user_quote": "不要问窗口"},
    }).status_code == 409
    assert client.post(url, json={
        "request_id": uuid4().hex, "expected_revision": 1, "decision": "reject",
        "record_decision": {"kind": "do_not_do", "scope_type": "global", "user_quote": "不出卡"},
    }).status_code == 422
    assert svc.decisions.list_records() == []


@pytest.mark.parametrize("failure", ["before_card_commit", "after_card_commit", "decision_file_promotion"])
def test_disrupted_confirmation_recovers_only_committed_decisions(client, monkeypatch, tmp_path, failure):
    roots = tmp_path / "data", tmp_path / "memory"
    service = BotService(*roots)
    bot = client.get("/api/bots").json()["primary_bot_id"]
    service.send(bot, MessageInput(request_id=uuid4().hex, content="选择观察窗口"))
    service.finish(service.claim("coordinate"), Action(kind="ask_user", question="使用哪个日线窗口？", dedupe_key="window"))
    card, = service.snapshot(bot)["attentions"]
    url = f"/api/bots/{bot}/attentions/{card['id']}/resolve"
    body = {
        "request_id": uuid4().hex, "expected_revision": card["revision"], "decision": "answer", "answer": "20 日",
        "record_decision": {"kind": "standing_decision", "scope_type": "attention_key",
                            "scope_value": "window", "user_quote": "使用 20 个交易日"},
    }

    def interrupted(*args, **kwargs):
        raise OSError("isolated interruption")

    original_save = DecisionStore._save_raw

    def fail_promotion(self, data):
        if any(row.get("origin_attention_id") == card["id"] for row in data["records"]):
            interrupted()
        original_save(self, data)

    with monkeypatch.context() as fault:
        if failure == "decision_file_promotion":
            fault.setattr(DecisionStore, "_save_raw", fail_promotion)
            response = client.post(url, json=body)
            assert response.status_code == 200
            assert DecisionStore(roots[1]).list_records() == []
            response_record = response.json()["decision_record"]
            assert client.get("/api/bots/decisions").json()["decisions"] == [response_record]
        else:
            boundary = "_store_sources" if failure == "before_card_commit" else "_confirmed_decision_result"
            fault.setattr(BotService, boundary, interrupted)
            with pytest.raises(OSError, match="isolated interruption"):
                client.post(url, json=body)
            assert DecisionStore(roots[1]).list_records() == []

    reopened = BotService(*roots)
    current = reopened.snapshot(bot)
    effective = reopened.decisions.match_suppression(attention_kind="question", dedupe_key="window")
    if failure == "before_card_commit":
        assert current["attentions"][0]["state"] == "open"
        assert current["decisions"] == [] and effective is None
        assert "使用 20 个交易日" not in build_decisions_block(roots[1], store=reopened.decisions)
    else:
        assert current["attentions"][0]["state"] == "resolved"
        assert current["decisions"] == [effective]
        assert effective["id"] == current["attentions"][0]["resolution"]["decision_record_id"]
        assert "使用 20 个交易日" in build_decisions_block(roots[1], store=reopened.decisions)

    response = client.post(url, json=body)
    assert response.status_code == 200
    saved = response.json()["decision_record"]
    assert saved["origin_attention_id"] == card["id"]
    final = reopened.snapshot(bot)["attentions"][0]["resolution"]
    assert saved["created_at"] == final["resolved_at"]
    assert client.post(url, json=body).json() == response.json()
    assert DecisionStore(roots[1]).list_records() == [saved]
