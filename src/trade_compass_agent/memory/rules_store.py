from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from trade_compass_agent.concurrency import file_transaction

PROMPT_RULE_SEPARATOR = "\n\n"
LEGACY_ENTRY_DELIMITER = "\n§\n"
RULES_SCHEMA_VERSION = 1
DEFAULT_RULES_CHAR_LIMIT = 4000
HUMAN_ACTORS = {"user", "web", "cli"}


@dataclass(frozen=True)
class RuleEntry:
    id: str
    text: str
    enabled: bool = True
    updated_by: str = "user"
    created_at: str = ""
    updated_at: str = ""
    content_hash: str = ""


class RulesStore:
    """Human-owned investment rules stored as structured entries in rules.json."""

    def __init__(self, memory_dir: Path, *, char_limit: int = DEFAULT_RULES_CHAR_LIMIT) -> None:
        self._dir = Path(memory_dir)
        self._rules_file = self._dir / "rules.json"
        self._legacy_md_file = self._dir / "RULES.md"
        self._legacy_meta_file = self._dir / ".rules_meta.json"
        self._migration_backup_file = self._dir / ".rules-migration-v1.json"
        self._lock_file = self._dir / ".rules.lock"
        self._char_limit = char_limit
        self._approval_receipts: dict[str, dict[str, str]] = {}
        self._dir.mkdir(parents=True, exist_ok=True)

    def transaction(self):
        return file_transaction(self._lock_file)

    def read_for_prompt(self) -> str:
        with self.transaction():
            _, entries = self._load_state()
            enabled_texts = [entry.text for entry in entries if entry.enabled]
            return PROMPT_RULE_SEPARATOR.join(enabled_texts).strip()

    def list_entries(self) -> list[RuleEntry]:
        with self.transaction():
            _, entries = self._load_state()
            return list(entries)

    def chars_used(self) -> int:
        with self.transaction():
            _, entries = self._load_state()
            return _entries_char_count(entries)

    @property
    def char_limit(self) -> int:
        return self._char_limit

    def version(self) -> str:
        with self.transaction():
            revision, entries = self._load_state()
            return _compute_version(revision, entries)

    def add(
        self,
        text: str,
        *,
        actor: str,
        expected_version: str | None = None,
        approval: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        self._require_human(actor)
        cleaned = text.strip()
        if not cleaned:
            return {"ok": False, "code": "invalid", "error": "Empty rule"}
        with self.transaction():
            revision, entries = self._load_state()
            current_version = _compute_version(revision, entries)
            if expected_version is not None and expected_version != current_version:
                return _conflict_result(current_version)
            existing_ids = {entry.id for entry in entries}
            entry_id = _allocate_entry_id(existing_ids)
            now = _now()
            candidate = [
                *entries,
                RuleEntry(
                    id=entry_id,
                    text=cleaned,
                    enabled=True,
                    updated_by=actor,
                    created_at=now,
                    updated_at=now,
                    content_hash=_content_hash(cleaned),
                ),
            ]
            return self._commit_entries(revision, candidate, approval=approval)

    def replace(
        self,
        entry_id: str,
        text: str,
        *,
        actor: str,
        expected_version: str | None = None,
        approval: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        self._require_human(actor)
        cleaned = text.strip()
        if not cleaned:
            return {"ok": False, "code": "invalid", "error": "Empty rule"}
        with self.transaction():
            revision, entries = self._load_state()
            current_version = _compute_version(revision, entries)
            if expected_version is not None and expected_version != current_version:
                return _conflict_result(current_version)
            for idx, entry in enumerate(entries):
                if entry.id == entry_id:
                    updated = list(entries)
                    updated[idx] = RuleEntry(
                        id=entry.id,
                        text=cleaned,
                        enabled=entry.enabled,
                        updated_by=actor,
                        created_at=entry.created_at,
                        updated_at=_now(),
                        content_hash=_content_hash(cleaned),
                    )
                    return self._commit_entries(revision, updated, approval=approval)
            return {"ok": False, "code": "not_found", "error": f"Rule not found: {entry_id}"}

    def set_enabled(
        self,
        entry_id: str,
        enabled: bool,
        *,
        actor: str,
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        self._require_human(actor)
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a boolean")
        with self.transaction():
            revision, entries = self._load_state()
            current_version = _compute_version(revision, entries)
            if expected_version is not None and expected_version != current_version:
                return _conflict_result(current_version)
            for idx, entry in enumerate(entries):
                if entry.id == entry_id:
                    if entry.enabled == enabled:
                        return {
                            "ok": True,
                            "entries": len(entries),
                            "chars_used": _entries_char_count(entries),
                            "limit": self._char_limit,
                            "version": current_version,
                        }
                    updated = list(entries)
                    updated[idx] = RuleEntry(
                        id=entry.id,
                        text=entry.text,
                        enabled=enabled,
                        updated_by=actor,
                        created_at=entry.created_at,
                        updated_at=_now(),
                        content_hash=entry.content_hash or _content_hash(entry.text),
                    )
                    return self._commit_entries(revision, updated, check_limit=False)
            return {"ok": False, "code": "not_found", "error": f"Rule not found: {entry_id}"}

    def remove(
        self,
        entry_id: str,
        *,
        actor: str,
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        self._require_human(actor)
        with self.transaction():
            revision, entries = self._load_state()
            current_version = _compute_version(revision, entries)
            if expected_version is not None and expected_version != current_version:
                return _conflict_result(current_version)
            kept = [entry for entry in entries if entry.id != entry_id]
            if len(kept) == len(entries):
                return {"ok": False, "code": "not_found", "error": f"Rule not found: {entry_id}"}
            return self._commit_entries(revision, kept, check_limit=False)

    def _commit_entries(
        self,
        previous_revision: int,
        entries: list[RuleEntry],
        *,
        check_limit: bool = True,
        approval: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        used = _entries_char_count(entries)
        if check_limit and used > self._char_limit:
            return {
                "ok": False,
                "code": "invalid",
                "error": f"Would exceed rules limit ({used}/{self._char_limit} chars).",
            }
        next_revision = previous_revision + 1
        if approval:
            owner, token = approval
            self._approval_receipts[owner] = {"token": token, "version": _compute_version(next_revision, entries)}
        self._write_ledger(next_revision, entries)
        return {
            "ok": True,
            "entries": len(entries),
            "chars_used": used,
            "limit": self._char_limit,
            "version": _compute_version(next_revision, entries),
        }

    def _load_state(self) -> tuple[int, list[RuleEntry]]:
        if self._rules_file.is_symlink():
            raise ValueError("Rules ledger cannot be a symlink")
        if self._rules_file.exists():
            if not self._rules_file.is_file():
                raise ValueError("Rules ledger path is not a regular file")
            return self._read_ledger()
        if self._legacy_md_file.exists() or self._legacy_meta_file.exists():
            return self._migrate_legacy()
        return 0, []

    def _read_ledger(self) -> tuple[int, list[RuleEntry]]:
        try:
            raw = self._rules_file.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(
                "Rules ledger is unreadable; restore a verified backup before continuing"
            ) from exc
        if not isinstance(payload, dict):
            raise ValueError("Rules ledger must be a JSON object")
        schema_version = payload.get("schema_version")
        if type(schema_version) is not int or schema_version != RULES_SCHEMA_VERSION:
            raise ValueError(f"Unsupported rules schema version: {schema_version!r}")
        revision = payload.get("revision", 0)
        if type(revision) is not int or revision < 0:
            raise ValueError("Rules ledger has an invalid revision")
        self._approval_receipts = payload.get("approval_receipts", {})
        if not isinstance(self._approval_receipts, dict):
            raise ValueError("Invalid rules approval receipts")
        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, list):
            raise ValueError("Rules ledger entries must be a list")

        seen_ids: set[str] = set()
        entries: list[RuleEntry] = []
        for item in raw_entries:
            if not isinstance(item, dict):
                raise ValueError("Rules ledger contains a non-object entry")
            entry_id = str(item.get("id", "")).strip()
            text = str(item.get("text", "")).strip()
            enabled = item.get("enabled", True)
            if not entry_id or not text:
                raise ValueError("Rules ledger entry requires non-empty id and text")
            if not isinstance(enabled, bool):
                raise ValueError("Rules ledger entry enabled flag must be a boolean")
            if entry_id in seen_ids:
                raise ValueError(f"Rules ledger contains duplicate entry id: {entry_id}")
            seen_ids.add(entry_id)
            entries.append(
                RuleEntry(
                    id=entry_id,
                    text=text,
                    enabled=enabled,
                    updated_by=str(item.get("updated_by", "user") or "user"),
                    created_at=str(item.get("created_at", "")),
                    updated_at=str(item.get("updated_at", "")),
                    content_hash=_content_hash(text),
                )
            )
        return revision, entries

    def _migrate_legacy(self) -> tuple[int, list[RuleEntry]]:
        if self._legacy_md_file.is_symlink() or self._legacy_meta_file.is_symlink():
            raise ValueError("Legacy rules files cannot be symlinks")
        has_legacy_md = self._legacy_md_file.is_file()
        raw_md = self._legacy_md_file.read_text(encoding="utf-8") if has_legacy_md else ""
        legacy_meta = self._load_legacy_meta()

        if not self._migration_backup_file.exists():
            self._atomic_write(
                self._migration_backup_file,
                json.dumps(
                    {
                        "RULES.md": raw_md,
                        "rules_meta": legacy_meta,
                        "migrated_at": _now(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
            )

        texts = [part.strip() for part in raw_md.split("§") if part.strip()]
        meta_by_hash: dict[str, list[dict[str, Any]]] = {}
        for item in legacy_meta:
            item_text = str(item.get("text", "")).strip()
            h = str(item.get("content_hash", "")) or (_content_hash(item_text) if item_text else "")
            if h:
                meta_by_hash.setdefault(h, []).append(item)

        matched_pairs: list[tuple[str, dict[str, Any] | None]] = []
        # Even empty Markdown is authoritative: the legacy writer replaced it before metadata.
        if has_legacy_md:
            for text in texts:
                bucket = meta_by_hash.get(_content_hash(text), [])
                matched_pairs.append((text, bucket.pop(0) if bucket else None))
        else:
            for item in legacy_meta:
                item_text = str(item.get("text", "")).strip()
                if item_text:
                    matched_pairs.append((item_text, item))

        used_ids: set[str] = set()
        entries: list[RuleEntry] = []
        # First pass reserves existing valid IDs so newly generated IDs never steal them.
        reserved_by_index: dict[int, str] = {}
        for idx, (_, meta) in enumerate(matched_pairs):
            if meta is None:
                continue
            candidate_id = str(meta.get("id", "")).strip()
            if candidate_id and candidate_id not in used_ids:
                used_ids.add(candidate_id)
                reserved_by_index[idx] = candidate_id

        for idx, (text, meta) in enumerate(matched_pairs):
            legacy_id = "rule_" + _content_hash(text)[:12]
            entry_id = reserved_by_index.get(idx)
            if entry_id is None:
                entry_id = _allocate_entry_id(used_ids) if legacy_id in used_ids else legacy_id
            used_ids.add(entry_id)
            if meta is not None:
                raw_enabled = meta.get("enabled", True)
                if not isinstance(raw_enabled, bool):
                    raise ValueError("Legacy rules metadata has a non-boolean enabled flag")
                enabled = raw_enabled
                updated_by = str(meta.get("updated_by", "user") or "user")
                created_at = str(meta.get("created_at", ""))
                updated_at = str(meta.get("updated_at", ""))
            else:
                enabled = True
                updated_by = "user"
                created_at = ""
                updated_at = ""
            entries.append(
                RuleEntry(
                    id=entry_id,
                    text=text,
                    enabled=enabled,
                    updated_by=updated_by,
                    created_at=created_at,
                    updated_at=updated_at,
                    content_hash=_content_hash(text),
                )
            )

        revision = 1 if (entries or raw_md.strip() or legacy_meta) else 0
        self._write_ledger(revision, entries)
        self._legacy_md_file.unlink(missing_ok=True)
        self._legacy_meta_file.unlink(missing_ok=True)
        return revision, entries

    def _load_legacy_meta(self) -> list[dict[str, Any]]:
        if not self._legacy_meta_file.exists():
            return []
        try:
            raw = json.loads(self._legacy_meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(
                "Legacy rules metadata is unreadable; restore a verified backup before continuing"
            ) from exc
        if isinstance(raw, list):
            if any(not isinstance(item, dict) for item in raw):
                raise ValueError("Legacy rules metadata contains an invalid entry")
            return list(raw)
        if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
            if any(not isinstance(item, dict) for item in raw["entries"]):
                raise ValueError("Legacy rules metadata contains an invalid entry")
            return list(raw["entries"])
        raise ValueError("Legacy rules metadata has an unsupported structure")

    def approval_receipt(self, owner: str, token: str) -> str | None:
        with self.transaction():
            self._load_state()
            receipt = self._approval_receipts.get(owner)
            return receipt["version"] if receipt and receipt["token"] == token else None

    def _write_ledger(self, revision: int, entries: list[RuleEntry]) -> None:
        payload = {
            "schema_version": RULES_SCHEMA_VERSION,
            "revision": revision,
            "entries": [asdict(entry) for entry in entries],
            **({"approval_receipts": self._approval_receipts} if self._approval_receipts else {}),
        }
        self._atomic_write(
            self._rules_file,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )

    def _require_human(self, actor: str) -> None:
        if actor not in HUMAN_ACTORS:
            raise PermissionError("User rules are human-owned and cannot be modified by agents")

    def _atomic_write(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise


def _entries_char_count(entries: list[RuleEntry]) -> int:
    if not entries:
        return 0
    return len(PROMPT_RULE_SEPARATOR.join(entry.text for entry in entries))


def _compute_version(revision: int, entries: list[RuleEntry]) -> str:
    state = [(entry.id, entry.text, entry.enabled) for entry in entries]
    digest = hashlib.sha256(
        json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"r{revision}-{digest}"


def _conflict_result(version: str) -> dict[str, Any]:
    return {
        "ok": False,
        "code": "conflict",
        "version": version,
        "error": "Rules version mismatch",
    }


def _allocate_entry_id(existing_ids: set[str]) -> str:
    candidate = "rule_" + uuid4().hex
    while candidate in existing_ids:
        candidate = "rule_" + uuid4().hex
    return candidate


def _content_hash(text: str) -> str:
    normalized = "\n".join(line.rstrip() for line in text.strip().splitlines())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
