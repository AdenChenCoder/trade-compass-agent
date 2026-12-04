from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from trade_compass_agent.memory.skill_store import SkillStore
from trade_compass_agent.runtime.tools.registry import ToolRegistry
from trade_compass_agent.runtime.tools.self_improve import SKILL_MANAGE_SCHEMA, tool_skill_manage


def _skill(name: str, *, description: str = "Reusable test skill", body: str = "## Steps\n1. Check setup\n2. Emit result\n") -> str:
    return f"""\
---
name: {name}
description: {description}
category: test
---

{body}
"""


def test_user_foreground_skill_is_not_curator_managed(tmp_path: Path) -> None:
    store = SkillStore(tmp_path / "skills")

    result = json.loads(
        tool_skill_manage(
            store,
            "create",
            name="user-owned",
            content=_skill("user-owned"),
            actor="user",
        )
    )

    assert result["ok"] is True
    rec = store.get("user-owned")
    assert rec is not None
    assert rec.usage.created_by == "user"
    assert rec.usage.curator_managed is False
    assert "origin: user" in store.read_full("user-owned", record_view=False)


def test_agent_skill_quality_sidecar_and_list_fields(tmp_path: Path) -> None:
    store = SkillStore(tmp_path / "skills")
    result = store.create("agent-skill", _skill("agent-skill"), created_by="dreaming")

    assert result["ok"] is True
    quality_file = tmp_path / "skills" / "agent-skill" / ".quality.json"
    quality = json.loads(quality_file.read_text(encoding="utf-8"))
    assert "quality_score" not in quality
    assert quality["static_status"] in {"pass", "warning"}

    listed = json.loads(tool_skill_manage(store, "list"))
    item = listed["skills"][0]
    assert item["quality"]
    assert item["static_status"]
    assert "origin" not in item
    assert "actor" not in SKILL_MANAGE_SCHEMA["parameters"]["properties"]
    assert "quality: needs_patch" in store.read_full("agent-skill", record_view=False)


def test_quality_gate_rejects_unknown_tool_and_rolls_back(tmp_path: Path) -> None:
    store = SkillStore(tmp_path / "skills")
    bad = _skill("bad-skill", body="## Steps\n1. Run compute_not_real()\n")

    result = store.create("bad-skill", bad, created_by="agent")

    assert result["ok"] is False
    assert result["hard_errors"]
    assert store.get("bad-skill") is None


def test_quality_gate_warns_on_partial_overlap(tmp_path: Path) -> None:
    store = SkillStore(tmp_path / "skills")
    assert store.create("first-skill", _skill("first-skill"), created_by="agent")["ok"] is True
    second = _skill("second-skill", body="## Steps\n1. Check setup\n2. Emit result\n3. Note boundary\n")

    result = store.create("second-skill", second, created_by="agent")

    assert result["ok"] is True
    assert result["static_status"] == "warning"
    assert "first-skill" in result["warnings"][0]


def test_view_counts_and_quality_header(tmp_path: Path) -> None:
    store = SkillStore(tmp_path / "skills")
    assert store.create("view-skill", _skill("view-skill"), created_by="agent")["ok"] is True

    content = store.read_full("view-skill", with_quality_header=True)

    assert content and content.startswith("Quality:")
    assert store.get("view-skill").usage.view_count == 1

    store.record_use("view-skill")
    rec = store.get("view-skill")
    assert rec.usage.use_count == 1
    assert rec.usage.view_count == 2


def test_existing_skill_migration_preserves_recorded_ownership(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "legacy-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(_skill("legacy-skill"), encoding="utf-8")
    (tmp_path / "skills" / ".usage.json").write_text(
        json.dumps({"legacy-skill": {"created_by": "agent"}}),
        encoding="utf-8",
    )

    store = SkillStore(tmp_path / "skills")
    rec = store.get("legacy-skill")

    assert rec is not None
    assert rec.usage.created_by == "agent"
    assert rec.usage.curator_managed is True
    assert rec.quality.static_status in {"pass", "warning"}
    assert store.read_full("legacy-skill", record_view=False) == _skill("legacy-skill")


def test_existing_curator_managed_flag_is_preserved(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "auto-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(_skill("auto-skill"), encoding="utf-8")
    (tmp_path / "skills" / ".usage.json").write_text(
        json.dumps({"auto-skill": {"created_by": "agent", "curator_managed": True}}),
        encoding="utf-8",
    )

    store = SkillStore(tmp_path / "skills")

    assert store.get("auto-skill").usage.curator_managed is True


def test_registry_foreground_agent_cannot_claim_user_identity(tmp_path: Path) -> None:
    stack = SimpleNamespace(config=SimpleNamespace(memory_dir=tmp_path / "vault"))
    store = SkillStore(tmp_path / "vault" / "skills")
    registry = ToolRegistry(stack, skill_store=store)

    result = json.loads(
        registry.execute(
            "skill_manage",
            {
                "action": "create",
                "name": "foreground-skill",
                "content": _skill("foreground-skill"),
                "actor": "agent",
            },
        )
    )

    assert result["ok"] is True
    rec = store.get("foreground-skill")
    assert rec.usage.created_by == "agent"
    assert rec.usage.curator_managed is True


def test_registry_scheduled_skill_create_is_curator_managed(tmp_path: Path) -> None:
    stack = SimpleNamespace(config=SimpleNamespace(memory_dir=tmp_path / "vault"))
    store = SkillStore(tmp_path / "vault" / "skills")
    registry = ToolRegistry(stack, skill_store=store, memory_actor="scheduler", skill_actor="scheduler")

    result = json.loads(
        registry.execute(
            "skill_manage",
            {
                "action": "create",
                "name": "scheduled-skill",
                "content": _skill("scheduled-skill"),
            },
        )
    )

    assert result["ok"] is True
    rec = store.get("scheduled-skill")
    assert rec.usage.created_by == "scheduler"
    assert rec.usage.curator_managed is True


def test_dreaming_skill_create_keeps_dreaming_origin(tmp_path: Path) -> None:
    store = SkillStore(tmp_path / "skills")

    result = json.loads(
        tool_skill_manage(
            store,
            "create",
            name="dreaming-skill",
            content=_skill("dreaming-skill"),
            actor="dreaming",
        )
    )

    assert result["ok"] is True
    rec = store.get("dreaming-skill")
    assert rec.usage.created_by == "dreaming"
    assert rec.usage.curator_managed is True
    assert "origin: dreaming" in store.read_full("dreaming-skill", record_view=False)


@pytest.mark.parametrize("projection_missing", [False, True])
def test_dreaming_procedure_write_checks_ledger_evidence(tmp_path, monkeypatch, projection_missing):
    from datetime import date, datetime, timedelta
    import json

    from trade_compass_agent.config import AppConfig, SchedulerConfig
    from trade_compass_agent.domain import AccountKind, PaperTrade
    from trade_compass_agent.memory.decision_store import DecisionStore
    from trade_compass_agent.memory.dream_diary import run_procedure_extraction
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack
    from trade_compass_agent.runtime.tools.registry import ToolRegistry

    config = AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory", data_provider="sample",
                       scheduler=SchedulerConfig(timezone="America/Los_Angeles"))
    portfolio = JsonPaperPortfolio(config.data_dir / "paper_trades.jsonl")
    decisions = DecisionStore(config.data_dir)
    anchor = datetime(2026, 11, 12, 10)
    refs = []
    for index in range(6):
        start = anchor + timedelta(days=index * 2)
        entry_id = f"entry-{index}"
        decision_id = f"ledger-decision-{index}" if projection_missing else decisions.store_decision(
            "000001", "buy", 100, 10, "short_stock", entry_trade_id=entry_id,
        ).id
        refs.append(decision_id)
        for side, trade_id, when in (("buy", entry_id, start), ("sell", f"exit-{index}", start + timedelta(days=1))):
            price_source = "provided_execution"
            if index == 4 and side == "sell":
                when = datetime(2026, 11, 23, 9, 45)  # November 22 in the scheduling timezone.
                price_source = "market_quote"
            portfolio.record(PaperTrade(symbol="000001", account=AccountKind.SHORT_STOCK, side=side,
                                        quantity=100, price=10, timestamp=when, price_source=price_source,
                                        reason="隔离模拟成交", trade_id=trade_id,
                                        decision_id=decision_id if side == "buy" else None))
    registry = ToolRegistry(MarketStack.from_config(config), skill_store=SkillStore(config.memory_dir / "skills"),
                            skill_actor="dreaming")
    registry.dreaming_procedure_date = date(2026, 11, 22)
    if projection_missing:
        assert not decisions.search(limit=None)
        original = portfolio.path.read_bytes()

        class CheckingSession:
            def __init__(self, config, *, tool_whitelist, **kwargs):
                assert "search_decisions" in tool_whitelist

            def run(self, prompt):
                assert "5 笔核对通过的独立结算" in prompt
                rows = json.loads(registry.execute("search_decisions", {"symbol": "000001"}))
                assert {row["id"] for row in rows} == set(refs)
                return "核对完成"

        monkeypatch.setattr("trade_compass_agent.ops.agent_session.ScheduledAgentSession", CheckingSession)
        for rows in (
            (("000002", "entry-0"), ("000001", "entry-0")),
            (("000001", "entry-0"), ("000002", "entry-0")),
            (("000001", "wrong-entry"), ("000001", "entry-0")),
            (("000001", "entry-0"), ("000001", "wrong-entry")),
        ):
            for symbol, entry_id in rows:
                DecisionStore(config.data_dir).store_decision(
                    symbol, "buy", 100, 10, "short_stock", decision_id=refs[0], entry_trade_id=entry_id,
                )
            rejected = json.loads(registry.execute("skill_manage", {
                "action": "create", "name": "wrong-identity", "content": _skill("wrong-identity"),
                "reason": "决策身份冲突", "confidence": 0.7, "evidence": refs[:5],
            }))
            assert rejected["code"] == "procedure_evidence_unverified"
            decisions._file.unlink()
        assert not registry._skill_store.get("wrong-identity")
        for _ in range(2):
            assert run_procedure_extraction(config, [], run_date=date(2026, 11, 22)) == "核对完成"
        assert portfolio.path.read_bytes() == original
    for entry_id in ("entry-0", None):
        DecisionStore(config.data_dir).store_decision(
            "000001", "buy", 100, 10, "short_stock", decision_id=refs[0], entry_trade_id=entry_id,
        )
    args = {"action": "create", "name": "dream-review", "content": _skill("dream-review"),
            "reason": "有独立结算证据的流程", "confidence": 0.7}
    for evidence, confidence in (
        (refs[:4] * 2, 0.7), (refs[:4] + ["invented"], 0.7), (refs[:4] + [refs[5]], 0.7), (refs[:5], 0.69),
    ):
        receipt = json.loads(registry.execute("skill_manage", {**args, "evidence": evidence, "confidence": confidence}))
        assert receipt["ok"] is False and receipt["code"] == "procedure_evidence_unverified"
    assert registry._skill_store.get("dream-review") is None
    receipt = json.loads(registry.execute("skill_manage", {**args, "evidence": refs[:5] + refs[:1]}))
    assert receipt["ok"] is True
    assert registry._skill_store.get("dream-review").usage.created_by == "dreaming"
