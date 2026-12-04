"""The postmarket workflow and historical memory continue through their normal readers."""

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from trade_compass_agent.config import load_app_config
from trade_compass_agent.llm.providers import ChatCompletion
from trade_compass_agent.memory.memory_store import MemoryStore
from trade_compass_agent.memory.tree.search import reindex_memory_vault
from trade_compass_agent.runtime.tools.memory import bootstrap_memory_context, tool_search_memory, tool_write_memory


def test_postmarket_archive_runs_with_existing_extracts(client, tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(
        "data_provider: sample\n"
        "agent:\n  learning_enabled: true\n  llm_session_titles: false\n"
        "privacy:\n  allow_external_llm_memory: true\n"
        "llm:\n  provider: disabled\n"
    )
    monkeypatch.setenv("TRADE_COMPASS_CONFIG", str(path))
    config = load_app_config()
    text = "紫杉研究以复权口径和观察日期为准。"
    original = Path(json.loads(tool_write_memory(config.memory_dir, "insights", text))["path"])
    excerpt = Path(json.loads(tool_write_memory(
        config.memory_dir, "compaction", f"来源：tree/insights/{original.name}\n\n{text}"
    ))["path"])
    archive_files = {p: p.read_bytes() for p in (original, excerpt)}

    store = MemoryStore(config.memory_dir)
    pinned = "财务比较应使用相同会计期间与披露口径。"
    assert store.add(pinned, source="user_pin", confidence=1)["ok"]
    prior_day = (date.today() - timedelta(days=1)).isoformat()
    old_artifact = config.data_dir / "workflows" / "postmarket_archive" / f"{prior_day}.jsonl"
    old_artifact.parent.mkdir(parents=True)
    old_record = {"workflow_version": 2, "run_id": "previous-archive", "as_of": prior_day,
                  "data": {"diary": True}, "message": "旧版盘后归档"}
    old_artifact.write_text(json.dumps(old_record) + "\n")

    journal = "盘后交易日记：保留核对结果，待验证事项留到后续复查。"
    diary = "学习日记：我会核对同一会计期间。"
    calls = []

    class Model:
        name, model = "test", "postmarket"

        def complete(self, messages):
            if "KNOWLEDGE 策展人" in messages[0].content:
                assert pinned in messages[-1].content
                calls.append("curator")
                return ChatCompletion(content="[]")
            assert "交易记忆压缩引擎" in messages[0].content
            assert journal in messages[-1].content
            calls.append("day_summary")
            return ChatCompletion(content=journal)

        def stream_complete(self, messages, **kwargs):
            prompt = messages[-1].content
            if "今日交易日记" in prompt:
                assert "反思决议" in prompt and "记忆压缩" not in prompt
                calls.append("journal")
                return ChatCompletion(content=journal)
            if "今日 Dreaming 摘要" in prompt:
                assert journal in prompt
                calls.append("diary")
                return ChatCompletion(content=diary)
            pytest.fail(f"Unexpected postmarket prompt: {prompt}")

    monkeypatch.setattr("trade_compass_agent.llm.providers.create_chat_client", lambda _: Model())
    monkeypatch.setattr("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Model())
    monkeypatch.setattr("trade_compass_agent.runtime.loop.shared_consolidation_worker", lambda **_: None)

    base = "/api/workflows/postmarket_archive"
    assert client.get(f"{base}/validation").json()["ok"]
    day = date.today().isoformat()
    response = client.post(f"{base}/run", json={"inputs": {"as_of": day, "run_id": "postmarket-check"}})
    response = response.raise_for_status().json()
    run_id = response["run_id"]
    output = response["output"]
    assert output["primary_step_id"] == "dreaming" and output["data"]["diary"]
    assert calls == ["curator", "journal", "day_summary", "diary"]

    run = next(item for item in client.get(f"{base}/runs").json()["runs"] if item["run_id"] == run_id)
    assert run["status"] == "completed", run
    trace = [json.loads(row) for row in Path(run["trace_path"]).read_text().splitlines()]
    finished = [(row["data"]["step_id"], row["data"]["status"])
                for row in trace if row["event"] == "builtin.step_finished"]
    assert finished == [(step, "completed") for step in (
        "audit_summary", "reflection", "knowledge_curator", "research_artifacts", "agent_daily_journal", "dreaming",
    )]

    journal_id = f"scheduler-postmarket-agent_daily_journal-{run_id}-{day}"
    messages = client.get(f"/api/agent/sessions/{journal_id}/messages").raise_for_status().json()["messages"]
    assert messages[-1]["content"].startswith(journal)
    assert diary in (config.memory_dir / "DREAM_DIARY.md").read_text()
    assert any(entry.text == pinned for entry in MemoryStore(config.memory_dir).list_active())
    assert client.get(f"{base}/artifacts", params={"as_of": prior_day}).json()["artifacts"] == [
        {**old_record, "_artifact": str(old_artifact)},
    ]
    assert {p: p.read_bytes() for p in archive_files} == archive_files
    assert list(excerpt.parent.glob("*.md")) == [excerpt]


@pytest.mark.parametrize("index", ["existing", "rebuilt", "fallback"])
def test_legacy_extract_and_original_are_searchable_after_reopening(tmp_path, index):
    original = "紫杉方案的历史限制：先核对行情复权口径。"
    note = json.loads(tool_write_memory(tmp_path, "insights", original))
    extracted = f"来源：tree/insights/{Path(note['path']).name}\n\n{original}"
    archived = json.loads(tool_write_memory(tmp_path, "compaction", extracted))
    if index in {"rebuilt", "fallback"}:
        (tmp_path / "tree" / "chunks.db").unlink()
    if index == "rebuilt":
        assert reindex_memory_vault(tmp_path) == 2

    hits = json.loads(tool_search_memory(tmp_path, "紫杉方案"))["results"]
    expected = {note["path"]: original, archived["path"]: extracted}
    if index != "existing":
        expected = {path: Path(path).read_text() for path in expected}
    assert {item["path"]: item["content"] for item in hits} == expected
    context = bootstrap_memory_context(tmp_path)
    assert original in context and extracted in context
