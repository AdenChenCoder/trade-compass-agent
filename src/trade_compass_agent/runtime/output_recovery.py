"""Recover interrupted interactive replies without replaying tools."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from trade_compass_agent.llm.providers import ChatMessage


@dataclass
class TextContinuation:
    text: str = ""
    no_progress: int = 0

    def add(self, content: str) -> str:
        previous = self.text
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
        return [
            ChatMessage(role="assistant", content=self.text),
            ChatMessage(role="user", content=(
                "续写刚才因输出上限中断的答复。以上正文是已经保存的部分。"
                "从紧接其后的内容开始，只返回新增正文。"
                "不要重写已有段落、标题或列表项，也不要重新编号。"
                "沿用原问题和证据，写完后正常结束。"
            )),
        ]


@dataclass(frozen=True)
class OutputCheckpoint:
    path: Path
    binding: str

    @classmethod
    def scoped(cls, directory: Path, key: str, binding: str):
        from hashlib import sha256

        return cls(directory / "output_recovery" / (sha256(key.encode()).hexdigest() + ".json"), binding)

    def save(self, text: str) -> None:
        import json

        from trade_compass_agent.concurrency import atomic_write

        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps({"binding": self.binding, "text": text}, ensure_ascii=False))

    def load(self) -> str:
        import json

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
