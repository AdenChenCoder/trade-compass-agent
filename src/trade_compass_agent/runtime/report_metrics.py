"""Bounded numeric comparisons with fetched prose and computed indicator receipts.

These are source-reported values, not certification of a source's truth. Tables
without explicit units/periods and model-supplied reader text are not normalized.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from datetime import datetime
import re
from zoneinfo import ZoneInfo


_NUMBER = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_SYMBOL = r"(?<![\d.,])(?:[036]\d{5}|[159]\d{5})(?![\d.,]|\s*(?:亿|万|元|股|家|%))"
_ALIASES = {
    "营业总收入": ("营业总收入",),
    "营业收入": ("营业收入",),
    "扣非归母净利润": ("归属于上市公司股东的扣除非经常性损益的净利润", "扣非归母净利润", "扣非归母净利", "扣非净利润",
                   "扣非后的归母净利润", "扣非后归母净利润"),
    "归母净利润": ("归属于上市公司股东的净利润", "归母净利润", "归母净利"),
    "经营现金流净额": ("经营活动产生的现金流量净额", "经营现金流量净额", "经营现金流净额", "经营现金流"),
    "系列酒收入": ("系列酒收入",),
    "直销收入": ("直销收入",),
    "批发代理收入": ("批发代理收入",),
    "i茅台收入": ("i茅台酒类不含税收入", "i茅台渠道收入", "i茅台收入"),
    "直销收入占比": ("直销收入占主营业务收入的比例", "直销收入占主营业务收入比例",
                 "直销渠道收入占比", "直销收入占比", "直销占比"),
}
_METRICS = {alias: metric for metric, aliases in _ALIASES.items() for alias in aliases}
_LABEL = re.compile("|".join(re.escape(s) for s in sorted(_METRICS, key=len, reverse=True)))
_SCALE = {"元": Decimal(1), "万元": Decimal(10000), "亿元": Decimal(100000000),
          "%": Decimal(1), "家": Decimal(1)}
_NONFACT = r"如果|假设|若|目标|预计|预测|有望|计划|待核实|未核实|误写|不应写|并非|不是"
_PERIOD = re.compile(r"(?P<year>20\d{2})\s*年?\s*(?P<span>前三季度|前3季度|上半年|全年|"
                     r"[1-9]\d?\s*[-至—~]\s*[1-9]\d?月|第[一二三四1234]季度|Q[1-4])", re.I)


def _number(value):
    try:
        result = Decimal(str(value).replace(",", ""))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _period(text):
    matches = list(_PERIOD.finditer(text))
    if not matches:
        return None
    match = matches[-1]
    # A document's title does not turn cumulative columns into quarterly data.
    if text[match.end():].lstrip().startswith("报告"):
        return None
    span = re.sub(r"\s+", "", match["span"])
    if span in {"前三季度", "前3季度", "上半年", "全年"}:
        start, end = 1, {"前三季度": 9, "前3季度": 9, "上半年": 6, "全年": 12}[span]
    elif "季度" in span or span.upper().startswith("Q"):
        q = "一二三四1234".index(span[1]) % 4 + 1 if "季度" in span else int(span[1])
        start, end = (q - 1) * 3 + 1, q * 3
    else:
        start, end = map(int, re.findall(r"\d+", span))
    return f"{match['year']}:{start:02d}-{end:02d}" if 1 <= start <= end <= 12 else None


def _scoped_period(text, inherited=None):
    period = _period(text) or inherited
    if not period:
        return None
    explicit = list(_PERIOD.finditer(text))
    tail = text[explicit[-1].end():] if explicit else text
    relative = list(re.finditer(r"年初至报告期末|(?<![A-Za-z0-9])Q([1-4])(?:单季)?|第([一二三四1234])季度(?:单季)?|单季", tail, re.I))
    if relative and relative[-1][0] == "年初至报告期末":
        return period[:5] + "01-" + period[-2:]
    if relative and (relative[-1][1] or relative[-1][2]):
        q = "一二三四1234".index(relative[-1][1] or relative[-1][2]) % 4 + 1
        return f"{period[:5]}{(q-1)*3+1:02d}-{q*3:02d}"
    return period


def _segments(text, default_symbol=None):
    """Scope dates/symbols to sentences and explicit section headings."""
    heading_symbol = heading_period = None
    for line in re.sub(r"[*`]", "", text).splitlines():
        if re.match(r"\s*#", line):
            symbols = set(re.findall(_SYMBOL, line))
            heading_symbol = next(iter(symbols)) if len(symbols) == 1 else None
            heading_period = _period(line)
        symbol, period = heading_symbol or default_symbol, heading_period
        clauses = []
        for sentence in line.split("。"):
            boundaries = [0, *[m.start() for m in list(re.finditer(_SYMBOL, sentence))[1:]], len(sentence)]
            clauses.extend(sentence[start:end] for start, end in zip(boundaries, boundaries[1:]))
        for clause in clauses:
            symbols = set(re.findall(_SYMBOL, clause))
            if len(symbols) == 1:
                symbol = next(iter(symbols))
            elif symbols:
                symbol = None
            yield clause, symbol, period
            period = _scoped_period(clause, period)


def _prose_values(text, symbol=None):
    rows = []
    for clause, symbol, inherited_period in _segments(text, symbol):
        labels = list(_LABEL.finditer(clause))
        for i, label in enumerate(labels):
            prefix = clause[:label.start()]
            if (not _whole_metric(prefix) or re.search(_NONFACT, prefix)
                    or re.search(r"美元|港元|欧元|USD|HKD", clause)):
                continue
            period = _scoped_period(prefix, inherited_period)
            tail = clause[label.end():labels[i+1].start() if i+1 < len(labels) else len(clause)]
            if _METRICS[label[0]] == "直销收入占比":
                share = re.match(r"\s*(?:为|约|达|[:：=])?\s*(" + _NUMBER + r")\s*%", tail)
                if share and 0 <= _number(share[1]) <= 100:
                    rows.append({"symbol": symbol, "period": period, "metric": "直销收入占比",
                                 "kind": "share", "value": str(_number(share[1])), "raw_value": share[1],
                                 "unit": "%", "share_basis": "主营业务收入" if "主营业务收入" in label[0] else None,
                                 "excerpt": (label[0] + tail).strip()})
                continue
            amount = re.match(r"\s*(?:为|约|达|实现|[:：=])?\s*(" + _NUMBER + r")\s*(亿元|万元|元)(?!/)", tail)
            growth = re.search(r"同比\s*(增长|增加|下降|减少|下滑|增|降)?\s*(" + _NUMBER + r")\s*%", tail)
            if growth and re.search(r"[^\s，,（(:：]", tail[amount.end() if amount else 0:growth.start()]):
                growth = None  # Another period, forecast or subject intervenes.
            for kind, match in (("amount", amount), ("yoy", growth)):
                if not match:
                    continue
                raw, unit = (match[1], match[2]) if kind == "amount" else (match[2], "%")
                value = _number(raw) * _SCALE[unit]
                if kind == "yoy" and match[1] in {"下降", "减少", "下滑", "降"}:
                    value = -abs(value)
                    raw = str(value)
                rows.append({"symbol": symbol, "period": period, "metric": _METRICS[label[0]],
                             "kind": kind, "value": str(value), "raw_value": raw, "unit": unit,
                             "excerpt": (label[0] + tail).strip()})
        dealers = list(re.finditer(r"(国内|国外|海外)经销商(?:数量)?", clause))
        for i, dealer in enumerate(dealers):
            prefix = clause[:dealer.start()]
            if not _whole_metric(prefix) or re.search(_NONFACT, prefix):
                continue
            tail = clause[dealer.end():dealers[i+1].start() if i+1 < len(dealers) else len(clause)]
            for match in re.finditer(r"(?:累计)?(净变动(?:为)?(?:减少|增加)|净减少|净增加|净减|净增|减少|增加)\s*(\d+)\s*(?:家|个)", tail):
                if re.search(_NONFACT, tail[:match.start()]):
                    continue
                action = re.sub(r"净变动(?:为)?", "净", match[1])
                value = int(match[2]) * (-1 if "净减" in action else 1)
                rows.append({"symbol": symbol, "period": _scoped_period(prefix, inherited_period),
                             "metric": dealer[1] + "经销商" + ("净变动" if action.startswith("净") else action),
                             "kind": "count", "value": str(value), "raw_value": str(value), "unit": "家",
                             "excerpt": (dealer[0] + tail).strip()})
    return rows


def _whole_metric(prefix):
    """Don't match a total metric inside an unrecognized segment/adjusted label."""
    if re.search(r"(?:境内|境外|国内|海外|子公司|分部|调整后|扣非后|其他|非)\s*$", prefix):
        return False
    if not prefix or re.search(r"[\s，,。；;:：|（(]$", prefix):
        return True
    if re.search(_SYMBOL + r"$", prefix) or prefix.endswith(("实现", "录得", "其中")):
        return True
    if re.search(r"年初至报告期末(?:累计)?$", prefix):
        return True
    periods = list(_PERIOD.finditer(prefix))
    return bool(periods and periods[-1].end() == len(prefix))


def reported_metric_facts(payloads):
    """Normalize only independently fetched text, not text passed to a reader by a model."""
    result = []
    for tool, data in payloads:
        meta = data.get("_meta") if isinstance(data.get("_meta"), dict) else {}
        if (data.get("error") or data.get("unavailable") or data.get("is_sample") or data.get("is_synthetic")
                or meta.get("is_sample") or meta.get("is_synthetic")):
            continue
        if tool == "fetch_url" and isinstance(data.get("pdf_evidence"), dict):
            from trade_compass_agent.runtime.pdf_metrics import financial_table_facts

            rows, _ = financial_table_facts(data["pdf_evidence"])
            result.extend(rows)
            continue
        sources = []
        if tool == "search_stock_news" and data.get("symbol"):
            sources = [(data["symbol"], str(row.get("url") or row.get("source") or ""),
                        str(row.get("title", "")) + "；" + str(row.get("summary", "")))
                       for row in data.get("news", []) if isinstance(row, dict)
                       and not re.search(_NONFACT, str(row.get("title", "")))]
            # Search membership is not an issuer identity claim. A news hit may
            # concern a different company even when queried with this code.
            sources = [row for row in sources if set(re.findall(_SYMBOL, row[2])) == {row[0]}]
        if tool == "fetch_url" and isinstance(data.get("content"), str):
            content = data["content"]
            identities = set(re.findall(r"证券代码\s*[:：]\s*(\d{6})", content))
            # A bare number in an article might be an amount, not its issuer.
            if len(identities) == 1:
                sources = [(identities.pop(), str(data.get("url") or ""), content)]
        for symbol, source, content in sources:
            if not source:
                continue
            rows = [r for r in _prose_values(content, symbol) if r["symbol"] and r["period"]]
            # Derive net movement only from an unambiguous pair in the same source/period/scope.
            for period in {r["period"] for r in rows}:
                for scope in ("国内", "国外", "海外"):
                    counts = {}
                    for action in ("增加", "减少"):
                        values = {r["value"] for r in rows if r["symbol"] == symbol and r["period"] == period
                                  and r["metric"] == scope + "经销商" + action}
                        if len(values) == 1:
                            counts[action] = values.pop()
                    if len(counts) == 2:
                        value = str(int(counts["增加"]) - int(counts["减少"]))
                        rows.append({"symbol": symbol, "period": period, "metric": scope + "经销商净变动",
                                     "kind": "count", "value": value, "raw_value": value, "unit": "家",
                                     "excerpt": f"同一来源增加{counts['增加']}家、减少{counts['减少']}家",
                                     "calculation": "增加-减少"})
            result.extend({**r, "tool": tool, "source": source} for r in rows)
    return result


def _tolerance(row):
    if row["kind"] == "count":
        return Decimal(0)
    places = len(row["raw_value"].split(".")[1]) if "." in row["raw_value"] else 0
    return Decimal("0.5") * Decimal(10) ** -places * _SCALE[row["unit"]]


def metric_issues(text, facts):
    symbols = {r["symbol"] for r in facts}
    default = next(iter(symbols)) if len(symbols) == 1 else None
    issues = []
    for claim in _prose_values(text, default):
        candidates = [r for r in facts if all(r[key] == claim[key] for key in ("symbol", "metric", "kind"))]
        if claim["period"]:
            other_basis = [r for r in candidates if r["period"][:5] == claim["period"][:5]
                           and r["period"][-2:] == claim["period"][-2:]]
            candidates = [r for r in candidates if r["period"] == claim["period"]]
            if not candidates and other_basis:
                issues.append(f"{claim['symbol']} {claim['metric']}的{_period_label(claim['period'])}口径未取得；本轮仅有"
                              + "/".join(dict.fromkeys(_period_label(r["period"]) for r in other_basis)) + "，不能将累计与单季互换")
        # When the author omitted a period, preserve every candidate: a value
        # matching none of them is wrong without choosing a convenient period.
        if not candidates:
            continue
        value = _number(claim["value"])
        if any(abs(value - _number(r["value"])) <= max(_tolerance(claim), _tolerance(r)) for r in candidates):
            continue
        expected = "；".join(dict.fromkeys(f"{_period_label(r['period'])} {r['raw_value']}{r['unit']}（{r['source']}）" for r in candidates))
        issues.append(f"{claim['symbol']} {claim['metric']}{'同比' if claim['kind'] == 'yoy' else ''}"
                      f"报告为{claim['raw_value']}{claim['unit']}，与本轮相同指标及期间的来源不一致：{expected}")
    return list(dict.fromkeys(issues))


def _period_label(period):
    year, months = period.split(":")
    start, end = map(int, months.split("-"))
    return f"{year}年{start}至{end}月"


def volume_basis_facts(payloads):
    return [{"symbol": data["symbol"], "as_of": data["_meta"].get("as_of"),
             "timeframe": data.get("timeframe"), "period": data.get("period"),
             "volume_ratio": data.get("volume_ratio"), "basis": data.get("volume_basis"),
             "timezone": data["_meta"].get("timezone", "Asia/Shanghai")}
            for tool, data in payloads if tool == "compute_volume_ratio" and not data.get("error")
            and data.get("symbol") and isinstance(data.get("_meta"), dict)]


def volume_basis_issues(text, facts, reference_date=None):
    issues = []
    symbols = {r["symbol"] for r in facts}
    default = next(iter(symbols)) if len(symbols) == 1 else None
    for clause, symbol, _ in _segments(text, default):
        if not re.search(r"量比|倍量能|相对成交量", clause) or re.search(_NONFACT, clause):
            continue
        days = re.findall(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)", clause)
        window = re.search(r"(此前|前|近|最近)?\s*(\d+)\s*(?:个交易)?日(?:平均|均)(?:成交)?量", clause)
        if not window:
            continue
        observation_context = clause[:window.start()] + clause[window.end():]
        if not days and re.search(r"历史|昨日|此前|上周|去年", observation_context):
            continue
        day = days[-1] if days else reference_date
        candidates = [r for r in facts if r["symbol"] == symbol and r["timeframe"] == "1d"
                      and _observation_day(r) and (not day or _observation_day(r) == day)]
        if not day and len({_observation_day(r) for r in candidates}) > 1:
            continue
        if not candidates:
            continue
        matching = [r for r in candidates if r["period"] == int(window[2])]
        if not matching:
            issues.append(f"{symbol}量比分母写为{window[2]}日均量，本轮同日回执仅有"
                          + "/".join(str(r["period"]) for r in candidates) + "日口径，不能替换统计窗口")
        elif window[1] in {"此前", "前"} and all(isinstance(r["basis"], dict)
                and r["basis"].get("includes_current_bar") is True for r in matching):
            issues.append(f"{symbol}量比回执的{window[2]}日均量包含当期，不能写成此前{window[2]}日均量")
    return list(dict.fromkeys(issues))


def _observation_day(row):
    try:
        stamp = datetime.fromisoformat(str(row["as_of"]).replace("Z", "+00:00"))
        return (stamp.astimezone(ZoneInfo(row["timezone"])) if stamp.tzinfo else stamp).date().isoformat()
    except (ValueError, TypeError, KeyError):
        return None


def research_metric_issues(text, observations, reference_date=None):
    observations = list(observations)
    facts = reported_metric_facts(observations)
    return (metric_issues(text, facts)
            + comparison_issues(text, facts)
            + volume_basis_issues(text, volume_basis_facts(observations), reference_date))


_COMPARATOR = r"(?:(?:同比|环比)|(?:相比|相较|相对|较)(?:去年同期|上期|前期|上月|上周|昨日))(?:来看|而言)?"


def _comparison_clauses(text, default):
    """Keep periods, but never lend one claim another claim's qualifiers."""
    for sentence, symbol, period in _segments(text, default):
        connector = ""
        for clause in re.split(r"[，；;！？!?]|(?<!\d),(?!\d)", sentence):
            if re.fullmatch(r"\s*" + _COMPARATOR + r"\s*", clause):
                connector = clause.strip()
                continue
            yield connector + clause, symbol, period
            period = _scoped_period(clause, period)
            connector = ""


def _qualified_comparison(clause, match):
    qualifier = _NONFACT + r"|不能|无法|未能|尚未|不代表|不等于|并不|没有证据|缺乏依据"
    # A qualification must govern this claim, not a neighbouring valuation,
    # revenue claim, or conditional consequence in the same sentence.
    prefix = clause[:match.start()]
    suffix = clause[match.end():]
    return bool(re.search(r"(?:" + qualifier + r")\s*(?:将|认为|证明)?\s*(?:未来|后续)?"
                          r"\s*(?:近|前)?\d*(?:日|周|月)?\s*$", prefix)
                or re.match(r"\s*(?:" + qualifier + r")", suffix))


def comparison_issues(text, facts):
    """Check explicit ratio units and a bounded channel-share comparison.

    This is not a general entailment/causality classifier. In particular, a
    matching comparison does not certify an accompanying causal explanation.
    """
    issues = []
    symbols = {row["symbol"] for row in facts}
    default = next(iter(symbols)) if len(symbols) == 1 else None
    for clause, symbol, inherited in _comparison_clauses(text, default):
        # A ratio needs a comparator. "volume is 1.36 times mean volume" and
        # "mean volume is 1.36 times last year's" are both legitimate forms.
        mean = re.search(r"(?:成交量均值|平均成交量|(?:日|周|月)均量)\s*(?:为|是|达|[:：=])\s*"
                         + _NUMBER + r"\s*倍", clause)
        if (mean and not _qualified_comparison(clause, mean)
                and not re.search(_COMPARATOR + r"\s*(?:近|前)?\d*(?:日|周|月)?\s*$",
                                  clause[:mean.start()])):
            issues.append(f"平均成交量写成了倍数（{mean[0]}）；需说明相对于哪一期间的均量，不能用量比替代均量")
        change = re.search(r"直销(?:渠道)?(?:收入)?占比\s*(?:同比|环比)?\s*(?:有所|持续|进一步)?"
                           r"(提升|提高|上升|增加|下降|降低|减少)", clause)
        if not change or not symbol or _qualified_comparison(clause, change):
            continue
        period = _scoped_period(clause[:change.start()], inherited)
        rows = [r for r in facts if r["symbol"] == symbol and r["metric"] == "直销收入占比"
                and r.get("share_basis") == "主营业务收入"]
        periods = sorted({r["period"] for r in rows})
        target = period or (periods[-1] if periods else None)
        prior = None
        if target and "持续" not in change[0]:
            if "同比" in clause or "去年同期" in clause:
                prior = str(int(target[:4]) - 1) + target[4:]
            elif "环比" not in clause and len(periods) == 2 and periods[0] < target and periods[0][5:] == target[5:]:
                prior = periods[0]
        current = {Decimal(r["value"]) for r in rows if r["period"] == target}
        earlier = {Decimal(r["value"]) for r in rows if r["period"] == prior}
        if len(current) != 1 or len(earlier) != 1:
            issues.append(f"{symbol}直销占比{change[1]}未取得明确比较期间、相同分母且无冲突的前后占比；当期占比较高不能证明跨期升降")
        elif (next(iter(current)) - next(iter(earlier))) * (1 if change[1] in {"提升", "提高", "上升", "增加"} else -1) <= 0:
            issues.append(f"{symbol}直销占比{change[1]}与本轮同口径数据不符：{_period_label(prior)}为"
                          f"{next(iter(earlier))}%，{_period_label(target)}为{next(iter(current))}%")
    return list(dict.fromkeys(issues))
