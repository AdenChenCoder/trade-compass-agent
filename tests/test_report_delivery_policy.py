"""Delivery is independent of admission to reusable knowledge."""
import json

import pytest

from trade_compass_agent.config import AgentConfig, AppConfig
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.ops.agent_session import ScheduledAgentSession
from trade_compass_agent.runtime import loop
from trade_compass_agent.runtime.report_contract import combine_verifications, incomplete
from trade_compass_agent.runtime.report_publication import persist_publication, publish_task_report
from trade_compass_agent.runtime.tools.memory import tool_search_memory


@pytest.mark.parametrize('text', [
    '昨日收盘22元/股，今日23元/股；明日观察能否站稳。',
    '依据昨日估值，当前仍倾向于持有；参与者构成无法确定。',
    '当前报价999元/股，非主力出货。',
])
def test_delivery_preserves_answer_and_raw_receipts_without_certifying_content(tmp_path, text):
    raw = '{"symbol":"002415","price":22,"timestamp":"2025-01-01"}'
    result = publish_task_report(task='说明走势', draft=text, run_scope='delivery', run_id='run',
        tool_results=[('sina_realtime_quote', raw), ('web_search', 'Original plain-text result')])
    assert result.text == text
    assert result.verification['status'] == 'not_reviewed'
    assert result.verification['review_status'] == 'not_requested'
    assert not incomplete(result.verification)
    assert result.artifact['model_calls'] == 0 and not result.artifact['review_valid']
    reference = persist_publication(tmp_path, result)
    saved = json.loads((tmp_path/'report_artifacts'/(reference['artifact_id']+'.json')).read_text())
    assert saved['published_text'] == text
    assert [r['result'] for r in saved['receipts']] == [raw, 'Original plain-text result']
    # A restarted workflow can deliver it without upgrading its review status.
    combined = combine_verifications({'report': {'verification': saved['verification']}})
    assert combined['status'] == 'not_reviewed' and not incomplete(combined)


def test_delivery_preserves_real_uncertain_execution(tmp_path):
    result = publish_task_report(task='报告结果', draft='操作结果需要核对。', run_scope='unknown',
        tool_results=[('place_paper_trade', '{"error":"connection lost"}')])
    assert result.text.startswith('操作结果需要核对。')
    assert result.verification['status'] == 'incomplete'
    assert result.verification['execution'] == 'unknown'
    combined = combine_verifications({'report': {'verification': result.verification}})
    assert incomplete(combined) and combined['review_status'] == 'not_requested'



@pytest.mark.parametrize(("job", "actor"), [
    ("agent-report", "scheduler"),
    ("background-review", "background_review"),
    ("dreaming-diary", "scheduler"),
])
def test_scheduled_agent_saves_reply_without_follow_up_learning(tmp_path, monkeypatch, job, actor):
    config = AppConfig(
        data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
        agent=AgentConfig(learning_enabled=True, llm_session_titles=False),
        allow_external_llm_memory=True,
    )
    original = "已比较两个观察日。"
    model_inputs = []

    class Client:
        def stream_complete(self, messages, **kwargs):
            model_inputs.append(messages[-1].content)
            return ChatCompletion(content=original)

    monkeypatch.setattr(loop, "create_chat_client", lambda _: Client())
    monkeypatch.setattr(loop, "shared_consolidation_worker", lambda **_: None)
    scheduled = ScheduledAgentSession(config, job_id=job, memory_actor=actor, tool_whitelist=set())
    text = scheduled.run("比较两个观察日", timeout=5)

    assert text == original
    assert len(model_inputs) == 1
    reopened = loop.AgentLoop.from_config(config).session_store.load(scheduled.session_id)
    assert reopened.messages[-1].content == original
    assert reopened.messages[-1].verification["artifact_id"] == scheduled.verification["artifact_id"]
    assert not (config.data_dir / "learning_reviews").exists()
    assert json.loads(tool_search_memory(config.memory_dir, original))["results"] == []


def test_research_tools_take_the_requested_instrument_and_preserve_old_history(tmp_path):
    from datetime import datetime
    from types import SimpleNamespace

    from trade_compass_agent.bots.context import MARKET_TOOLS
    from trade_compass_agent.domain import Bar
    from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
    from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    requests = []

    def bars(symbol, *, timeframe, limit):
        requests.append(symbol)
        return [Bar(symbol=symbol, timestamp=datetime(2025, 1, 2), open=10, high=12, low=9,
                    close=11, volume=1000, source="fixture")]

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample")
    registry = ToolRegistry(SimpleNamespace(config=config, provider=SimpleNamespace(name="fixture", get_bars=bars)))
    schemas = {row["function"]["name"]: row["function"] for row in registry.schemas}
    for name, schema in schemas.items():
        symbol = schema.get("parameters", {}).get("properties", {}).get("symbol", {})
        assert "const" not in symbol and len(symbol.get("enum", [])) != 1, name

    # An old receipt is still a user record, even after its producer is retired.
    retired = "get_gold_etf_review_data"
    raw = json.dumps({"symbol": "SH:518880", "calculations": []})
    store = SessionStore(config.data_dir / "agent_sessions")
    session = store.create()
    store.append(session, SessionMessageRecord(role="tool", name=retired, content=raw))
    store.append(session, SessionMessageRecord(role="assistant", content="已保存的历史报告"))
    assert retired not in schemas and retired not in MARKET_TOOLS
    assert "unknown tool" in json.loads(registry.execute(retired, {}))["error"]
    assert not requests
    history = SessionStore(store.path).load(session.session_id)
    assert [m.content for m in history.messages] == [raw, "已保存的历史报告"]
    assert EvidenceCatalog.build([(retired, raw)], run_scope="old").receipts[0]["result"] == raw

    assert "get_bars" in schemas and "get_bars" in MARKET_TOOLS
    for symbol in ["518880", "000001", "600519"]:
        result = json.loads(registry.execute("get_bars", {"symbol": symbol}))
        assert result["symbol"] == symbol and result["bars"][0]["close"] == 11
    assert requests == ["518880", "000001", "600519"]
