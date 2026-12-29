from __future__ import annotations

import json
import sqlite3
import stat
import zipfile
from contextlib import closing
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from trade_compass_agent.recovery import (
    BackupValidationError,
    RecoveryError,
    RecoveryLayout,
    create_backup,
    current_recovery_layout,
    inspect_backup,
    plan_restore,
    restore_backup,
)


def _layout(tmp_path: Path) -> RecoveryLayout:
    root = tmp_path / "runtime"
    return RecoveryLayout(
        config_path=root / "config.yaml",
        env_path=root / ".env",
        mcp_path=root / "mcp.json",
        data_dir=root / "data",
        memory_dir=root / "memory",
        backup_dir=tmp_path / "backups",
    )


def _seed(layout: RecoveryLayout) -> None:
    layout.config_path.parent.mkdir(parents=True)
    layout.config_path.write_text("profile: local\n", encoding="utf-8")
    layout.env_path.write_text("SECRET=test-only\n", encoding="utf-8")
    layout.mcp_path.write_text('{"mcpServers": {}}\n', encoding="utf-8")
    layout.data_dir.mkdir()
    layout.memory_dir.mkdir()
    (layout.data_dir / "audit.jsonl").write_text('{"event": 1}\n', encoding="utf-8")
    (layout.memory_dir / "RULES.md").write_text("# Rules\n", encoding="utf-8")


@pytest.mark.parametrize("portable", [True, False])
@pytest.mark.parametrize("failure", [False, True])
def test_backup_finishes_wal_snapshot_or_rejects_it(tmp_path, monkeypatch, portable, failure):
    from trade_compass_agent.portability import create_portable_export

    layout = _layout(tmp_path)
    _seed(layout)
    save = create_portable_export if portable else create_backup
    source = layout.data_dir / "scheduler.db"
    output = tmp_path / "saved.zip"
    handles = []

    class Snapshot(sqlite3.Connection):
        closed = False

        def backup(self, destination, **options):
            # Retain both handles so their lifetime cannot depend on garbage collection.
            handles.extend((self, destination))
            if failure:
                raise sqlite3.OperationalError("snapshot unavailable")
            return super().backup(destination, **options)

        def close(self):
            super().close()
            self.closed = True

    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE bot_events (value TEXT)")
        writer.execute("INSERT INTO bot_events VALUES('已收到的判断')")
        writer.commit()
        assert Path(str(source) + "-wal").stat().st_size > 0
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", partial(sqlite3.connect, factory=Snapshot))
            if failure:
                with pytest.raises(RecoveryError, match="SQLite"):
                    save(output=output, layout=layout)
                assert not output.exists()
            else:
                save(output=output, layout=layout)
        assert handles and all(conn.closed for conn in handles)
        if not failure:
            with zipfile.ZipFile(output) as archive:
                db = archive.extract("data/scheduler.db", tmp_path / "restored")
            with closing(sqlite3.connect(db)) as restored:
                assert restored.execute("SELECT value FROM bot_events").fetchall() == [("已收到的判断",)]


def test_ordinary_non_sqlite_data_with_db_extension_remains_portable(tmp_path):
    layout = _layout(tmp_path)
    _seed(layout)
    (layout.data_dir / "private.db").write_bytes(b"plain text user record")
    with zipfile.ZipFile(create_backup(layout=layout).path) as archive:
        assert archive.read("data/private.db") == b"plain text user record"


@pytest.mark.parametrize("portable", [True, False])
def test_restore_cannot_detach_a_bot_transcript_or_revert_its_history(tmp_path, portable):
    from trade_compass_agent.bots.models import CreateBot, MessageInput
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.portability import create_portable_export, import_portable_export

    layout = _layout(tmp_path)
    _seed(layout)
    save, restore = ((create_portable_export, import_portable_export) if portable
                     else (create_backup, restore_backup))
    svc = BotService(layout.data_dir, layout.memory_dir)
    old = save(layout=layout).path
    bot = svc.create(CreateBot(request_id="first-owner", name="研究", instructions="核对假设"))
    svc.send(bot["id"], MessageInput(request_id="send-original", content="原始判断"))
    initial = save(layout=layout).path
    assert not restore(initial, layout=layout).conflicts
    svc.send(bot["id"], MessageInput(request_id="send-second", content="请核实反证"))
    now = save(layout=layout).path

    def files():
        return {f.relative_to(layout.data_dir): f.read_bytes() for f in layout.data_dir.rglob("*") if f.is_file()}

    baseline = files()
    for earlier in (old, initial):
        preview = restore(earlier, layout=layout)
        assert "data/scheduler.db" in preview.conflicts
        assert "原始判断" not in str(preview.conflicts)
        assert files() == baseline
        with pytest.raises(BackupValidationError, match="Bot"):
            restore(earlier, force=True, layout=layout)
        assert files() == baseline
    fresh = _layout(tmp_path/"other")
    assert restore(now, force=True, layout=fresh).recovery_backup
    other = BotService(fresh.data_dir, fresh.memory_dir)
    assert [m["content"] for m in other.snapshot(bot["id"])["messages"]] == ["原始判断", "请核实反证"]
    # Normal matched recovery remains usable when only the materialized body is missing.
    file = layout.data_dir/"agent_sessions"/(bot["main_session_id"]+".jsonl")
    file.unlink()
    restored = restore(now, force=True, layout=layout)
    assert restored.recovery_backup and file.read_bytes() == baseline[file.relative_to(layout.data_dir)]


@pytest.mark.parametrize("portable", [True, False])
def test_a_write_between_preview_and_staging_cannot_be_silently_reverted(tmp_path, monkeypatch, portable):
    from trade_compass_agent import recovery, portability
    from trade_compass_agent.bots.models import CreateBot, MessageInput
    from trade_compass_agent.bots.store import BotService

    layout = _layout(tmp_path)
    _seed(layout)
    service = BotService(layout.data_dir, layout.memory_dir)
    bot = service.create(CreateBot(request_id="before-save", name="研究", instructions="核对来源"))
    restore = portability.import_portable_export if portable else restore_backup
    snapshot = (portability.create_portable_export if portable else create_backup)(layout=layout)
    assert not restore(snapshot.path, layout=layout).conflicts

    def after_backup(**kw):
        recovery_point = create_backup(**kw)
        service.send(bot["id"], MessageInput(request_id="during-save", content="新增证据"))
        return recovery_point

    monkeypatch.setattr(portability if portable else recovery, "create_backup", after_backup)
    with pytest.raises(BackupValidationError, match="Bot"):
        restore(snapshot.path, force=True, layout=layout)
    assert [m["content"] for m in service.snapshot(bot["id"])["messages"]] == ["新增证据"]


def test_backup_has_manifest_checksums_and_owner_only_mode(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _seed(layout)

    summary = create_backup(layout=layout)
    inspected = inspect_backup(summary.path)

    assert inspected.file_count == 5
    assert set(inspected.roots) == {"config", "data", "env", "mcp", "memory"}
    assert stat.S_IMODE(summary.path.stat().st_mode) == 0o600
    with zipfile.ZipFile(summary.path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format_version"] == 1
        assert {item["archive_path"] for item in manifest["files"]} == {
            "config/config.yaml",
            "env/.env",
            "mcp/user.json",
            "data/audit.jsonl",
            "memory/RULES.md",
        }


def test_restore_preview_never_writes(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _seed(layout)
    backup = create_backup(layout=layout)
    (layout.data_dir / "audit.jsonl").write_text("new state\n", encoding="utf-8")

    plan = restore_backup(backup.path, layout=layout)

    assert plan.overwrite_count == 5
    assert plan.recovery_backup is None
    assert (layout.data_dir / "audit.jsonl").read_text(encoding="utf-8") == "new state\n"


def test_force_restore_preserves_new_files_and_creates_rollback(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _seed(layout)
    backup = create_backup(layout=layout)
    (layout.data_dir / "audit.jsonl").write_text("new state\n", encoding="utf-8")
    (layout.data_dir / "created-later.txt").write_text("keep me\n", encoding="utf-8")

    result = restore_backup(backup.path, force=True, layout=layout)

    assert (layout.data_dir / "audit.jsonl").read_text(encoding="utf-8") == '{"event": 1}\n'
    assert (layout.data_dir / "created-later.txt").read_text(encoding="utf-8") == "keep me\n"
    assert result.recovery_backup is not None
    rollback = inspect_backup(result.recovery_backup)
    assert rollback.file_count == 6


def test_checksum_tampering_is_rejected(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _seed(layout)
    backup = create_backup(layout=layout)
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(backup.path) as source, zipfile.ZipFile(tampered, "w") as target:
        for info in source.infolist():
            payload = source.read(info.filename)
            if info.filename == "data/audit.jsonl":
                payload = b"tampered\n"
            target.writestr(info, payload)

    with pytest.raises(BackupValidationError, match="checksum mismatch|size mismatch"):
        inspect_backup(tampered)


def test_path_traversal_is_rejected_before_planning(tmp_path: Path) -> None:
    archive = tmp_path / "unsafe.zip"
    manifest = {
        "format": "trade-compass-backup",
        "format_version": 1,
        "app_version": "test",
        "created_at": "2026-01-01T00:00:00+00:00",
        "files": [],
    }
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("manifest.json", json.dumps(manifest))
        target.writestr("../escape", "bad")

    with pytest.raises(BackupValidationError, match="Unsafe backup path"):
        plan_restore(archive, layout=_layout(tmp_path))


def test_symlink_is_rejected_instead_of_followed(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _seed(layout)
    outside = tmp_path / "outside-secret"
    outside.write_text("do not archive", encoding="utf-8")
    (layout.data_dir / "secret-link").symlink_to(outside)

    with pytest.raises(RecoveryError, match="symlink"):
        create_backup(layout=layout)


def test_backup_destination_cannot_be_inside_state(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _seed(layout)

    with pytest.raises(RecoveryError, match="inside runtime state"):
        create_backup(layout.data_dir / "backup.zip", layout=layout)


def test_backup_refuses_to_replace_an_existing_archive(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _seed(layout)
    existing = tmp_path / "existing.zip"
    existing.write_bytes(b"keep")

    with pytest.raises(RecoveryError, match="already exists"):
        create_backup(existing, layout=layout)

    assert existing.read_bytes() == b"keep"


def test_fresh_installed_restore_targets_user_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("TRADE_COMPASS_HOME", str(home))
    monkeypatch.delenv("TRADE_COMPASS_CONFIG", raising=False)
    monkeypatch.setattr("trade_compass_agent.recovery.is_source_checkout", lambda: False)
    monkeypatch.setattr(
        "trade_compass_agent.recovery.resolve_config_path",
        lambda: tmp_path / "read-only-package" / "default.yaml",
    )
    monkeypatch.setattr(
        "trade_compass_agent.recovery.load_app_config",
        lambda: SimpleNamespace(data_dir=home / "data", memory_dir=home / "memory"),
    )

    layout = current_recovery_layout()

    assert layout.config_path == home / "config.yaml"


def test_restore_reconciles_legacy_rules_archive_and_preserves_structured_rollback(
    tmp_path: Path,
) -> None:
    from trade_compass_agent.memory.rules_store import RulesStore

    layout = _layout(tmp_path)
    _seed(layout)
    (layout.memory_dir / "RULES.md").write_text("旧版规则", encoding="utf-8")
    legacy_backup = create_backup(layout=layout)

    # Upgrade and mutate rules into structured rules.json with a disabled rule.
    store = RulesStore(layout.memory_dir)
    migrated = store.list_entries()[0]
    assert migrated.text == "旧版规则"
    store.set_enabled(migrated.id, False, actor="web")
    store.add("升级后新增规则", actor="web")
    assert (layout.memory_dir / "rules.json").is_file()
    assert not (layout.memory_dir / "RULES.md").exists()

    ledger = layout.memory_dir / "rules.json"
    preview = restore_backup(legacy_backup.path, layout=layout)
    assert preview.removals == (("memory/rules.json", ledger),)
    assert ledger.is_file()
    assert store.read_for_prompt() == "升级后新增规则"

    # Applying the preview restores the old rules and backs up the current ledger.
    restored = restore_backup(legacy_backup.path, force=True, layout=layout)
    assert restored.recovery_backup is not None
    assert restored.removals == preview.removals
    assert not ledger.exists()
    assert RulesStore(layout.memory_dir).read_for_prompt() == "旧版规则"

    # Restoring the rollback archive restores structured rules.json with disabled rule still disabled.
    restore_backup(restored.recovery_backup, force=True, layout=layout)
    rolled_back = RulesStore(layout.memory_dir)
    assert rolled_back.read_for_prompt() == "升级后新增规则"
    assert [(e.text, e.enabled) for e in rolled_back.list_entries()] == [
        ("旧版规则", False),
        ("升级后新增规则", True),
    ]


@pytest.mark.parametrize("case", ["rolled", "retained", "channel", "version", "partial"])
def test_research_inbox_restore_requires_matching_proof_for_each_decision(tmp_path, case):
    from trade_compass_agent.domain import Notification
    from trade_compass_agent.ops.notifications import JsonNotificationStore

    layout = _layout(tmp_path)
    _seed(layout)
    store = JsonNotificationStore(layout.data_dir / "notifications.jsonl", max_records=100)
    keys = ["a" * 64, "b" * 64]
    event = "research-brief:" + ":".join(keys)
    channel = "bot:" + "1" * 32
    store.append(Notification(channel=channel, title="简报", message="结论"), event_id=event, once=True)
    original = store.path.read_bytes()
    if case == "retained":
        store.path.write_bytes(b"")
        store._receipts.rename(tmp_path / "saved.db")
        snapshot = create_backup(layout=layout)
        (tmp_path / "saved.db").rename(store._receipts)
    else:
        for i in range(100):
            store.append(Notification(channel="local", title="其他", message=str(i)))
        with closing(sqlite3.connect(store._receipts)) as db, db:
            if case == "channel":
                db.execute("UPDATE received SET channel='bot:other'")
            elif case == "version":
                db.execute("UPDATE received SET version='other'")
            elif case == "partial":
                db.execute("DELETE FROM received WHERE study=?", (keys[0],))
        snapshot = create_backup(layout=layout)
        store._receipts.unlink()
    store.path.write_bytes(original)
    preview = restore_backup(snapshot.path, layout=layout)
    if case in ("rolled", "retained"):
        assert not preview.conflicts
        restore_backup(snapshot.path, layout=layout, force=True)
        assert store.received_research(channel, set(keys)) == set(keys)
    else:
        assert preview.conflicts == ("data/notifications.jsonl",)
        assert store.path.read_bytes() == original


def test_staged_restore_rechecks_new_inbox_only_receipt(tmp_path, monkeypatch):
    from trade_compass_agent import recovery

    layout = _layout(tmp_path)
    _seed(layout)
    path = layout.data_dir / "notifications.jsonl"
    path.write_bytes(b"")
    old = create_backup(layout=layout)
    event = json.dumps(dict(channel="bot:test", event_id="bot-update:research-" + "d"*64,
                            title="研究", message="首次收件", severity="info"))

    def after_backup(**kwargs):
        saved = create_backup(**kwargs)
        path.write_text(event)
        return saved

    monkeypatch.setattr(recovery, "create_backup", after_backup)
    with pytest.raises(BackupValidationError, match="Bot"):
        restore_backup(old.path, layout=layout, force=True)
    assert path.read_text() == event
