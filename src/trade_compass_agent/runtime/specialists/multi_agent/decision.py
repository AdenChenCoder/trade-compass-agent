"""A research conclusion is distinct from an emitted signal or an order."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from trade_compass_agent.domain.signals import SignalRating, TradingSignal


class ResearchDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)

    status: Literal["completed", "needs_review"]
    rating: SignalRating | None = None
    confidence: float | None = Field(default=None, ge=0, le=1, strict=True)
    reasoning: str = Field(min_length=1)
    entry_price: float | None = Field(default=None, gt=0, strict=True)
    stop_loss: float | None = Field(default=None, gt=0, strict=True)
    target_price: float | None = Field(default=None, gt=0, strict=True)

    @model_validator(mode="after")
    def validate_conclusion(self) -> ResearchDecision:
        if self.status == "completed":
            if self.rating is None or self.confidence is None:
                raise ValueError("A completed conclusion requires a rating and confidence")
        elif any(value is not None for value in (
            self.rating, self.confidence, self.entry_price, self.stop_loss, self.target_price,
        )):
            raise ValueError("An unresolved conclusion cannot carry a directional rating or prices")
        return self

    def to_signal(self, symbol: str) -> TradingSignal | None:
        """Create an in-memory candidate; never publish it to the signal ledger."""
        if self.status != "completed":
            return None
        entry, stop, target = self.entry_price, self.stop_loss, self.target_price
        rr = round((target - entry) / (entry - stop), 2) if entry and stop and target and entry != stop else None
        return TradingSignal(
            symbol=symbol, rating=self.rating, confidence=self.confidence,
            entry_price=entry, stop_loss=stop, target_price=target, risk_reward_ratio=rr,
            reasoning=self.reasoning, source_specialist="debate_team",
            source_tools=["multi_agent_debate"],
        )

    def render(self) -> str:
        if self.status == "needs_review":
            return f"**结论：暂不能形成有效判断，需复核。**\n\n{self.reasoning}"
        fields = [f"**Final Rating**: {self.rating.value}", f"**Confidence**: {self.confidence:g}"]
        for label, value in (("Entry Price", self.entry_price), ("Stop Loss", self.stop_loss),
                             ("Target Price", self.target_price)):
            fields.append(f"**{label}**: {value:g}" if value is not None else f"**{label}**: N/A")
        return "\n".join([*fields, f"**Reasoning**: {self.reasoning}"])


def review_decision(reason: str) -> ResearchDecision:
    return ResearchDecision(status="needs_review", reasoning=reason)


def parse_research_decision(output: str) -> ResearchDecision:
    text = output.strip()
    if not text:
        return review_decision("最终判断未返回内容。")
    # Accept a single fenced JSON object, but never extract a convenient object
    # from surrounding prose or fall back to word spotting after invalid JSON.
    fence = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, flags=re.S | re.I)
    if fence:
        text = fence.group(1).strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text, object_pairs_hook=_unique_keys)
            if payload.get("incomplete_reason") or payload.get("error"):
                return review_decision(str(payload.get("incomplete_reason") or payload["error"]))
            return ResearchDecision.model_validate(payload)
        except (ValueError, TypeError, AttributeError, ValidationError):
            return review_decision("最终判断的格式或字段无效，未采用其中的评级。")
    try:
        return ResearchDecision.model_validate(_legacy_fields(text))
    except (ValueError, ValidationError):
        return review_decision("未取得唯一、完整的最终评级和置信度，不能据此形成交易判断。")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field: {key}")
        result[key] = value
    return result


def _legacy_fields(text: str) -> dict:
    """Strict compatibility for the previous, explicitly labelled PM format."""
    values = {}
    names = {"final rating": "rating", "confidence": "confidence", "entry price": "entry_price",
             "stop loss": "stop_loss", "target price": "target_price", "reasoning": "reasoning"}
    for line in text.splitlines():
        match = re.fullmatch(
            r"\s*(?:\*\*)?(Final Rating|Confidence|Entry Price|Stop Loss|Target Price|Reasoning)"
            r"(?:\*\*)?\s*:\s*(.*?)\s*", line, flags=re.I,
        )
        if not match:
            if line.strip():
                if "reasoning" not in values or "```" in line:
                    raise ValueError("unlabelled or quoted conclusion")
                values["reasoning"] += "\n" + line
            continue
        key, value = names[match[1].lower()], match[2]
        if key in values:
            raise ValueError(f"duplicate field: {key}")
        if key == "rating":
            value = value.lower()
        elif key != "reasoning":
            value = None if value.upper() == "N/A" else float(value)
        values[key] = value
    return {"status": "completed", **values}
