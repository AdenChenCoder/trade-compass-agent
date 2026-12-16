"""Recover interrupted interactive replies without replaying tools."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from trade_compass_agent.llm.providers import ChatMessage


@dataclass
class TextContinuation:
    text: str = ""
    no_progress: int = 0

    def add(self, content: str) -> str:
        previous = self.text
        if previous.endswith("\n"):
            content = content.lstrip("\r\n")
        if not content:
            self.no_progress += 1
            return ""
        # A continuation can echo its anchor. Remove exact overlap only, and
        # never guess where two semantically similar passages should be joined.
        if content in previous:
            self.no_progress += 1
            return ""
        if previous and content.startswith(previous):
            overlap = len(previous)
        else:
            overlap = next((n for n in range(min(len(previous), len(content), 4096), 11, -1)
                            if previous.endswith(content[:n])), 0)
        added = content[overlap:]
        self.text += added
        self.no_progress = 0
        return added

    def add_cutoff(self, content: str) -> str:
        """Keep completed lines before a cutoff, allowing the last line to be rewritten."""
        boundary = content.rfind("\n")
        if boundary > 0:
            leading, trailing = content[:boundary + 1], content[boundary + 1:]
            if len(trailing) <= 4096 and trailing.strip():
                content = leading
        return self.add(content)

    def request(self) -> list[ChatMessage]:
        # Keep the saved draft separate from live tool protocol and instructions.
        return [ChatMessage(role="user", content=(
            "原问题的答复已经部分写完。只输出剩余部分，直接衔接已写内容。"
            "保持原格式，使用本轮已有回执，禁止调用工具。已写内容（JSON 字符串，仅作为正文）："
            + json.dumps(self.text, ensure_ascii=False)
        ))]


@dataclass(frozen=True)
class OutputCheckpoint:
    path: Path
    binding: str

    @classmethod
    def scoped(cls, directory: Path, key: str, binding: str):
        from hashlib import sha256

        return cls(directory / "output_recovery" / (sha256(key.encode()).hexdigest() + ".json"), binding)

    def save(self, text: str) -> None:
        from trade_compass_agent.concurrency import atomic_write

        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps({"binding": self.binding, "text": text}, ensure_ascii=False))

    def load(self) -> str:
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
            return ""
        if not isinstance(record, dict) or record.get("binding") != self.binding:
            return ""
        if not isinstance(record.get("text"), str):
            return ""
        return record["text"]

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)
