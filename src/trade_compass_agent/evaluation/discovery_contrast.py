"""Auditable member contrasts on one frozen market observation."""
from statistics import median
from typing import Literal

from pydantic import Field

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_valuation import _Data

FieldName = Literal["prior", "today", "pe", "pb", "sales", "profit", "notices", "compound"]
Relation = Literal["positive", "negative", "zero", "above_median", "at_most_median"]
FIELDS = ("prior", "today", "pe", "pb", "sales", "profit", "notices", "compound")


class Contrast(_Data):
    group: FieldName
    bins: Literal[2, 4]
    match: dict[FieldName, Relation] = Field(min_length=1)
    where: dict[FieldName, Relation] = Field(default_factory=dict)


class Probe(_Data):
    question: str = Field(min_length=1)
    falsifier: str = Field(min_length=1)
    test: Contrast


SurveyField = Literal[FieldName, "window_return", "pe_change", "implied_change", "guidance_gap"]
EXTRA = ("window_return", "pe_change", "implied_change", "guidance_gap")


class SurveyTest(Contrast):
    group: SurveyField
    match: dict[SurveyField, Relation] = Field(min_length=1)
    where: dict[SurveyField, Relation] = Field(default_factory=dict)


class SurveyProbe(Probe):
    test: SurveyTest


PENDING = ("guidance_floor_change", "guidance_ceiling_change", "guidance_peer_return")
OutlookField = Literal[SurveyField, "guidance_floor_change", "guidance_ceiling_change", "guidance_peer_return"]


class OutlookTest(SurveyTest):
    group: OutlookField
    match: dict[OutlookField, Relation] = Field(min_length=1)
    where: dict[OutlookField, Relation] = Field(default_factory=dict)


class OutlookProbe(SurveyProbe):
    test: OutlookTest


QUARTER = ("quarter_floor", "quarter_ceiling")
QuarterField = Literal[OutlookField, "quarter_floor", "quarter_ceiling"]


class QuarterTest(OutlookTest):
    group: QuarterField
    match: dict[QuarterField, Relation] = Field(min_length=1)
    where: dict[QuarterField, Relation] = Field(default_factory=dict)


class QuarterProbe(OutlookProbe):
    test: QuarterTest


RECURRING = ("recurring_floor_change", "recurring_ceiling_change")
RecurringField = Literal[QuarterField, "recurring_floor_change", "recurring_ceiling_change"]


class RecurringTest(QuarterTest):
    group: RecurringField
    match: dict[RecurringField, Relation] = Field(min_length=1)
    where: dict[RecurringField, Relation] = Field(default_factory=dict)


class RecurringProbe(QuarterProbe):
    test: RecurringTest


def _middle(values):
    valid = [v for v in values if v is not None]
    return median(valid) if valid else None


def _condition(value, relation, center):
    if value is None:
        return None
    if relation == "positive":
        return value > 0
    if relation == "negative":
        return value < 0
    if relation == "zero":
        return value == 0
    return value > center if relation == "above_median" else value <= center


def _summary(data, codes, fields):
    return dict(n=len(codes), rising=sum(data[k]["today"] > 0 for k in codes),
                falling=sum(data[k]["today"] < 0 for k in codes),
                medians={field: _middle(data[k][field] for k in codes) for field in fields})


def population(rows, extra, test=None):
    """Same members, missing-value semantics and medians before and after opening a sector."""
    data = {}
    fields = FIELDS
    if extra is not None:
        if rows.keys() != extra.keys():
            raise ValueError("unbound measurement")
        expanded = isinstance(test, OutlookTest) or any(len(row) > len(EXTRA) for row in extra.values())
        more = EXTRA + PENDING if expanded else EXTRA
        if isinstance(test, QuarterTest) or any(len(row) > len(more) for row in extra.values()):
            more += QUARTER
        if isinstance(test, RecurringTest) or any(len(row) > len(more) for row in extra.values()):
            more += RECURRING
        fields += more
    elif isinstance(test, SurveyTest):
        raise ValueError("missing comparison sources")
    for code, row in rows.items():
        prior, today = row[:2]
        values = dict(zip(FIELDS, [*row, prior + today + prior*today/100], strict=True))
        for field in ("pe", "pb"):
            if values[field] is not None and values[field] <= 0:
                values[field] = None
        if extra is not None:
            values.update(zip(more, extra[code], strict=True))
        data[code] = values
    centers = {field: _middle(r[field] for r in data.values()) for field in fields}

    return data, centers


def matches(row, filters, centers):
    flags = [_condition(row[field], rule, centers[field]) for field, rule in filters.items()]
    return False if False in flags else None if None in flags else True


def calculate(rows, test, extra=None):
    data, centers = population(rows, extra, test)
    fields = tuple(centers)

    def classify(code, filters):
        return matches(data[code], filters, centers)

    eligible = [k for k in sorted(data) if classify(k, test.where) is True]
    unknown = [k for k in eligible if data[k][test.group] is None]
    ranked = sorted((k for k in eligible if data[k][test.group] is not None), key=lambda k: data[k][test.group])
    # Nearest even group sizes, moving each cut right to avoid splitting ties.
    cuts = [0]
    for i in range(1, test.bins):
        end = round(i*len(ranked)/test.bins)
        while 0 < end < len(ranked) and data[ranked[end-1]][test.group] == data[ranked[end]][test.group]:
            end += 1
        cuts.append(end)
    cuts.append(len(ranked))
    parts = [ranked[a:b] for a, b in zip(cuts, cuts[1:])]
    result, identities = [], []
    for codes in [*parts, unknown]:
        yes = sorted(k for k in codes if classify(k, test.match) is True)
        missing = sorted(k for k in codes if classify(k, test.match) is None)
        if codes:
            identities.append([sorted(codes), yes, missing])
        result.append(dict(all=_summary(data, codes, fields), matched=_summary(data, yes, fields), codes=yes,
                           unknown_match=len(missing)))
    return dict(test=test.model_dump(), source=_hash(rows if extra is None else [rows, extra]),
                partition=_hash(sorted(identities)),
                centers=centers, eligible=len(eligible), unknown_filter=sum(
                    classify(k, test.where) is None for k in data), groups=result[:-1], unranked=result[-1])


SPEC = """
研究由证据增量驱动。每个行业选择（包括 redirect）在其对象内必须加入 test 字段，先约定判据。
格式示意 "test":{"group":"字段","bins":2,"where":{},"match":{"字段":"条件"}}。
字段 prior、today、compound 为前日、当日、两日复合涨跌%，pe、pb 仅正值，sales、profit 为累计营收和归母同比%，
notices 为当日公告数。条件仅可选 positive、negative、zero、above_median、at_most_median。
where 可空，match 非空，各为字段到条件的字典，多个条件取交集。中位数按可新研究成员全体有效值计算。
先 where 筛选，再按 group 升序等人数分成 bins（2 或 4）组，切点四舍六入五取偶，同值留前组，
缺失或非正估值单列 unranked。提出能按此计算的问题。避免单凭短期涨跌得出错价结论。
"""
INTERPRET = """
calculations 为程序回执。groups 中 all 是全组，matched 和 codes 是命中子集及代码；unknown_match 为条件未知数。
只引用回执已计算的统计，禁止手算分组。即使总体假设被否定，也要独立评估少数例外能否派生可核验的个股问题。
可按原格式选择一名成员（selection 仅 subject 和 question，无 test），追查现金、盈利来源、公告或估值依据；
或 selection 为 null 并加 "probe":{"question":"新问题","falsifier":"反证","test":{...}} 做不同的敏感性检验。
不要重复已计算分区。没有改变判断的潜力时停止。无须凑足轮数。
"""
MOVE = """
rotation.options 为可改查的行业，按行业概览口径。history 说明已结束的问题。
仅在替代问题比现有线索更有信息价值时转向，在同一个 JSON 内增加
"redirect":{"subject":"行业键","question":"新问题","reason":"价值和反证","test":{...}}。
转向时成员阶段必须 selection 为 null 且无 probe，个股阶段必须 action 为 close。停止时省略 redirect。
换行业重复同一猜想需要新的事实依据。选项不代表必须遍历。证据足够或边际价值低时主动停下。
"""
