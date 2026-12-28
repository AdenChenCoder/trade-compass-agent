"""Follow a sealed valuation question through dated, read-only evidence."""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Literal

from pydantic import Field, TypeAdapter, ValidationError

from trade_compass_agent.config import load_app_config
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_lifecycle import ASSESS, Assessment, outcome, triggers
from trade_compass_agent.evaluation.discovery_pages import explore_pages, pages_for
from trade_compass_agent.evaluation.discovery_replay import ReplayCase, _SYSTEM, _ids_valid
from trade_compass_agent.evaluation.discovery_valuation import (
    Challenge, Proposal, _Data, _ZONE, calculate, evaluate,
)
from trade_compass_agent.llm.providers import (
    ChatMessage, check_execution_active, create_chat_client, llm_request_deadline,
)


class Market(_Data):
    spot: Decimal = Field(gt=0)
    pe: Decimal = Field(gt=0)
    ps: Decimal = Field(gt=0)
    shares: Decimal = Field(gt=0)
    history: dict[date, Decimal]
    scope: str = Field(min_length=1)


class Request(_Data):
    question: str = Field(min_length=1)
    read: list[str] = Field(min_length=1, max_length=2)


class Revision(_Data):
    change: str = Field(min_length=1)
    sales_growth_pct: Decimal = Field(gt=-100)
    margin_pct: Decimal = Field(gt=0, le=100)
    basis: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)


class Decision(_Data):
    action: Literal["wait", "reject", "review"]
    reason: str = Field(min_length=1)
    counterevidence: str = Field(min_length=1)
    next_check: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)


_READ = """从 unread 目录查证原问题，优先能推翻判断或解释盈利质量的原文。不得推测未读正文。
返回 {"question":"本次待核问题","read":["目录ID"]}，取一至两份。"""
_REVISE = """接续原问题。过去的假设和结论不是事实。以本截点为起点滚动研究未来12个月，股本暂按不变。
根据已读材料提出或修订基准收入同比增长百分数和归母净利率百分数，说明数值依据、不确定性与证伪条件。
返回 {"change":"哪些原判断被修正或保留","sales_growth_pct":数字,"margin_pct":数字,"basis":"假设依据",
"evidence":["已读原文ID"]}。至少引用一份本次新读原文。另可引用本标的原 quote_id、filing_id 和当期 mark_id。"""
_MORE = """若仍有能解决关键疑点的目录项，优先返回 {"question":"衍生问题","read":["未读ID"]}，最多两份。
否则直接返回修订结果。"""
_DECIDE = """独立检查原文与修订是否相符。程序给出当前倍数不变、压缩20%、40%及历史压力下的条件价格回报，
不含分红费用，历史区间和假设均不保证。判断是否有足够新增事实值得现在提醒人工研究。
没有新增价值、已读证据矛盾、还缺资料或仅靠倍数抬升时不能建议复核。区分待查存量资料与未来事件。
仅返回 {"action":"wait","reason":"为何现在提醒、等待或否决","counterevidence":"反证和压力风险",
"next_check":"下一个可证伪事实或结案理由","evidence":["已读原文ID"]}。至少引用一份本次新增原文。另可引用本标的原 quote_id、filing_id 和当期 mark_id。
等待用 wait，否决用 reject，值得提醒人工研究用 review。禁止交易建议或实际发送。"""


def stress(market, cutoff, revision):
    """Trailing observed P/E changes, unrelated to the forecast's terminal price."""
    series = sorted(market.history.items())
    if any(day >= cutoff or value <= 0 for day, value in series):
        raise ValueError("invalid historical window")
    moves = sorted(b / a for (start, a), (end, b) in zip(series, series[252:])
                   if 330 <= (end - start).days <= 410)
    scales = {"flat": Decimal(1), "minus20": Decimal("0.8"), "minus40": Decimal("0.6")}
    if len(moves) >= 252:
        scales["historical_p10"] = min(Decimal(1), moves[(len(moves) - 1) // 10])
    sales = market.spot / market.ps * (1 + revision.sales_growth_pct / 100)
    eps = sales * revision.margin_pct / 100
    return {
        "eps": str(round(eps, 6)), "break_even_pe": str(round(market.spot / eps, 6)),
        "observations": len(series), "windows": len(moves),
        "history_start": series[0][0].isoformat() if series else None,
        "historical_status": "available" if "historical_p10" in scales else "insufficient_history",
        "return_pct": {k: str(round(100 * (eps * market.pe * scale / market.spot - 1), 4))
                       for k, scale in scales.items()},
    }


def _prepare(panel, seed, case, fulltext=False):
    original = evaluate(panel)
    if (seed["status"] != "evaluated" or seed["snapshot_hash"] != original["snapshot_hash"]
            or seed["view"] != original["view"] or case.as_of < panel.as_of):
        raise ValueError("incompatible seed")
    thesis = Proposal.model_validate(seed["proposal"]).thesis
    if not thesis or thesis.subject not in original["view"]["facts"]:
        raise ValueError("missing subject")
    subject = thesis.subject
    fact = original["view"]["facts"][subject]
    challenge = Challenge.model_validate(seed["challenge"])
    if challenge.verdict == "reject" or calculate(fact, thesis) != seed["table"]:
        raise ValueError("invalid or rejected thesis")
    visible = [r for r in case.snapshot() if r.subject == subject]
    marks = [r for r in visible if r.kind == "market" and r.tool == "mark"]
    if len(marks) != 1 or marks[0].observed_at != case.as_of:
        raise ValueError("one current mark required")
    mark = marks[0]
    market = Market.model_validate(mark.payload)
    day = case.as_of.astimezone(_ZONE).date()
    if any(d >= day or pe <= 0 for d, pe in market.history.items()):
        raise ValueError("invalid market history")
    if case.as_of == panel.as_of and any(getattr(market, k) != Decimal(fact[k]) for k in ("spot", "pe", "ps")):
        raise ValueError("wrong starting mark")
    docs = {r.id: r for r in visible if r.kind == "document" and r.tool == "excerpt"}
    if fulltext:
        docs, catalog = pages_for(visible)
        if mark.id in docs:
            raise ValueError("ambiguous page ID")
    if {mark.id, *docs}.intersection({r.id for r in panel.snapshot()}):
        raise ValueError("ambiguous source IDs")
    packet = {"as_of": case.as_of.isoformat(), "subject": subject, "original_as_of": panel.as_of.isoformat(),
              "original": fact, "hypothesis": thesis.model_dump(mode="json"), "challenge": challenge.model_dump(),
              "mark": market.model_dump(mode="json", exclude={"history"}), "mark_id": mark.id}
    if fulltext:
        packet["catalog"] = catalog
    return packet, docs, market


class _Incomplete(Exception):
    pass


def _run(packet, docs, market, past, config, factory, audit):
    stage = "read"
    calls = []
    reads = []
    result = {"review_status": "not_reviewed", "calls": calls, "reads": reads}
    bodies = {k: r.model_dump(mode="json") for k, r in docs.items()}
    known = {r["id"]: r for r in past}
    if any(k in known and known[k] != body for k, body in bodies.items()):
        raise ValueError("changed receipt without revision")
    read = set(known).intersection(docs)

    anchors = {packet["mark_id"], packet["original"]["quote_id"], packet["original"]["filing_id"]}

    def required_pages():
        fresh = read - set(known)
        if "trigger" in packet:
            fresh = {k for k in fresh if k.split("#")[0] in packet["trigger"]}
        return fresh

    def supported(ids):
        return _ids_valid(ids, read | anchors) and bool(required_pages().intersection(ids))

    def ask(instruction, schema):
        check_execution_active()
        current = dict(packet, documents=[bodies[k] for k in sorted(read)])
        if "catalog" in packet:
            coverage = {}
            for doc, meta in packet["catalog"].items():
                opened = sorted(int(k.split("#")[1]) for k in read if k.startswith(doc + "#"))
                coverage[doc] = {"opened": opened, "unread_pages": meta["pages"] - len(opened)}
            packet["coverage"] = current["coverage"] = coverage
            if "trigger" in packet:
                current["citations"] = {"allowed": sorted(read | anchors),
                                        "require_one_of": sorted(required_pages())}
                instruction += ("优先打开 trigger 所列新公告。过往判断和同行描述仅是待核线索，不能当作已验证事实。"
                                "修订和判断的 evidence 只能选 citations.allowed 中的 ID，"
                                "且至少一个来自 citations.require_one_of。")
            instruction += "\ncoverage 是实际阅读范围。未读页内容未知，不能从局部材料断言整份报告没有披露。"
        else:
            current["unread"] = [r.model_dump(mode="json", exclude={"payload"})
                                 for k, r in docs.items() if k not in read]
        messages = [ChatMessage("system", _SYSTEM + "\n" + instruction),
                    ChatMessage("user", json.dumps(current, ensure_ascii=False, sort_keys=True))]
        log = {"stage": stage, "input_hash": _hash([m.content for m in messages])}
        calls.append(log)
        answer = client.complete(messages, tools=[])
        check_execution_active()
        if answer.provider != "codex" or answer.model != config.llm.model:
            raise ValueError("model mismatch")
        log.update(provider=answer.provider, model=answer.model, output=answer.content)
        if answer.incomplete_reason or answer.tool_calls or not answer.content:
            raise _Incomplete
        return (schema.validate_json(answer.content) if isinstance(schema, TypeAdapter)
                else schema.model_validate_json(answer.content))

    with TemporaryDirectory(prefix="inquiry-") as tmp, llm_request_deadline(time.monotonic() + 240):
        try:
            check_execution_active()
            client = factory(replace(config, data_dir=Path(tmp) / "data", memory_dir=Path(tmp) / "memory"))
            if "catalog" in packet:
                stage = "exploration"
                error = explore_pages(packet, docs, read, reads, ask)
                if error:
                    return dict(result, status=error, stage=stage)
                if "trigger" in packet and not required_pages():
                    return dict(result, status="evidence_gap", stage=stage, cause="trigger_unread")
                stage = "revision"
                revision = ask(_REVISE + "只引用已打开的完整页ID，区分原文和推算并说明计算式。", Revision)
            else:
                required = "本次核对需读完指定目录，首轮取最多两份，按研究价值排序。" if audit else ""
                request = ask(_READ + required, Request)
                for index in range(2):
                    if not _ids_valid(request.read, set(docs) - read):
                        return dict(result, status="invalid_reference", stage=stage)
                    reads.extend(bodies[k] for k in request.read)
                    read.update(request.read)
                    packet.setdefault("questions", []).append(request.model_dump())
                    stage = "revision"
                    more = index == 0 and read != set(docs)
                    if audit and more:
                        stage = "follow_up"
                        request = ask(_READ + "根据刚取得的证据提出衍生问题，并取完剩余目录。", Request)
                        continue
                    if audit and read != set(docs):
                        return dict(result, status="coverage_gap", stage=stage)
                    reply = ask(_REVISE + (_MORE if more else ""), TypeAdapter(Revision | Request) if more else Revision)
                    if isinstance(reply, Revision):
                        revision = reply
                        break
                    request = reply
                    stage = "follow_up"
            if not supported(revision.evidence):
                return dict(result, status="invalid_reference", stage=stage)
            result["revision"] = packet["revision"] = revision.model_dump(mode="json")
            day = datetime.fromisoformat(packet["as_of"]).astimezone(_ZONE).date()
            result["stress"] = packet["stress"] = stress(market, day, revision)
            stage = "decision"
            decision = ask(ASSESS, Assessment) if "trigger" in packet else ask(_DECIDE, Decision)
            if not supported(decision.evidence):
                return dict(result, status="invalid_reference", stage=stage)
            positive = Decimal(result["stress"]["return_pct"]["flat"]) > 0
            if isinstance(decision, Assessment):
                if ((decision.attention == "review" and (decision.finding != "supported" or not positive))
                        or (decision.finding == "refuted" and decision.follow_up != "close")):
                    return dict(result, status="unsupported", stage=stage)
                return dict(result, status="assessed", decision=decision.model_dump())
            if decision.action == "review" and not positive:
                return dict(result, status="unsupported", stage=stage)
            return dict(result, status=decision.action, decision=decision.model_dump())
        except (ValidationError, _Incomplete):
            return dict(result, status="incomplete", stage=stage)
        except Exception as exc:
            return dict(result, status="execution_failed", cause=type(exc).__name__, stage=stage)


def investigate(panel, seed, case, journal, config=None, *, factory=create_chat_client, audit=False, fulltext=False,
                track_until: datetime | None = None):
    if track_until is not None:
        if track_until.utcoffset() is None:
            raise ValueError("tracking requires a timezone")
        fulltext = True
    if audit and fulltext:
        raise ValueError("incompatible modes")
    packet, docs, market = _prepare(panel, seed, case, fulltext)
    if config and (config.llm.provider != "codex" or not config.llm.model):
        raise ValueError("Codex required")
    prefix = "search-" if fulltext else "audit-" if audit else ""
    root = journal / (("track-" if track_until else prefix) + _hash(seed))
    previous = None
    if track_until:
        packet["track_until"] = track_until.isoformat()
        packet["challenge"].pop("evidence", None)
    shadow = False
    past = []
    paths = sorted(root.glob("*.json"))
    for path in paths:
        prior = json.loads(path.read_text(encoding="utf-8"))
        cutoff = prior["as_of"]
        if track_until:
            if prior["track_until"] != packet["track_until"]:
                raise ValueError("changed tracking deadline")
            if prior.get("lifecycle", {}).get("state") != "waiting":
                return {"status": "stopped", "last": prior["status"], "as_of": cutoff,
                        "lifecycle": prior.get("lifecycle")}
            previous = prior
        elif audit and prior["status"] in {"reject", "review"}:
            shadow = True
        elif prior["status"] != "wait":
            return {"status": "stopped", "last": prior["status"], "as_of": cutoff}
        earlier = ReplayCase(as_of=cutoff, receipts=case.receipts)
        if earlier.as_of > case.as_of or _hash([r.model_dump(mode="json") for r in earlier.snapshot()]) != prior["snapshot"]:
            raise ValueError("history mismatch")
        if case.as_of == earlier.as_of:
            return {"status": "unchanged", "as_of": cutoff}
        if Decimal(prior["packet"]["mark"]["shares"]) != market.shares:
            return {"status": "reselect", "as_of": packet["as_of"]}
        past.extend(prior["reads"])
        packet["previous"] = {k: prior[k] for k in ("as_of", "decision", "revision", "stress", "lifecycle")
                              if k in prior}
        if track_until and prior["status"] == "evidence_gap":
            packet["previous"]["gap"] = prior.get("cause") or prior["packet"].get("exploration", [])[-1:]
    if track_until:
        if case.as_of >= track_until:
            return {"status": "expired", "as_of": packet["as_of"]}
        packet["trigger"] = triggers(case, packet["subject"], previous)
        if previous and not packet["trigger"]:
            return {"status": "not_due", "lifecycle": previous["lifecycle"]}
    if len(paths) >= 3:
        return {"status": "budget_exhausted"}
    if audit:
        packet["audit"] = "独立对照，所有材料均为指定核查项。仅判断本截点新证据，不能改变之前的决策。"
    if not config:
        return {"status": "preview", "packet": packet, "catalog": sorted(docs)}
    new = set(docs) - {r["id"] for r in past}
    if audit and len(new) > 4:
        return {"status": "coverage_gap", "unread": sorted(new)}
    if not new and not track_until:
        return {"status": "no_new_document"}
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{len(paths):02d}.json"
    event = {"as_of": packet["as_of"], "snapshot": _hash([r.model_dump(mode="json") for r in case.snapshot()])}
    if track_until:
        event["track_until"] = packet["track_until"]
    with path.open("x", encoding="utf-8") as stream:
        json.dump(dict(event, status="pending"), stream)
    if track_until and not docs:
        result = dict(status="evidence_gap", cause="no_visible_filing", review_status="not_reviewed",
                      calls=[], reads=[])
    else:
        result = _run(packet, docs, market, past, config, factory, audit)
    if track_until:
        outcome(result, remaining=2 - len(paths))
    if audit:
        event.update(audit=True, shadow=shadow)
    event.update(result, packet=packet)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(event, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return event


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("panel", "seed", "case", "journal"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--run-models", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--track-until", type=datetime.fromisoformat, help="Track full filings until ISO timestamp")
    modes.add_argument("--fulltext", action="store_true", help="Search supplied filings by page")
    modes.add_argument("--audit", action="store_true", help="Separate full-packet and post-decision evaluation")
    args = parser.parse_args()
    try:
        result = investigate(ReplayCase.model_validate_json(args.panel.read_bytes()), json.loads(args.seed.read_bytes()),
                             ReplayCase.model_validate_json(args.case.read_bytes()), args.journal,
                             load_app_config() if args.run_models else None, audit=args.audit, fulltext=args.fulltext,
                             track_until=args.track_until)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(f"invalid input or journal ({type(exc).__name__})")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.track_until and result.get("last", result["status"]) in {"assessed", "expired", "not_due"}:
        return
    if result.get("last", result["status"]) not in {"wait", "review", "reject", "preview", "no_new_document",
                                                   "budget_exhausted", "unchanged", "reselect"}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
