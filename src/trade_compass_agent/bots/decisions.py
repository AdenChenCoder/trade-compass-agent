"""Human-owned Decision Records ('我的决定') and Do-Not-Do list ('不做清单').

Priority equals global human rules (RULES.md). Agents and Bots may only propose
candidates via Attention cards; only authenticated human actors may persist writes.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from trade_compass_agent.concurrency import atomic_write, file_transaction

HUMAN_ACTORS = frozenset({"user", "web", "mobile_pwa", "cli"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DecisionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    kind: Literal["standing_decision", "do_not_do"] = "standing_decision"
    scope_type: Literal["global", "symbol", "responsibility", "action_category", "attention_key"] = "global"
    scope_value: str = Field(default="", max_length=160)
    user_quote: str = Field(min_length=1, max_length=2000)
    origin_attention_id: str | None = Field(default=None, max_length=80)
    enabled: bool = True

    @field_validator("user_quote")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("决定内容不能为空白")
        return stripped

    @field_validator("scope_value")
    @classmethod
    def _trim_scope(cls, value: str) -> str:
        return value.strip()


class DecisionCreateInput(DecisionSpec):
    request_id: str = Field(min_length=8, max_length=128)


class DecisionUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=8, max_length=128)
    expected_revision: int = Field(ge=1)
    user_quote: str | None = Field(default=None, min_length=1, max_length=2000)
    enabled: bool | None = None


class DecisionRemoveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=8, max_length=128)
    expected_revision: int = Field(ge=1)


class DecisionStore:
    """Durable human-authored decisions stored in memory_dir/DECISIONS.json."""

    def __init__(self, memory_dir: Path, *, committed_cards: Callable[[dict[str, str]], dict[str, str]] | None = None) -> None:
        self._dir = Path(memory_dir)
        self._path = self._dir / "DECISIONS.json"
        self._lock_path = self._dir / ".decisions.lock"
        self._committed_cards = committed_cards
        self._dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _require_human(actor: str) -> None:
        if actor not in HUMAN_ACTORS:
            raise PermissionError(f"决定记录仅允许用户本人写入，拒绝执行方: {actor}")

    def _load_raw(self) -> dict:
        if not self._path.exists():
            return {"schema_version": 1, "records": [], "commands": {}}
        raw = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"schema_version": 1, "records": [], "commands": {}}
        raw.setdefault("schema_version", 1)
        raw.setdefault("records", [])
        raw.setdefault("commands", {})
        return raw

    def _save_raw(self, data: dict) -> None:
        atomic_write(self._path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    def _recover(self, *, require_promotion: bool = False) -> dict:
        with file_transaction(self._lock_path):
            data = self._load_raw()
        drafts = data.get("card_drafts", {})
        if not drafts or self._committed_cards is None:
            return data
        # Never wait on the Bot database while holding the memory lock.
        confirmed = self._committed_cards({card: draft["record"]["id"] for card, draft in drafts.items()})
        if not confirmed:
            return data
        with file_transaction(self._lock_path):
            data = self._load_raw()
            drafts = data.get("card_drafts", {})
            changed = False
            for card_id, decision_id in confirmed.items():
                draft = drafts.get(card_id)
                if draft and draft["record"]["id"] == decision_id:
                    data["records"].append(drafts.pop(card_id)["record"])
                    changed = True
            if changed:
                if not drafts:
                    data.pop("card_drafts")
                try:
                    self._save_raw(data)
                except OSError:
                    # The draft and the matching card receipt are already
                    # durable. Reads can use the confirmed record until repair.
                    if require_promotion:
                        raise
        return data

    def recover_card_decisions(self) -> None:
        self._recover()

    def list_records(self, *, include_disabled: bool = True) -> list[dict]:
        records = self._recover()["records"]
        if not include_disabled:
            records = [r for r in records if r.get("enabled", True) and r.get("state", "active") == "active"]
        else:
            records = [r for r in records if r.get("state", "active") == "active"]
        records.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
        return records

    @staticmethod
    def _new_record(payload: dict, actor: str, stamp: str) -> dict:
        return {
            "id": uuid4().hex, "revision": 1, "state": "active", "actor": actor,
            "created_at": stamp, "updated_at": stamp, **payload,
        }

    def stage_card_decision(self, spec: DecisionSpec, *, actor: str, request_id: str, stamp: str) -> dict:
        """Keep the intended decision out of reads until the original card commits."""
        self._require_human(actor)
        payload = DecisionSpec.model_validate(spec.model_dump()).model_dump(mode="json")
        card_id = payload["origin_attention_id"]
        if card_id is None:
            raise ValueError("卡片决定缺少原确认卡")
        with file_transaction(self._lock_path):
            data = self._load_raw()
            drafts = data.setdefault("card_drafts", {})
            if (draft := drafts.get(card_id)) and draft["request_id"] == request_id:
                if any(draft["record"][key] != value for key, value in payload.items()):
                    raise ValueError("同一请求编号不能提交不同的决定内容")
            record = self._new_record(payload, actor, stamp)
            drafts[card_id] = {"request_id": request_id, "record": record}
            self._save_raw(data)
            return record

    def add(self, spec: DecisionSpec, *, actor: str, request_id: str | None = None) -> dict:
        self._require_human(actor)
        validated = DecisionSpec.model_validate(spec.model_dump())
        digest_payload = validated.model_dump(mode="json")
        with file_transaction(self._lock_path):
            data = self._load_raw()
            if request_id and request_id in data["commands"]:
                saved_cmd = data["commands"][request_id]
                if saved_cmd.get("payload") != digest_payload:
                    raise ValueError("同一请求编号不能提交不同的决定内容")
                return saved_cmd["result"]
            record = self._new_record(digest_payload, actor, _now())
            data["records"].append(record)
            if request_id:
                data["commands"][request_id] = {"payload": digest_payload, "result": record}
            self._save_raw(data)
            return record

    def update(
        self,
        record_id: str,
        *,
        expected_revision: int,
        actor: str,
        user_quote: str | None = None,
        enabled: bool | None = None,
        request_id: str | None = None,
    ) -> dict:
        self._require_human(actor)
        self._recover(require_promotion=True)
        cmd_payload = {
            "op": "update",
            "id": record_id,
            "expected_revision": expected_revision,
            "user_quote": user_quote,
            "enabled": enabled,
        }
        with file_transaction(self._lock_path):
            data = self._load_raw()
            if request_id and request_id in data["commands"]:
                saved_cmd = data["commands"][request_id]
                if saved_cmd.get("payload") != cmd_payload:
                    raise ValueError("同一请求编号不能提交不同的修改内容")
                return saved_cmd["result"]
            for idx, record in enumerate(data["records"]):
                if record["id"] == record_id and record.get("state", "active") == "active":
                    if record["revision"] != expected_revision:
                        raise ValueError("决定记录已更新，请刷新后再试")
                    if user_quote is not None:
                        stripped = user_quote.strip()
                        if not stripped:
                            raise ValueError("决定内容不能为空白")
                        record["user_quote"] = stripped
                    if enabled is not None:
                        record["enabled"] = bool(enabled)
                    record["revision"] += 1
                    record["actor"] = actor
                    record["updated_at"] = _now()
                    data["records"][idx] = record
                    if request_id:
                        data["commands"][request_id] = {"payload": cmd_payload, "result": record}
                    self._save_raw(data)
                    return record
        raise KeyError(f"找不到决定记录: {record_id}")

    def remove(self, record_id: str, *, expected_revision: int, actor: str, request_id: str | None = None) -> dict:
        self._require_human(actor)
        self._recover(require_promotion=True)
        cmd_payload = {"op": "remove", "id": record_id, "expected_revision": expected_revision}
        with file_transaction(self._lock_path):
            data = self._load_raw()
            if request_id and request_id in data["commands"]:
                saved_cmd = data["commands"][request_id]
                if saved_cmd.get("payload") != cmd_payload:
                    raise ValueError("同一请求编号不能提交不同的删除请求")
                return saved_cmd["result"]
            for idx, record in enumerate(data["records"]):
                if record["id"] == record_id and record.get("state", "active") == "active":
                    if record["revision"] != expected_revision:
                        raise ValueError("决定记录已更新，请刷新后再试")
                    record["state"] = "removed"
                    record["enabled"] = False
                    record["revision"] += 1
                    record["actor"] = actor
                    record["updated_at"] = _now()
                    data["records"][idx] = record
                    if request_id:
                        data["commands"][request_id] = {"payload": cmd_payload, "result": record}
                    self._save_raw(data)
                    return record
        raise KeyError(f"找不到决定记录: {record_id}")

    def match_suppression(
        self,
        *,
        attention_kind: str,
        dedupe_key: str = "",
        symbol: str = "",
        responsibility_id: str = "",
        action_category: str = "",
    ) -> dict | None:
        """Return a matching active human decision that suppresses nagging the user."""
        active = self.list_records(include_disabled=False)
        candidates = {
            ("global", ""),
            ("action_category", attention_kind),
        }
        if dedupe_key:
            candidates.add(("attention_key", dedupe_key))
        if symbol:
            candidates.add(("symbol", symbol))
        if responsibility_id:
            candidates.add(("responsibility", responsibility_id))
        if action_category:
            candidates.add(("action_category", action_category))

        # Explicit do_not_do takes precedence over standing_decision.
        for target_kind in ("do_not_do", "standing_decision"):
            for record in active:
                if record.get("kind") != target_kind:
                    continue
                pair = (record.get("scope_type", "global"), record.get("scope_value", ""))
                if pair in candidates:
                    # Order execution requires explicit per-order approval unless autonomous
                    # trading is enabled; standing_decision never silently auto-executes trades.
                    if attention_kind == "order_card" and target_kind == "standing_decision":
                        continue
                    return record
        return None


def build_decisions_block(memory_dir: Path, *, char_limit: int = 2000, store: DecisionStore | None = None) -> str:
    """Format active human Decision Records & Do-Not-Do list for prompt injection."""
    records = (store or DecisionStore(memory_dir)).list_records(include_disabled=False)
    if not records:
        return ""
    standing = [r for r in records if r.get("kind") == "standing_decision"]
    blocked = [r for r in records if r.get("kind") == "do_not_do"]
    lines: list[str] = ["\n## 用户已确认的决定与不做清单（优先级等同人类规则，同一事项不再重复追问）"]
    if blocked:
        lines.append("### 不做清单（禁止提议或执行）")
        for item in blocked:
            scope = f"[{item['scope_type']}:{item['scope_value']}] " if item.get("scope_value") else ""
            lines.append(f"- {scope}{item['user_quote']}")
    if standing:
        lines.append("### 我的决定（既定方针）")
        for item in standing:
            scope = f"[{item['scope_type']}:{item['scope_value']}] " if item.get("scope_value") else ""
            lines.append(f"- {scope}{item['user_quote']}")
    text = "\n".join(lines)
    return text[:char_limit]
