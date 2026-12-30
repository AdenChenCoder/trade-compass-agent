"""Point-in-time comparisons and evidence accounting for an isolated study."""
from datetime import date, timedelta
from decimal import Decimal
import json
from typing import Literal

from pydantic import Field, model_validator

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_expectations import TARGETS
from trade_compass_agent.evaluation.discovery_methods import FIELDS, REPORT
from trade_compass_agent.evaluation.discovery_shadow import _numeric
from trade_compass_agent.evaluation.discovery_valuation import _Data

INCOME = {
    "OPERATE_INCOME": "营业收入", "OPERATE_COST": "营业成本", "INVEST_INCOME": "投资收益",
    "FAIRVALUE_CHANGE_INCOME": "公允价值变动收益", "OPERATE_PROFIT": "营业利润",
    "NETPROFIT": "净利润", "PARENT_NETPROFIT": "归母净利润",
}
CASH = {
    "NETCASH_OPERATE": "经营活动现金流量净额", "CONSTRUCT_LONG_ASSET": "购建固定资产、无形资产和其他长期资产支付的现金",
    "OBTAIN_SUBSIDIARY_OTHER": "取得子公司及其他营业单位支付的现金净额",
    "INVEST_PAY_CASH": "投资支付的现金", "NETCASH_INVEST": "投资活动现金流量净额",
}
SOURCES = {"income_yoy": ("RPT_F10_FINANCE_GINCOME", INCOME), "quality_yoy": (REPORT, FIELDS),
           "cash_yoy": ("RPT_F10_FINANCE_GCASHFLOW", CASH)}
FIELDS_BY_TOOL = {"income_yoy": list(INCOME), "quality_yoy": list(FIELDS), "quality": list(FIELDS),
                  "cash_yoy": list(CASH),
                  "financials": ["PARENT_NETPROFIT", "TOTAL_OPERATE_INCOME", "BASIC_EPS", "MGJYXJJE"],
                  "valuation": ["dated_pe"]}
EXTRA = {"income_yoy": "本期及上年同期利润表，营业收入成本、投资收益、公允价值、净利润及增量",
         "quality_yoy": "本期及上年同期扣非归母、经营现金流及周转差异"}


def period(data):
    row = data.get("财务") or {}
    release = None
    if "配对披露" in data:
        from trade_compass_agent.evaluation.discovery_survey import bound_release
        release = bound_release(data["配对披露"], data["本日"]["SECUCODE"],
                                date.fromisoformat(data["本日"]["TRADE_DATE"][:10])).period
    if row.get("REPORTDATE") and row.get("SECUCODE") == data["本日"]["SECUCODE"]:
        end = date.fromisoformat(row["REPORTDATE"][:10])
        if (end.month, end.day) in {(3, 31), (6, 30), (9, 30), (12, 31)}:
            return max(end, release) if release else end
    return release


def compare(rows, code, day, end, tool):
    fields = SOURCES[tool][1]
    prior = end.replace(year=end.year-1)
    by_date = {}
    for r in rows:
        d = date.fromisoformat(r["REPORT_DATE"][:10])
        if r["SECUCODE"] != code or d > end or d in by_date or end > day:
            raise ValueError("ambiguous comparison source")
        by_date[d] = r
    pair = []
    for d in (end, prior):
        row = by_date.get(d)
        if not row or not all(row.get(k) and d <= date.fromisoformat(row[k][:10]) < day
                              for k in ("NOTICE_DATE", "UPDATE_DATE")):
            return dict(gap="missing_visible_comparable", period=str(d))
        pair.append(row)
    changes = {}
    for field in fields:
        a, b = (row.get(field) for row in pair)
        if _numeric(a) and _numeric(b):
            changes[field] = float(Decimal(str(a))-Decimal(str(b)))
    if not changes:
        return dict(gap="no_common_numeric_field")
    result = dict(rows=pair, fields=fields, changes=changes, missing=sorted(fields.keys()-changes.keys()),
                  basis="同一报告截止月日，本期减上年同期，金额元、天数或百分点。无入库时间，公告与更新均限观察日前。")
    if tool == "cash_yoy":
        result["basis"] += "经营净流量减购建支出未扣收购及其他投资，不代表可分配现金。缺报不按零处理。"
        if {"NETCASH_OPERATE", "CONSTRUCT_LONG_ASSET"} <= changes.keys():
            current, previous = (Decimal(str(r["NETCASH_OPERATE"])) - Decimal(str(r["CONSTRUCT_LONG_ASSET"]))
                                 for r in pair)
            result["operating_less_purchases_yuan"] = dict(current=float(current), prior=float(previous),
                                                          change=float(current - previous))
    return result


class Intent(_Data):
    field: str = Field(min_length=1)
    decision: str = Field(min_length=1, max_length=500)


class Watch(_Data):
    """A proposal only. Do not pass directly to a live scheduler."""
    kind: Literal["new_report", "new_filing", "close"]
    until: date
    on_hit: str = Field(min_length=1, max_length=500)
    on_expiry: Literal["review", "expire"]
    operator: Literal["gte", "lte"] | None = None
    threshold: float | None = Field(default=None, gt=0, strict=True)

    @model_validator(mode="after")
    def check_trigger(self):
        if self.kind == "close":
            if not self.operator or self.threshold is None:
                raise ValueError("price comparison required")
        elif self.operator or self.threshold is not None:
            raise ValueError("unexpected price condition")
        return self


class ComparisonWatch(Watch):
    """Only the runtime may derive this condition."""
    kind: Literal["comparison"]


def canonical(field):
    return {"PARENTNETPROFIT": "PARENT_NETPROFIT", "NETCASH_OPERATE": "NETCASH_OPERATE_PK",
            "NETCASH_INVEST": "NETCASH_INVEST_PK"}.get(field, field)


def keys(tool, field, end):
    if tool not in FIELDS_BY_TOOL or tool == "valuation" or not end:
        return []
    if field.startswith("prev"):
        offset, field = field.split(":", 1)
        for _ in range(int(offset[4:])):
            end = end.replace(month=end.month-2, day=1) - timedelta(days=1)
    periods = [end, end.replace(year=end.year-1)] if tool in SOURCES else [end]
    return [f"{d}/{canonical(field)}" for d in periods]


def facts(receipt):
    """Aliases share an identity only where subject, period, unit and meaning coincide."""
    result, tool = receipt["result"], receipt["tool"]
    if tool == "analyst_eps":
        return {f"estimate/{panel['fiscal_year']}/{org}/{report}": eps
                for panel in (result, result.get("current", {})) for org, _, report, eps in panel.get("sample", [])}
    if tool == "profit_guidance":
        return {f"guidance/{period}/{issued}": [lo, hi] for period, issued, lo, hi in result["ranges"]}
    if tool == "price_path":
        known = {d+"/close": [p, change, shares] for d, p, change, shares in result["closes"]}
        if "pe_ttm" in result:
            known.update({d+"/PE_TTM": pe for (d, *_), pe in zip(result["closes"], result["pe_ttm"], strict=True)
                          if _numeric(pe)})
        return known
    if tool == "filing_search" or TARGETS.get(tool) == "articles":
        return {"article/"+article: title for article, title, _ in result["articles"]}
    if tool.startswith("pdf/"):
        suffix = "/"+_hash(result["excerpt"]) if "parent" in result else ""
        return {"pdf/"+result["sha256"]+suffix: True}
    if tool == "valuation":
        return {d+"/PE_TTM": value for d, value in result["dated_pe"] if _numeric(value)}
    return {f"{(row.get('REPORT_DATE') or row['REPORTDATE'])[:10]}/{canonical(field)}": value
            for row in result["rows"] for field, value in row.items()
            if field in FIELDS_BY_TOOL[tool] and _numeric(value)}


def assess(topic, doc, receipt):
    intent = topic["last_request"]["needs"][receipt["tool"]]
    entry = dict(document=doc.id, tool=receipt["tool"], intent=intent, status=receipt["status"])
    if receipt["status"] == "observed":
        known = topic.setdefault("known_facts", {})
        current = facts(receipt)
        new, conflicts = [], []
        version = topic["last_request"]["source_version"]
        for key, amount in current.items():
            if key not in known:
                known[key] = dict(value=amount, document=doc.id, versions=[])
                new.append(key)
            elif known[key]["value"] != amount:
                conflicts.append(key)
                known[key].setdefault("conflicts", {})[doc.id] = amount
            if version not in known[key]["versions"]:
                known[key]["versions"].append(version)
        target = entry["intent"]["keys"] or list(current)
        if not target or not all(k in current for k in target):
            change = "missing_target"
        elif any(known[k].get("conflicts") for k in target):
            change = "conflict"
        elif set(target).intersection(new):
            change = "new_fact"
        else:
            change = "duplicate"
        entry.update(change=change, new=new, conflicts=conflicts)
    topic.setdefault("evidence_log", []).append(entry)


def configure(packet, topic, data):
    view = packet["online"]
    end = period(data)
    known = topic.get("known_facts", {})
    version = _hash([data.get("财务"), data["配对披露"]] if "配对披露" in data else data.get("财务"))
    view["version"] = version
    targets = {}
    for tool in list(view["tools"]):
        special = {"filing_search": "articles", "analyst_eps": "next_year_eps", **TARGETS}
        fields = FIELDS_BY_TOOL.get(tool, [special.get(tool, "excerpt")])
        if tool == "analyst_eps" and data.get("expectations_enabled"):
            fields = [*fields, "current_year_eps"]
        if end and tool in ("financials", "quality"):
            fields = [*fields, *(f"prev{i}:{field}" for i in (1, 2, 3) for field in fields)]
        available = {}
        for field in fields:
            required = keys(tool, field, end)
            if not required or any(k not in known or version not in known[k]["versions"] for k in required):
                available[field] = required
        if available:
            targets[tool] = available
        else:
            del view["tools"][tool]
    view["remaining"] = len(view["tools"])
    view["targets"] = targets
    packet["evidence_log"] = topic.get("evidence_log", [])
    packet["read_through"] = topic.get("read_through", 0)


def needs(answer, menu, tools):
    if set(answer.needs) != set(tools):
        return None
    requested, seen = {}, []
    for tool in tools:
        intent = answer.needs[tool]
        required = menu[tool].get(intent.field)
        if required is None or (required and any(set(required) <= k or k <= set(required) for k in seen)):
            return None
        if required:
            seen.append(set(required))
        requested[tool] = dict(**intent.model_dump(), keys=required)
    return requested


def report_basis(base, documents):
    """Bind re-arming to the newest visible statement, including the one that just woke the study."""
    source = json.loads(base["text"])
    end = period(source)
    day, code = base["available"], base["subject"]
    anchor = base
    candidates = [(base, source.get("跟踪") or {})]
    key = base["id"]+"/online/financials"
    if key in documents:
        doc = documents[key]
        receipt = json.loads(doc["text"])
        if (doc["subject"] != code or doc["id"] != key or doc["available"] != day
                or receipt["subject"] != code or receipt["as_of"] != day or receipt["tool"] != "financials"
                or receipt["digest"] != _hash(receipt["result"])):
            raise ValueError("unbound report anchor")
        if receipt["status"] == "observed":
            candidates.append((doc, receipt["result"]))
    for doc, data in candidates:
        for row in data.get("rows", []):
            reported = date.fromisoformat(row["REPORTDATE"][:10])
            if (row["SECUCODE"] != code or (reported.month, reported.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}
                    or not all(row.get(k) and str(reported) <= row[k][:10] < day
                               for k in ("NOTICE_DATE", "UPDATE_DATE", "EITIME"))):
                continue
            if not end or reported > end:
                end, anchor = reported, doc
    return end, anchor


def proposal(topic, answer, base, day, *, documents=None):
    watch = answer.watch
    dated = watch.kind == "new_report" and documents is not None
    if dated:
        end, anchor = report_basis(base, documents)
    else:
        end = period(json.loads(base["text"]))
    if watch.until <= day or (watch.kind == "new_report" and not end):
        return None
    body = dict(version=1, subject=topic["subject"], after=str(day), source_id=base["id"],
                source_hash=_hash(base), report_after=str(end) if watch.kind == "new_report" else None,
                question=answer.question, falsifier=answer.falsifier, **watch.model_dump(mode="json"))
    if dated:
        body.update(version=2, report_source_id=anchor["id"], report_source_hash=_hash(anchor))
    return dict(id=_hash(body), state="proposed", **body)


def gain(topic, evidence):
    unread = topic.get("evidence_log", [])[topic.get("read_through", 0):]
    entries = [e for e in unread if e["document"] in evidence]
    known = topic.get("known_facts", {})
    # Evidence availability and the model's verdict are independent.
    return dict(uncited=[e["document"] for e in unread if e["document"] not in evidence],
                new_targets=[e["document"] for e in entries if e.get("change") == "new_fact"
                             and not any(known[k].get("conflicts") for k in e["intent"]["keys"])],
                disputed=sorted(k for k, v in known.items() if v.get("conflicts")),
                gaps=[e["document"] for e in unread if e["status"] != "observed"
                      or e.get("change") == "missing_target"])


PROMPT = """
每轮还须输出 verdict（supports、weakens 或 unresolved）和 change_reason（哪些证据改变判断，哪些不确定性尚存）。
仅 fetch 时在顶层给 needs，键恰好覆盖所有申请的工具（包括 additional），值为
{"field":"从 online.targets 对应工具下选一个字段原键","decision":"可能结果分别怎样改变行动"}。
prev1:、prev2:、prev3: 前缀分别指本期往前一、二、三个季度的报告值；年初至今累计数不可当单季数。
选择尚未核实的目标，同批勿重复（PARENTNETPROFIT 和 PARENT_NETPROFIT 是同一归母指标）。evidence_log 记录实际增量；同一事实、缺失和冲突不能充当新增支持。
income_yoy 与 quality_yoy 的 changes 为本期减上年同期。归因要比较同口径增量，不能只比当期水平。
扣非并非主营，毛利不等于归母，金融企业投资收益不能直接视为非经常损益。不足以归因时说明缺什么。
仅 next_observation 可另附 watch 提案 {"kind":"new_report或new_filing或close","until":"未来YYYY-MM-DD",
"on_hit":"届时核查什么","on_expiry":"review或expire"}。仅 close 触发器另需 operator 为 gte 或 lte 和正数 threshold。
提案不会创建正式任务，不承诺通知。不能推动下一项判断时停止或等待，勿机械遍历工具或轮换行业。
"""


def check_support(topic, answer, assessment):
    """A repeated/conflicting fact cannot be upgraded by downloading a different statement."""
    candidates = set(assessment["supporting_ids"])
    known = topic.get("known_facts", {})
    verified = []
    for entry in topic.get("evidence_log", []):
        if entry["document"] not in candidates or entry.get("change") != "new_fact":
            continue
        if entry["tool"].startswith("pdf/"):
            verified.append(entry["document"])
        elif answer.fact:
            key = f"{answer.fact.period}/{canonical(answer.fact.field)}"
            if key in entry["new"] and not known[key].get("conflicts"):
                verified.append(entry["document"])
    assessment["supporting_ids"] = verified
    if assessment["attention"] == "review" and not verified:
        assessment.update(attention="silent", basis="no_new_uncontested_fact")
