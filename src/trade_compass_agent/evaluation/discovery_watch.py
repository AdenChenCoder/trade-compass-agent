"""Advance frozen discovery comparisons, one historical cutoff at a time."""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from trade_compass_agent.config import load_app_config
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_replay import (
    Comparison, PeerQuestion, ReplayCase, Screening, _SYSTEM, _ids_valid, replay,
)
from trade_compass_agent.llm.providers import (
    ChatMessage, check_execution_active, create_chat_client, llm_request_deadline,
)

LIMIT = 3


class Scenario(BaseModel):
    """Two mutually exclusive states, with terminal values per share."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)
    driver: str = Field(min_length=1)
    horizon: AwareDatetime
    currency: str = Field(min_length=1)
    spot: Decimal = Field(gt=0)
    favorable: Decimal = Field(ge=0)
    stress: Decimal = Field(ge=0)
    probability: Decimal | None = Field(default=None, ge=0, le=1)
    basis: str = Field(min_length=1)

    @model_validator(mode="after")
    def valid_order(self):
        if self.favorable < self.stress:
            raise ValueError("reversed scenario values")
        return self


def valuation(rows, subjects, cutoff):
    """Only compare same-date, same-driver assumptions. Missing is not zero."""
    legs = []
    gaps = []
    for subject in subjects:
        matches = [r for r in rows if r.subject == subject and r.kind == "document"
                   and r.tool == "valuation_scenario"]
        if len(matches) != 1:
            gaps.append({"subject": subject, "reason": "ambiguous" if matches else "missing"})
            continue
        row = matches[0]
        scenario = Scenario.model_validate(row.payload)
        if scenario.horizon <= cutoff:
            gaps.append({"subject": subject, "reason": "expired"})
        legs.append((row, scenario))
    if gaps:
        return {"status": "unavailable", "gaps": gaps}
    keys = {(r.observed_at, s.driver, s.horizon, s.currency) for r, s in legs}
    if len(keys) != 1:
        return {"status": "incompatible"}
    probabilities = {s.probability for _, s in legs}
    probability = next(iter(probabilities)) if len(probabilities) == 1 else None
    result = []
    for row, scenario in legs:
        up = (scenario.favorable / scenario.spot - 1) * 100
        stress = (scenario.stress / scenario.spot - 1) * 100
        leg = {"subject": row.subject, "receipt": row.id, "favorable_pct": str(round(up, 4)),
               "stress_pct": str(round(stress, 4))}
        if probability is not None:
            leg["weighted_pct"] = str(round(stress + probability * (up - stress), 4))
        result.append(leg)
    differences = {key.replace("_pct", "_pp"): str(Decimal(result[1][key]) - Decimal(result[0][key]))
                   for key in ("favorable_pct", "stress_pct", "weighted_pct") if key in result[0]}
    return {"status": "comparable" if probability is not None else "probability_gap",
            "legs": result, "peer_minus_holding": differences,
            "probability": str(probability) if probability is not None else None}


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["wait", "close", "review"]
    explanation: str = Field(min_length=1)
    counterevidence: str = Field(min_length=1)
    next_check: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=2)


_PROMPT = """继续核实持仓和同向候选的相对机会。prior 和 question 是待核实判断，只有 receipts 是事实来源。
valuation 为程序计算的两种假设情景价格回报，非预测，未计分红费用。只用当期可见资料。
解释当前价格是否消化了优势，分别核对兑现条件、压力损失和估值依据。指出相对上次判断改变的原因。
禁止自行补概率、把敏感度当上涨空间、交易建议或推送。资料缺失或口径不齐时不可排名。
返回 {"decision":"wait","explanation":"结论和限制","counterevidence":"反证及新增风险",
"next_check":"下一条可改变结论的具体资料或结案理由","evidence":["回执ID"]}。
evidence 引用双方依据，引用所有参与计算的估值回执。等相关新证据用 wait，证伪或优势消失用 close，
仅当 valuation.status 为 comparable 且候选加权回报更高、证据支持进一步人工复核时用 review。close 和 review 停止该题。"""


def _topics(seed, case):
    screen = Screening.model_validate(seed["screening"])
    question = PeerQuestion.model_validate(seed["follow_up"])
    peers = Comparison.model_validate(seed["comparison"]).peers
    if seed["status"] != "evaluated" or not screen.selection or seed["model"]["provider"] != "codex":
        raise ValueError("expected a completed Codex exploration")
    holding = screen.selection.subject
    start = ReplayCase(as_of=seed["view"]["as_of"], receipts=case.receipts)
    frozen = replay(start)
    if (start.as_of > case.as_of or frozen["snapshot_hash"] != seed["snapshot_hash"]
            or frozen["view"] != seed["view"]):
        raise ValueError("seed snapshot mismatch")
    original = {r.id: r for r in start.snapshot()}
    reads = seed["reads"] + seed["additional_reads"]
    ids = [r["id"] for r in reads]
    if (ids != screen.selection.request + question.request or not _ids_valid(ids, set(original))
            or any(original[r["id"]].model_dump(mode="json") != r or r["kind"] != "document" for r in reads)
            or not any(r["subject"] == holding for r in reads)
            or not any(r.subject == holding and r.kind == "portfolio" for r in original.values())
            or sorted(question.candidates) != sorted(p.subject for p in peers)
            or not _ids_valid(question.candidates, {r.subject for r in original.values()} - {holding})):
        raise ValueError("invalid exploration lineage")
    for peer in peers:
        if peer.direction != "aligned":
            continue
        if (not _ids_valid(peer.evidence, {k for k, r in original.items()
                                              if r.subject == peer.subject and (r.kind != "document" or k in ids)})
                or not set(ids).intersection(peer.evidence)):
            raise ValueError("missing peer evidence")
        yield start, holding, peer.subject, question.question, set(ids)


def _visible(case, start, subjects, read):
    # Include corrections of previously read receipts, never expose old unread bodies.
    eligible = set(read)
    for r in sorted(case.receipts, key=lambda r: r.available_at):
        if r.available_at > start.as_of or r.supersedes in eligible:
            eligible.add(r.id)
    return [r for r in case.snapshot() if r.subject in subjects and (r.kind != "document" or r.id in eligible)]


def _assess(packet, rows, config, factory):
    with TemporaryDirectory(prefix="watch-") as tmp, llm_request_deadline(time.monotonic() + 180):
        check_execution_active()
        client = factory(replace(config, data_dir=Path(tmp) / "data", memory_dir=Path(tmp) / "memory"))
        messages = [ChatMessage("system", _SYSTEM + "\n" + _PROMPT),
                    ChatMessage("user", json.dumps(packet, sort_keys=True, ensure_ascii=False))]
        reply = client.complete(messages, tools=[])
        check_execution_active()
    record = {"provider": reply.provider, "model": reply.model, "output": reply.content,
              "input_hash": _hash([m.content for m in messages])}
    if reply.provider != "codex" or reply.model != config.llm.model:
        return {"status": "execution_failed", "cause": "wrong_model"}
    try:
        if reply.tool_calls or reply.incomplete_reason or not reply.content:
            raise ValueError
        answer = Assessment.model_validate_json(reply.content)
    except ValueError:
        return {"status": "incomplete", "call": record}
    facts = packet["valuation"]
    cited = set(answer.evidence)
    if (not _ids_valid(answer.evidence, {r.id for r in rows})
            or {r.subject for r in rows if r.id in cited} != set(packet["subjects"])
            or not {leg["receipt"] for leg in facts.get("legs", [])} <= cited
            or (answer.decision == "review" and (facts["status"] != "comparable"
                or Decimal(facts["peer_minus_holding"]["weighted_pp"]) <= 0))):
        return {"status": "unsupported", "call": record}
    return {"status": answer.decision, "call": record, "assessment": answer.model_dump()}


def _advance(case, seed, topic, journal, config, factory):
    start, holding, peer, question, read = topic
    subjects = [holding, peer]
    folder = journal / _hash([seed["snapshot_hash"], subjects, question])
    previous = None
    count = 0
    for path in sorted(folder.glob("*.json")):
        event = json.loads(path.read_text(encoding="utf-8"))
        if event["seed_hash"] != _hash(seed):
            raise ValueError("different seed in journal")
        then = datetime.fromisoformat(event["as_of"])
        if case.as_of < then:
            raise ValueError("cannot replay backwards in this journal")
        history = ReplayCase(as_of=then, receipts=case.receipts)
        if replay(history)["snapshot_hash"] != event["snapshot_hash"]:
            raise ValueError("prior evidence changed")
        if event["status"] != "wait":
            return {"subjects": subjects, "status": "stopped", "last": event["status"]}
        previous = event
        count += 1
    if count >= LIMIT:
        return {"subjects": subjects, "status": "budget_exhausted"}
    rows = _visible(case, start, subjects, read)
    receipts = [r.model_dump(mode="json") for r in rows]
    facts = valuation(rows, subjects, case.as_of)
    if previous and receipts == previous["packet"]["receipts"] and facts == previous["packet"]["valuation"]:
        return {"subjects": subjects, "status": "unchanged"}
    position = [r for r in rows if r.kind == "portfolio" and r.subject == holding]
    if position != [r for r in start.snapshot() if r.kind == "portfolio" and r.subject == holding]:
        return {"subjects": subjects, "status": "reselect"}
    packet = {"as_of": case.as_of.isoformat(), "subjects": subjects, "question": question,
              "prior": previous["assessment"] if previous else seed["comparison"]["next_check"],
              "receipts": receipts, "valuation": facts}
    if config is None:
        return {"subjects": subjects, "status": "preview", "packet": packet}
    event = {"subjects": subjects, "packet": packet, "seed_hash": _hash(seed),
             "snapshot_hash": replay(case)["snapshot_hash"], "as_of": packet["as_of"],
             "review_status": "not_reviewed"}
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{count:03d}.json"
    # Reserve before the external call. A crash leaves an explicit unknown outcome.
    with path.open("x", encoding="utf-8") as stream:
        json.dump({**event, "status": "pending"}, stream, ensure_ascii=False)
    try:
        event.update(_assess(packet, rows, config, factory))
    except Exception as exc:
        event.update(status="execution_failed", cause=type(exc).__name__)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(event, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return event


def advance(case, seed, journal, config=None, *, factory=create_chat_client):
    if config and (config.llm.provider != "codex" or not config.llm.model):
        raise ValueError("named Codex model required")
    topics = list(_topics(seed, case))
    return [_advance(case, seed, topic, journal, config, factory) for topic in topics]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    parser.add_argument("seed", type=Path)
    parser.add_argument("journal", type=Path)
    parser.add_argument("--run-models", action="store_true")
    args = parser.parse_args()
    try:
        results = advance(ReplayCase.model_validate_json(args.case.read_bytes()),
                          json.loads(args.seed.read_bytes()), args.journal,
                          load_app_config() if args.run_models else None)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.error(f"invalid input or unavailable journal ({type(exc).__name__})")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    if any(r.get("last", r["status"]) in {"execution_failed", "pending", "incomplete", "unsupported"}
           for r in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
