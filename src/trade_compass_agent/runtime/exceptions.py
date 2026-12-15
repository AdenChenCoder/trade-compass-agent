from __future__ import annotations

from datetime import datetime


class AgentUnavailableError(Exception):
    """Raised when the agent runtime cannot run because LLM is required but unavailable."""

    status_code: int = 503

    def __init__(self, message: str, *, status_code: int = 503) -> None:
        super().__init__(message)
        self.status_code = status_code


class AgentTurnError(Exception):
    """Raised when an agent turn fails due to runtime or upstream errors."""

    status_code: int = 502

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class ModelResponseTimeout(AgentTurnError, TimeoutError):
    """The provider failed to return a response within its operation budget."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"LLM request failed: {detail}", status_code=504)


class LLMIncompleteResponseError(AgentTurnError):
    """A completed generation contained no final answer or executable tool call."""


class ModelRateLimited(AgentTurnError):
    """The model service supplied a future recovery time."""

    def __init__(self, until: datetime, *, provider: str, model: str = "") -> None:
        super().__init__("模型额度暂时受限，等待恢复。")
        self.until = until
        self.provider = provider
        self.model = model


class LLMOutputLimitError(AgentTurnError):
    """Safe generation metadata without retaining partial/private model output."""

    def __init__(self, message: str = "模型已达到输出上限，未完成本轮结果", *,
                 output_limit: int | None = None, final_content_chars: int = 0, reasoning_started: bool = False) -> None:
        super().__init__(message)
        self.output_limit = output_limit
        self.final_content_chars = final_content_chars
        self.reasoning_started = reasoning_started


class TruncatedToolCallError(LLMOutputLimitError):
    """The provider cut off a tool batch before dispatch."""


class AttachmentInputError(AgentTurnError):
    """An attachment cannot be supplied as actual model evidence."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=422)


class LLMContextBudgetError(AgentTurnError):
    """The request cannot fit the loaded model without losing supplied evidence."""


class TurnInterruptedError(Exception):
    """Raised when a turn is cancelled via the turn control registry."""

    def __init__(self, partial: str = "") -> None:
        self.partial = partial
        super().__init__("turn interrupted")
