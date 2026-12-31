"""Public, dated operating hypotheses. An authenticated quote is not a verified causal link."""
from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import Field

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation import discovery_sections as sections
from trade_compass_agent.evaluation.discovery_valuation import _Data


class Connection(_Data):
    source_factor: str | None = None
    same_variable: bool | None = Field(default=None, strict=True)
    ref: str = Field(min_length=1)
    common: str = Field(min_length=1)
    difference: str = Field(min_length=1)


class Driver(_Data):
    tool: str = Field(pattern=r"^pdf/AN[0-9]{18}(/[0-9]+)?$")
    page: int = Field(strict=True, ge=1)
    quote: str = Field(min_length=6)
    factor: str = Field(min_length=2)
    search_terms: list[str] | None = None
    search_aliases: list[str] | None = None
    measure: Literal["price", "volume", "capacity", "cost", "margin", "amount", "rate", "other"] | None = None
    move: Literal["rise", "fall"]
    effect: Literal["benefit", "pressure", "mixed"]
    channel: str = Field(min_length=1)
    falsifier: str = Field(min_length=1)
    links: list[Connection] = Field(default_factory=list)


def _compact(value):
    return "".join(value.split())


class DiscontinuousFactor(ValueError):
    """A verified quotation lacks its claimed continuous variable name."""


def _citation(state, base, evidence, note, *, check_factor=True):
    """Bind a verbatim passage to one granted page of one issuer's public filing."""
    day, code = base.split("/")
    _, article, *_ = note.tool.split("/")
    key = f"{base}/online/{note.tool}"
    if key not in evidence:
        raise ValueError("uncited driver")
    doc = state["docs"][key]
    raw = json.loads(doc["text"])
    body = raw["result"]
    root = state["docs"][f"{base}/online/pdf/{article}"]
    parts = sections.added_sections(state, base, root)
    if (doc["id"] != key or doc["available"] != day or doc["subject"] != code
            or raw["subject"] != code or raw["as_of"] != day or raw["status"] != "observed"
            or raw["tool"] != note.tool or raw["digest"] != _hash(body)
            or not re.fullmatch("[a-f0-9]{64}", body["sha256"])
            or (key != root["id"] and parts.get(note.tool) != body)):
        raise ValueError("unbound driver source")
    first = json.loads(root["text"])["result"]
    if not sections.issuer(first["excerpt"], code) or not body["page"] <= note.page <= body["through"]:
        raise ValueError("unbound driver page")
    pieces = re.split(r"(?m)^\[第([0-9]+)页\] ", body["excerpt"])
    numbers = [int(x) for x in pieces[1::2]]
    quote = _compact(note.quote)
    if (pieces[0] or not numbers or numbers != sorted(set(numbers)) or numbers[0] != body["page"]
            or numbers[-1] != body["through"] or note.page not in numbers
            or len(quote) < 6 or len(_compact(note.factor)) < 2
            or quote not in _compact(pieces[2::2][numbers.index(note.page)])):
        raise ValueError("driver passage not found on cited page")
    if check_factor and _compact(note.factor) not in quote:
        raise DiscontinuousFactor(note.factor)
    return dict(article=article, page=note.page, sha256=body["sha256"], quote=note.quote)


def _append(state, day, code, result, prior, *, check_factor=True):
    base = f"{day}/{code}"
    quote = json.loads(state["docs"][base]["text"])["本日"]
    if (quote["SECUCODE"] != code or quote["TRADE_DATE"][:10] != day or not quote["BOARD_NAME"]
            or not isinstance(result["drivers"], list)):
        raise ValueError("unbound driver quote")
    board = quote["BOARD_NAME"]
    seen = set()
    additions = {}
    for i, raw in enumerate(result["drivers"], 1):
        note = Driver.model_validate(raw)
        source = _citation(state, base, result["evidence"], note, check_factor=check_factor)
        ref = f"{code}#{i}"
        key = source["sha256"], note.page, _compact(note.quote), _compact(note.factor)
        if ref in prior or key in seen:
            raise ValueError("duplicate driver")
        seen.add(key)
        links = []
        for link in note.links:
            other = prior.get(link.ref)
            if (not other or other["subject"] == code
                    or any(existing["ref"] == link.ref for existing in links)):
                raise ValueError("unknown or repeated driver reference")
            relation = "uncertain"
            if other["move"] == note.move and "mixed" not in (other["effect"], note.effect):
                relation = "aligned" if other["effect"] == note.effect else "opposed"
            links.append(dict(link.model_dump(exclude_none=True), relation=relation))
        additions[ref] = dict(subject=code, board=board, source=source, factor=note.factor, move=note.move,
                              effect=note.effect, channel=note.channel, falsifier=note.falsifier, links=links)
        if note.search_terms:
            # Search hints never establish a relationship. Ignore unsupported terms.
            passage = _compact(note.quote)
            terms = sorted({word for term in note.search_terms
                            if len(word := _compact(term)) >= 2 and word in passage and not word.isnumeric()})
            if terms:
                additions[ref]["search_terms"] = terms
        if note.search_aliases:
            # Model hypotheses are searchable, never source terms or citation anchors.
            original = additions[ref].get("search_terms", [_compact(note.factor)])
            aliases = sorted({word for term in note.search_aliases
                              if len(word := _compact(term)) >= 2 and not word.isnumeric()} - set(original))
            if aliases:
                additions[ref]["search_aliases"] = aliases
        if "measure" in raw:
            additions[ref]["measure"] = note.measure or "other"
    return additions


def records(state, index, day):
    """Rebuild only this observation's public graph from the original study events."""
    prior = {}
    for event in state["events"]:
        if event["index"] != index or event["action"] != "reviewed":
            continue
        result = event["result"]
        if not result.get("drivers") and "driver_hash" not in event:
            continue
        code = state["topics"][event["topic"]]["subject"]
        keys = dict.fromkeys([f"{day}/{code}", *result["evidence"]])
        if event["evidence_hash"] != _hash([state["docs"][k] for k in keys]):
            raise ValueError("driver evidence changed")
        additions = _append(state, day, code, result, prior)
        if not additions or _hash([day, additions]) != event["driver_hash"]:
            raise ValueError("driver history changed")
        prior.update(additions)
    return prior


def _comparable(prior, note):
    left, right = prior.get("measure"), note.get("measure")
    if left is None and right is None:
        # Older records used an exact source factor and explicit confirmation.
        return True
    return left is not None and left != "other" and left == right


def checked(state, index, day):
    try:
        notes = records(state, index, day)
        # Interpret only after checking the original event hashes. Legacy
        # cross-board quotes can mention several variables in the same passage.
        for note in notes.values():
            for link in note["links"]:
                prior = notes[link["ref"]]
                # Older same-board exact matches may lack explicit confirmation.
                implicit = (prior["board"] == note["board"] and prior["factor"] == note["factor"]
                            and "source_factor" not in link and "same_variable" not in link)
                confirmed = link.get("source_factor") == prior["factor"] and link.get("same_variable") is True
                if not (_comparable(prior, note) and (implicit or confirmed)):
                    link.update(relation="uncertain", variable_unverified=True)
        return notes
    except (KeyError, TypeError, AttributeError, IndexError, ValueError):
        return None


def context(state, packet):
    if not state.get("compare_drivers"):
        return
    day = packet["day"]
    if "online" in packet:
        base = f"{day}/{packet['subject']}"
        if not any(key.startswith(base + "/online/pdf/") and json.loads(doc["text"])["status"] == "observed"
                   for key, doc in packet["disclosures"].items()):
            return
    elif not ("market" in packet or "checkpoint" in packet or ("summaries" in packet and "direction" in packet)):
        return
    prior = checked(state, state["index"], day)
    peers = {k: {f: v for f, v in r.items() if f != "links"}
             for k, r in (prior or {}).items() if r["subject"] != packet.get("subject")}
    if peers or "online" in packet or prior is None:
        packet["operating_factors"] = dict(peers=peers, history="unverified" if prior is None else "available")


def seal(state, topic, result):
    day = state["frontier"]["day"]
    prior = records(state, state["index"], day)
    additions = _append(state, day, topic["subject"], result, prior, check_factor=False)
    if any(_compact(n["factor"]) not in _compact(n["source"]["quote"]) for n in additions.values()):
        raise DiscontinuousFactor("noncontiguous factor")
    return _hash([day, additions])


def correction(state, topic, result):
    return dict(drivers=result["drivers"], evidence=result["evidence"],
                depends_on=result.get("depends_on"),
                digest=_hash([state["docs"][k] for k in topic["documents"]]))


def consistent(state, topic, result, request):
    def identities(notes):
        return sorted((_compact(n["factor"]), n.get("measure") or "other", n["move"], n["effect"],
                       sorted(link["ref"] for link in n["links"])) for n in notes)
    return (result["action"] != "fetch"
            and request["digest"] == _hash([state["docs"][k] for k in topic["documents"]])
            and set(request["evidence"]) <= set(result["evidence"])
            and request["depends_on"] == result.get("depends_on")
            and identities(request["drivers"]) == identities(result.get("drivers") or []))


CORRECTION = """
driver_correction 是前次未通过校验的提案，不是证据。仅在本次已授权的原文内复核并返回完整最终判断，不再取证。
上次至少一个 factor 在 quote 中不连续。请另选同一发行人已读页面上直接支持该变量与影响的连续原文，
重新核实页码与引用。保留原证据 ID、全部经营变量、类型、方向、影响、关联键与依赖前提。
无法核实时明确保留缺口，不能虚构、拼接或删除变量来通过检查。"""


CHOICE = """
operating_factors.peers 为本轮已核过原文的经营假设。可跨行业追踪相同经济变量。比较继续深挖、转查其他环节与停止的证据增量，优先能区分竞争解释的调查。结合既有反馈检查遗漏风险，避免只沿用上次成功的方法。
考虑相反传导和假设已反映在价格中的情形。同业、相同词语和同步涨跌都不能证明同向。"""
UNAVAILABLE = """
先前的经营假设暂时无法核实。仅按原有证据判断，省略 drivers。"""
STUDY = """
若当日已读公司公告确有具体经营变化，可在最终判断中另填 drivers 数组。没有依据就省略，不要求追加取证。
每项示意 {"tool":"pdf/公告ID或带段号的实际工具名","page":1,"quote":"同一页逐字摘录，含具体变化和影响",
"factor":"摘录中的变量原词","measure":"price","move":"rise","effect":"benefit","channel":"通过什么环节影响经营",
"falsifier":"什么会使传导失效","links":[]}。move 用 rise 或 fall 指变量本身增减，effect 用 benefit、pressure
或 mixed 指对本公司的影响。每条仅用本公司同一页原文，不合并不同句段，evidence 同时引用该回执完整 ID。
只有经济变量、观察期间与业务情景可比时才在 links 逐条关联 peers，填 {"ref":"先前假设原键","common":"同一变化与期间",
"difference":"两者受益环节差异、反例或限制"}。因素方向不同不推断对称性。不要用股价或利润涨跌代替经营原因。
逐项核对：只去除空白后，factor 必须是 quote 的连续子串，quote 必须是该页原文的连续子串。
表格错列或其他单元格打断变量时，不要跨过中间文字或数字拼接。可另选直接支持判断的连续原文，否则省略该项。
每个 driver 独立标明 factor 的 measure，按变量本身而非其影响选择 price 单价、volume 数量、capacity 产能、
cost 成本、margin 利润率、amount 金额、rate 其他比率或 other 未定。复合披露分开提取，不同口径不得合并。
即使类型相同也须确认产品、期间、范围和传导路径。共同承压不表示共同受益。
同行和跨行业 links 每项都填 source_factor（ref 对应的 peers.factor 原词）与 same_variable（布尔）。
仅两端 factor 指同一经济变量时填 true；同一段披露同时涉及销量和售价时，要按变量选键，不能用销量代表售价。
这是供检验的经营假设，不是用户偏好、上涨空间或复核依据。取证时省略 drivers。若反证尚待披露，评估可用的观察条件和期限；没有确定日期也可考虑 next_observation 和 new_filing，在 on_hit 写明要区分的解释及推翻条件。不能把标题当作兑现。"""
