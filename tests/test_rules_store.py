from __future__ import annotations

import json
import os

import pytest

from trade_compass_agent.memory.rules_store import RulesStore
from trade_compass_agent.runtime.bootstrap import build_system_prompt


def test_rules_store_crud_and_agent_write_block(tmp_path) -> None:
    store = RulesStore(tmp_path)

    added = store.add("单票最大仓位不超过总资产的 20%。", actor="user")
    assert added["ok"] is True
    assert (tmp_path / "rules.json").is_file()
    assert not (tmp_path / "RULES.md").exists()
    entry = store.list_entries()[0]

    updated = store.replace(entry.id, "单票最大仓位不超过总资产的 15%。", actor="cli")
    assert updated["ok"] is True
    assert store.list_entries()[0].id == entry.id
    assert "15%" in store.read_for_prompt()

    with pytest.raises(PermissionError):
        store.add("Agent 不可写入。", actor="agent")

    removed = store.remove(entry.id, actor="web")
    assert removed["ok"] is True
    assert store.list_entries() == []


def test_rules_store_migrates_legacy_markdown_and_preserves_disabled_entries(tmp_path) -> None:
    (tmp_path / "RULES.md").write_text(
        "§\n禁止追涨停。\n§\n单日亏损超过 3% 暂停开新仓。\n§\n禁止追涨停。",
        encoding="utf-8",
    )
    first_hash = RulesStore(tmp_path / "scratch")._content_hash if hasattr(RulesStore, "_content_hash") else None
    del first_hash
    # Seed legacy .rules_meta.json with one disabled rule and explicit IDs.
    from trade_compass_agent.memory.rules_store import _content_hash

    (tmp_path / ".rules_meta.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "id": "rule_legacy_1",
                        "text": "禁止追涨停。",
                        "enabled": True,
                        "updated_by": "user",
                        "created_at": "",
                        "updated_at": "",
                        "content_hash": _content_hash("禁止追涨停。"),
                    },
                    {
                        "id": "rule_legacy_2",
                        "text": "单日亏损超过 3% 暂停开新仓。",
                        "enabled": False,
                        "updated_by": "web",
                        "created_at": "2026-01-02T00:00:00+00:00",
                        "updated_at": "2026-01-02T00:00:00+00:00",
                        "content_hash": _content_hash("单日亏损超过 3% 暂停开新仓。"),
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = RulesStore(tmp_path)
    assert store.read_for_prompt() == "禁止追涨停。\n\n禁止追涨停。"
    assert (tmp_path / "rules.json").is_file()
    assert (tmp_path / ".rules-migration-v1.json").is_file()
    assert not (tmp_path / "RULES.md").exists()
    assert not (tmp_path / ".rules_meta.json").exists()

    entries = store.list_entries()
    assert len(entries) == 3
    assert entries[0].id == "rule_legacy_1"
    assert entries[0].enabled is True
    assert entries[0].created_at == ""
    assert entries[1].id == "rule_legacy_2"
    assert entries[1].enabled is False
    assert entries[1].created_at == "2026-01-02T00:00:00+00:00"
    assert entries[2].id not in {"rule_legacy_1", "rule_legacy_2"}
    assert entries[2].enabled is True


def test_empty_legacy_markdown_wins_over_metadata_left_by_interrupted_delete(tmp_path):
    (tmp_path / "RULES.md").write_text("", encoding="utf-8")
    (tmp_path / ".rules_meta.json").write_text(json.dumps({"entries": [
        {"id": "rule_deleted", "text": "这条已删除的规则不能重新生效。", "enabled": True},
    ]}), encoding="utf-8")

    assert "这条已删除的规则" not in build_system_prompt(memory_dir=tmp_path, skills=[])
    assert RulesStore(tmp_path).list_entries() == []
    backup = json.loads((tmp_path / ".rules-migration-v1.json").read_text())
    assert backup["rules_meta"][0]["id"] == "rule_deleted"


def test_deleted_rule_identity_is_not_reused_when_same_text_is_created(tmp_path):
    store = RulesStore(tmp_path)
    store.add("原来的规则", actor="web")
    deleted = store.list_entries()[0]
    old_version = store.version()

    assert store.remove(deleted.id, actor="cli")["ok"]
    restarted = RulesStore(tmp_path)
    assert restarted.add(deleted.text, actor="cli")["ok"]
    replacement = restarted.list_entries()[0]

    assert replacement.id != deleted.id
    assert restarted.replace(deleted.id, "旧草稿", actor="web", expected_version=old_version)["code"] == "conflict"
    assert restarted.replace(
        deleted.id, "旧草稿", actor="web", expected_version=restarted.version(),
    )["code"] == "not_found"
    assert restarted.list_entries() == [replacement]


def test_user_rules_prompt_order(tmp_path) -> None:
    RulesStore(tmp_path).add("禁止追涨停。", actor="user")

    prompt = build_system_prompt(memory_dir=tmp_path, skills=[])
    grounding_idx = prompt.index("## 数据真实性规则")
    rules_idx = prompt.index("<user-rules")
    assert grounding_idx < rules_idx
    assert "禁止追涨停。" in prompt
    assert "mutable-by=\"human-only\"" in prompt


def test_disabled_rule_keeps_identity_and_disabled_state_through_text_edits_and_restart(
    tmp_path,
) -> None:
    store = RulesStore(tmp_path)
    store.add("相同规则", actor="user")
    store.add("相同规则", actor="user")
    first, second = store.list_entries()
    assert first.id != second.id
    with pytest.raises(PermissionError):
        store.set_enabled(second.id, False, actor="agent")
    assert store.set_enabled(second.id, False, actor="web")["ok"]
    assert store.read_for_prompt() == first.text
    assert store.remove(first.id, actor="cli")["ok"]
    assert store.replace(second.id, "修改后的停用规则", actor="web")["ok"]

    restarted = RulesStore(tmp_path)
    retained = restarted.list_entries()
    assert len(retained) == 1
    assert retained[0].id == second.id
    assert retained[0].text == "修改后的停用规则"
    assert retained[0].enabled is False
    assert retained[0].created_at == second.created_at
    assert restarted.read_for_prompt() == ""
    assert "修改后的停用规则" not in build_system_prompt(memory_dir=tmp_path, skills=[])

    assert restarted.set_enabled(second.id, True, actor="web")["ok"]
    assert "修改后的停用规则" in build_system_prompt(memory_dir=tmp_path, skills=[])


def test_editing_rule_with_section_symbol_neither_splits_nor_steals_existing_id(
    tmp_path,
) -> None:
    store = RulesStore(tmp_path)
    store.add("规则 A", actor="user")
    store.add("规则 B", actor="user")
    rule_a, rule_b = store.list_entries()

    updated = store.replace(rule_a.id, "规则 A § 规则 B", actor="web")
    assert updated["ok"] is True

    after_section_edit = store.list_entries()
    assert [(item.id, item.text) for item in after_section_edit] == [
        (rule_a.id, "规则 A § 规则 B"),
        (rule_b.id, "规则 B"),
    ]

    duplicate_edit = store.replace(rule_a.id, "规则 B", actor="web")
    assert duplicate_edit["ok"] is True
    after_dup_edit = store.list_entries()
    assert [(item.id, item.text) for item in after_dup_edit] == [
        (rule_a.id, "规则 B"),
        (rule_b.id, "规则 B"),
    ]


def test_interrupted_atomic_replace_never_reactivates_disabled_rule_and_corrupt_ledger_fails_closed(
    tmp_path,
    monkeypatch,
) -> None:
    store = RulesStore(tmp_path)
    store.add("原停用规则", actor="user")
    entry = store.list_entries()[0]
    store.set_enabled(entry.id, False, actor="user")

    def interrupted_replace(_src, _dst):
        raise OSError("process interrupted before atomic rename")

    with monkeypatch.context() as context:
        context.setattr(os, "replace", interrupted_replace)
        with pytest.raises(OSError, match="process interrupted before atomic rename"):
            store.replace(entry.id, "改写后的停用规则", actor="web")

    restarted = RulesStore(tmp_path)
    assert restarted.list_entries()[0].text == "原停用规则"
    assert restarted.list_entries()[0].enabled is False
    assert restarted.read_for_prompt() == ""
    assert list(tmp_path.glob("*.tmp")) == []

    # Corrupting rules.json fails closed rather than defaulting rules to enabled or empty.
    (tmp_path / "rules.json").write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError, match="unreadable"):
        RulesStore(tmp_path).read_for_prompt()


def test_expected_version_rejects_concurrent_rule_mutations(tmp_path) -> None:
    store = RulesStore(tmp_path)
    created = store.add("初始规则", actor="web")
    stale_version = created["version"]
    entry_id = store.list_entries()[0].id

    toggled = store.set_enabled(entry_id, False, actor="cli")
    assert toggled["ok"] is True
    latest_version = toggled["version"]
    assert latest_version != stale_version

    conflict_edit = store.replace(
        entry_id,
        "过期的并发修改",
        actor="web",
        expected_version=stale_version,
    )
    assert conflict_edit == {
        "ok": False,
        "code": "conflict",
        "version": latest_version,
        "error": "Rules version mismatch",
    }
    assert store.list_entries()[0].text == "初始规则"
    assert store.list_entries()[0].enabled is False
