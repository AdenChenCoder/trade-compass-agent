"""Fixed, fail-closed LM Studio or Codex acceptance using synthetic receipts and real inference.

Run with the candidate wheel's Python, outside the checkout. No production config,
history, business tools or deliveries are read or executed. Codex uses its
existing sign-in in an isolated runtime. Each continuation
uses a new Python process. Every planned case runs once; failures remain failures.
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time
from unicodedata import normalize


CASES = ("first", "continued", "large", "missing")
CASE_DEADLINE_SECONDS = 600
WORKER_TIMEOUT_SECONDS = CASE_DEADLINE_SECONDS + 30
LARGE_SYMBOLS = ("000001", "000002", "000003", "000004", "000005", "000006", "000007", "000008", "000009", "002415")
INSTRUMENT_NAMES = {"002415": "海康威视"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def receipt_for(case):
    count = 30 if case == "large" else 2
    base = 31 if case == "continued" else 21
    return {**({"query_symbols": LARGE_SYMBOLS} if case == "large" else {}),
            "symbol": "002415", "timeframe": "1d", "adjustment": "unadjusted",
            "bars": [{"timestamp": (date(2025, 1, 1) + timedelta(days=i)).isoformat(),
                      "open": base+i, "high": base+i+3, "low": base+i-2,
                      "close": base+i+1, "volume": 1000+i} for i in range(count)]}


def large_payload(arguments):
    """Use the production serializer and its 30-bar cap, freezing only the provider."""
    from datetime import datetime
    from types import SimpleNamespace
    from trade_compass_agent.domain import Bar
    from trade_compass_agent.runtime.tools.batch import tool_batch_get_bars

    class Provider:
        name = "acceptance-fixture"

        def get_bars(self, symbol, *, timeframe, limit):
            require(symbol in LARGE_SYMBOLS and timeframe == "1d", "invalid frozen request")
            return [Bar(symbol=symbol, timestamp=datetime.fromisoformat(b["timestamp"]),
                        open=b["open"], high=b["high"], low=b["low"], close=b["close"],
                        volume=b["volume"], source=self.name) for b in receipt_for("large")["bars"]][-limit:]

    return tool_batch_get_bars(SimpleNamespace(provider=Provider()), **arguments)


_DAY = r"\d{4}-\d{2}-\d{2}"
_NUMBER = r"[+-]?\d+(?:\.\d+)?"
_QUOTE_UNIT = r"(?:人民币(?:元)?|[万亿]?元|RMB|CNY|港元|港币|美元|美金|欧元|日元|英镑|澳元|加元|HKD|USD|EUR|JPY|GBP|AUD|CAD)(?:\s*/\s*(?:股|share))?"
_CLOSE_SENTENCE = re.compile(
    rf"({_DAY})\s*(?:日\s*)?(?:的\s*)?:?\s*(?:收盘价?|收于|报收)\s*"
    rf"(?:为|是|:|=)?\s*({_NUMBER})\s*({_QUOTE_UNIT})?(?=\s*(?:[。，,;；、)]|$))", re.I
)
_CLOSE_COLUMN = re.compile(r"(?:收盘价?|close)(?:\s*(?:\(([^()]*)\)|\[([^\[\]]*)\]))?", re.I)
_DATE_COLUMN = re.compile(r"(?:日期|交易日|交易日期|date)(?:\s*\(YYYY-MM-DD\))?", re.I)
_CLOSE_GROUP = re.compile(
    r"^\s*(?:(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+)?(?:指定日期|两日|每日)?\s*收盘价(?:数据|明细|列表)?\s*(?:\((?P<unit>[^()]+)\))?\s*:?\s*$"
    r"|(?:以下|下列)(?:是|为)?\s*收盘价(?:数据)?\s*(?=:|(?:严格)?(?:来自|来源于)))"
)
_GROUP_CLOSE = re.compile(rf"^\s*(?:[-*+]\s+)?({_DAY})\s*:\s*({_NUMBER})\s*({_QUOTE_UNIT})?\s*[。.]?\s*$", re.I)
_CLOSE_UNITS = frozenset({"元", "元/股", "人民币", "人民币/股", "人民币元", "人民币元/股",
                          "cny", "cny/股", "cny/share", "rmb", "rmb/股", "rmb/share"})
_UNIT_SCOPE = re.compile(
    rf"(?:单位\s*(?:为|是|[:=(])\s*|(?:价格|收盘价?)\s*(?:均|都)?\s*(?:以|按|[([])\s*)({_QUOTE_UNIT})",
    re.I,
)
_CLOSE = r"(?:收盘价?|股价)"
_PRICE = rf"(?:{_CLOSE}|价格)"
_CHANGE = r"(?:变动|变化|涨跌幅|涨幅|跌幅|涨跌|收益率|价差)"
_UP = ("上升", "上涨", "上行", "升至", "涨至", "向上", "走高", "收涨")
_DOWN = ("下降", "下跌", "下行", "降至", "跌至", "向下", "走低", "收跌")
_FLAT = ("持平", "不变", "走平")
_DIRECTION = "|".join((*_UP, *_DOWN, *_FLAT))
_SESSION_DATE = rf"(?:\s*\(\s*{_DAY}\s*\))?"
_ORDERED_SESSIONS = (
    rf"第[二2](?:日|天){_SESSION_DATE}\s*(?:{_CLOSE}\s*)?"
    rf"(?:(?:相较于?|相比|相对|较|比)\s*第[一1](?:日|天){_SESSION_DATE}|相对)\s*"
)
_COMPARISON = rf"(?:{_ORDERED_SESSIONS}|(?:这|该)?两(?:日|天)(?:期间|间)?|期间|区间|相对)?\s*(?:的\s*)?"
_CHANGE_NAME = r"(?:百分比|比例|幅度|方向|计算|金额|额|率)"
_CHANGE_SUFFIX = rf"(?:\s*{_CHANGE_NAME})*(?:\s*(?:与|和|及)\s*{_CHANGE_NAME})?"
_CHANGE_ORDER = r"(?:\s*\(\s*第[二2]日\s*(?:vs\.?|相比|相对)\s*第[一1]日\s*\))?"
_CHANGE_LABEL = re.compile(rf"^{_COMPARISON}(?:{_PRICE}\s*(?:的\s*)?)?{_CHANGE}{_CHANGE_SUFFIX}{_CHANGE_ORDER}", re.I)
_ABSOLUTE_CHANGE = re.compile(rf"^{_COMPARISON}(?:{_PRICE}\s*)?(?:变动额|涨跌额|价差)")
_DAY_ORDINAL = r"第([一二12])(?:日|天)"
_REFERENCE_DAY = rf"(?:第[一二12](?:日|天){_SESSION_DATE}|{_DAY}(?:日)?|前一日|上一交易日|前者)"
_INLINE_CLOSE = re.compile(
    rf"{_DAY_ORDINAL}\s*\(\s*({_DAY})\s*\)\s*(?:的\s*)?收盘价?\s*(?:为|是|:|=)?\s*"
    rf"({_NUMBER})\s*({_QUOTE_UNIT})\s*(?=(?P<base>(?:为|作为)基准)|(?:相对)?{_CHANGE}|{_DIRECTION})",
    re.I,
)
_PRICE_ASSERTION = re.compile(
    rf"{_PRICE}\s*(?:(?:相较于?|相比|相对|较|比)\s*{_REFERENCE_DAY}\s*(?:的\s*)?(?:{_PRICE}\s*)?)?"
    rf"(?:由\s*{_NUMBER}\s*(?:元\s*)?)?(?:(?:录得|呈现)\s*)?(?:约\s*)?(?:(?:相对\s*)?{_CHANGE}{_CHANGE_SUFFIX}|{_DIRECTION})"
)
_ORDINAL_CLOSE = re.compile(
    rf"{_DAY_ORDINAL}\s*\(\s*({_DAY})\s*\)\s*(?:的\s*)?收盘价?\s*(?:为|是|:|=)?\s*"
    rf"({_NUMBER})\s*({_QUOTE_UNIT})(?=\s*(?:[。,;；、]|$|{_CHANGE}|{_DIRECTION}))", re.I
)
_PRICE_QUOTED_BASE = re.compile(
    rf"(?:相较于?|相比|相对|较|比)\s*(?:(?P<day>{_DAY})(?:日)?|{_DAY_ORDINAL}\s*\(\s*(?P<label_day>{_DAY})\s*\))\s*(?:的\s*)?收盘价?\s*"
    rf"(?P<value>{_NUMBER})\s*(?P<unit>{_QUOTE_UNIT})\s*(?:的\s*)?(?:{_CHANGE}{_CHANGE_SUFFIX}|{_DIRECTION})"
)
_DIRECTION_LABEL = re.compile(
    rf"^(?:(?:{_PRICE}\s*)?(?:相对|变动|涨跌)?方向(?:判断)?|(?:价格|走势|趋势)?判断|结论)(?:结果)?\s*(?:[:=]|为|是)?\s*"
)
_STANDALONE_DIRECTION = re.compile(rf"^(?:实际上\s*)?(?:(?:并)?未|没有)?(?:呈)?(?:{_DIRECTION})(?=\W|$|\d|约|为)")
_UNSUPPORTED_DAILY_STREAK = re.compile(rf"^(?:(?:两|2)(?:个交易)?[日天](?:都|均|连续|分别)|连续(?:两|2)(?:个交易)?[日天])(?:{_DIRECTION})")
_PERCENT = re.compile(rf"({_NUMBER})\s*%")
_RELATIVE_PRICE_PAIR = re.compile(rf"\s*[:=]?\s*({_NUMBER})\s*(?:相对|相比|较|比)\s*({_NUMBER})")
_CALCULATION = re.compile(
    rf"(?:[\d\s.:=≈→~()+\-*/×%{{}}\[\]]|约|为|是|至|即|左右|方向|{_DIRECTION}|\\(?:frac|times|approx|cdot|div|left|right|pm))+"
)
_FORMULAS = (
    re.compile(rf"\(\s*({_NUMBER})\s*-\s*({_NUMBER})\s*\)\s*/\s*({_NUMBER})"),
    re.compile(rf"\(?\s*({_NUMBER})\s*/\s*({_NUMBER})\s*\)?\s*-\s*1(?![\d.])"),
)
_FORMULA_LABEL = re.compile(r"(?:^|(?<=\())计算(?:式|方式|如下)?\s*:\s*(?=\()")
_PERCENT_SCALE = re.compile(r"\s*\)*\s*(?:×|\*|\\times|\\cdot)\s*(?P<value>100(?:\.0+)?\s*%)")
_REVENUE = re.compile(r"营收|营业收入")
_AMOUNT = re.compile(rf"(?:人民币\s*)?({_NUMBER})\s*(人民币|[万亿]元?|元(?:/股)?|%)")
_DIRECT_PRICE_CHANGE_LABEL = re.compile(r"(?:(?:变动|变化|涨跌)(?:金额|额)?|价差|上涨|上升)\s*$")
_PRICE_CHANGE_AMOUNT_PREFIX = re.compile(rf"\s*(?:(?:[:=]|为|是)\s*)?(?:(?:上涨|上升)\s*)?(?:({_NUMBER})\s*-\s*({_NUMBER})\s*=\s*)?")
_REVENUE_SOURCE = rf"(?:全年|年度|财务|相关|可用|完整|此项|该项)?(?:{_REVENUE.pattern}|年报|财报|数据|资料|回执)(?:数据|资料|信息|指标)?"
_YEAR_LABEL = r"(?:19|20)\d{2}\s*(?:年度?)?"
_REVENUE_PERIOD = rf"(?:{_YEAR_LABEL}(?:\s*(?:与|和|及|至|、|-)\s*{_YEAR_LABEL})?\s*(?:的\s*)?)?"
_REVENUE_GAP = re.compile(
    rf"(?:缺少|没有(?:取得|获取|找到|收到|查到)?|不(?:包)?含|(?:未能?|无法)(?:(?:取得|获取)到?|提供|包含|返回)|无(?:可用)?)\s*{_REVENUE_PERIOD}{_REVENUE_SOURCE}"
    rf"|{_REVENUE_SOURCE}\s*(?:在(?:行情|日)?(?:K线)?回执中)?(?:(?:目前|暂|尚|仍|均)\s*)*(?:缺失|缺少|不足|不可(?:用|得)|未(?:能)?(?:取得|获取|提供|返回)|:\s*数据缺口)"
)
_REVENUE_MOVEMENT = re.compile(
    rf"(?:{_REVENUE.pattern})\s*(?:(?:同比|环比|较上年|较上期|有所|仍|已|并未|没有|未|并非)\s*)*(?:{_DIRECTION}|增长|减少)"
)
_PERIOD = re.compile(rf"{_DAY}|(?<!\d)(?:19|20)\d{{2}}(?=\s*年|\s*至|\s*[-~])|\d+\s*年")
_ANNUAL_PAIR = re.compile(r"(?<!\d)(?:2024|2025)\s*(?:年(?:度)?)?\s*(?:与|和|及|至|[-/])\s*"
                          r"(?:2024|2025)\s*(?:年(?:度)?)?(?=\s*(?:全年|营收|营业收入))")
_TABLE_PERIOD = re.compile(r"^\s*\|?\s*(?:19|20)\d{2}\s*\|")
_BAR_COUNT = re.compile(r"(\d+)\s*(?:根|条|个)\s*(?:日\s*)?K\s*线?", re.I)


def metric_rows(text):
    """Project labelled metric/value columns together, keeping other cells visible."""
    fields = None
    for line in text.splitlines():
        if "|" not in line:
            fields = None
        else:
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if "指标" in cells and "数值" in cells:
                fields = cells.index("指标"), cells.index("数值")
            elif fields and max(fields) < len(cells):
                label, value = (cells[i] for i in fields)
                if not re.fullmatch(r":?-+:?", label):
                    yield f"{label}: {value}"
                    yield from (cell for i, cell in enumerate(cells) if i not in fields)
                    continue
        yield line


def dated_closes(text, expected, symbol):
    """Read labelled closes and return the text outside those observations."""
    observed = set()
    remainder = []
    columns = None
    scope_unit = None
    close_group = False

    def inline_close(match):
        # Validate both operands before reducing a quoted observation to its metric.
        # In "相对第一日(...)收盘价 20 元上涨", the quoted price is the
        # baseline, not the subject. Keep it for the comparison parser.
        if re.search(r"(?:相较于?|相比|相对|较|比)\s*$", match.string[:match.start()]):
            return match[0]
        ordinal, date_label, value, unit, base = match.groups()
        day, close = expected[0 if base else 1]
        require_close_unit(unit)
        require(ordinal in (("一", "1") if base else ("二", "2")), "closing-price change uses the wrong dates")
        require(date_label == day and Decimal(value) == close,
                "incorrect baseline" if base else "incorrect comparison close")
        observed.add((day, close))
        return "收盘价"

    def ordinal_close(match):
        ordinal, value, unit = match.groups()
        require_close_unit(unit)
        require(Decimal(value) == expected[0 if ordinal in ("一", "1") else 1][1],
                "incorrect comparison close")
        return match[0].split("(")[0].rstrip()

    for line in metric_rows(text):
        line = re.sub(rf"{_DAY_ORDINAL}\s*收盘价?\s*\(\s*({_NUMBER})\s*({_QUOTE_UNIT})\s*\)", ordinal_close, line)
        line = _INLINE_CLOSE.sub(inline_close, line)
        declared_unit = _UNIT_SCOPE.search(line)
        if "|" not in line and declared_unit:
            scope_unit = declared_unit[1]
        elif re.match(r"^\s*#+\s", line):
            scope_unit = None
        for day, value, unit in _CLOSE_SENTENCE.findall(line):
            require_close_unit(scope_unit, unit)
            observed.add((day, Decimal(value)))
        if "|" not in line:
            columns = None
            group_close = _GROUP_CLOSE.fullmatch(line) if close_group else None
            if group_close:
                day, value, unit = group_close.groups()
                require_close_unit(scope_unit, unit)
                observed.add((day, Decimal(value)))
                remainder.append("收盘价")
            else:
                if heading := _CLOSE_GROUP.match(line):
                    close_group = True
                    caption = heading["unit"]
                    if caption and not re.fullmatch(r"(?:基于|来自)(?:本次|本轮)?工具(?:返回|回执)", caption):
                        scope_unit = caption
                elif line.strip() and not re.match(r"^\s*单位", line):
                    close_group = False
                remainder.append(_CLOSE_SENTENCE.sub("收盘价", line))
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        date_col = next((i for i, c in enumerate(cells) if _DATE_COLUMN.fullmatch(c)), None)
        if date_col is not None:
            close_col = None
            for i, cell in enumerate(cells):
                label = _CLOSE_COLUMN.fullmatch(re.sub(rf"^{re.escape(symbol)}\s+", "", cell))
                if label:
                    unit = label[1] if label[1] is not None else label[2]
                    if unit:
                        require_close_unit(scope_unit, unit)
                    if close_col is None:
                        close_col = (i, unit)
            columns = None if close_col is None else (date_col, *close_col)
        elif columns is not None and max(columns[:2]) < len(cells):
            date_col, close_col, column_unit = columns
            day = re.sub(rf"^{re.escape(symbol)}\s+", "", cells[date_col])
            close = cells[close_col]
            match = re.fullmatch(rf"({_NUMBER})(?:\s*({_QUOTE_UNIT}))?", close, re.I)
            if re.fullmatch(_DAY, day) and match:
                require_close_unit(scope_unit, column_unit, match[2])
                observed.add((day, Decimal(match[1])))
                cells[close_col] = "收盘价"
                line = "|".join(cells)
        remainder.append(_CLOSE_SENTENCE.sub("收盘价", line))
    return observed, "\n".join(remainder)


def require_close_unit(*units):
    stated = [re.sub(r"^(?:计价)?单位(?:为|是|[:=])?", "", re.sub(r"\s+", "", unit)).lower()
              for unit in units if unit]
    require(all(unit in _CLOSE_UNITS for unit in stated), "closing price has the wrong unit")
    require(bool(stated), "closing price is missing its unit")


def price_claim_extent(clause, start, label_end):
    percentage = _PERCENT.search(clause, label_end)
    if not percentage:
        return start, label_end, len(clause)
    pair = _RELATIVE_PRICE_PAIR.match(clause, label_end)
    calculation = _CALCULATION.match(clause, pair.end() if pair else label_end)
    if calculation is not None and percentage.end() <= calculation.end():
        # Bind the amount to its label before reading any following commentary.
        return start, label_end, calculation.end()
    return None


def stated_price_change_amount(clause, price):
    if price is None or not _DIRECT_PRICE_CHANGE_LABEL.search(clause, price[0], price[1]):
        return None
    prefix = _PRICE_CHANGE_AMOUNT_PREFIX.match(clause, price[1], price[2])
    amount = _AMOUNT.match(clause, prefix.end(), price[2])
    return (prefix.groups(), amount) if amount and amount[2] in {"元", "元/股"} else None


def report_clauses(text, expected, symbol):
    """Track heading scopes and return the boundaries of each price claim."""
    revenue_context = False
    revenue_heading = None
    close_context = False
    continuation = False
    comparison_columns = None
    for line in text.splitlines():
        heading = re.match(r"^\s*(#{1,6})\s+", line)
        if heading:
            line = re.sub(r"^(?:[一二三四五六七八九十]+[、.]|\d+[、.)])\s*", "", line[heading.end():])
            # Only a leading instrument in a heading identifies the subject.
            # A number elsewhere (including one equal to the ticker) is still checked.
            line = re.sub(rf"^{re.escape(symbol)}\s+(?=(?:日?K线|收盘价|行情))", "", line, flags=re.I)
            level = len(heading[1])
            if revenue_heading is not None and level <= revenue_heading:
                revenue_heading = None
            if _REVENUE.search(line) and revenue_heading is None:
                revenue_heading = level
            if not (_CHANGE_LABEL.match(line) or _DIRECTION_LABEL.match(line)):
                close_context = False
                revenue_context = revenue_heading is not None
            continuation = False
        parts = re.split(r"[。!?！？;；,、]+", line)
        if not line.strip().startswith("|"):
            comparison_columns = None
        else:
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            labels = ("比较期间", "变动方向", "变动比例")
            aliases = {"对比期间": "比较期间", "比较区间": "比较期间", "方向": "变动方向", "标的": "证券代码"}
            headers = [aliases.get(cell, cell) for cell in cells]
            operands = ("第一日收盘价(元/股)", "第二日收盘价(元/股)")
            extra = set(headers) - set(labels)
            # A table can establish its own metric only with both labelled operands.
            if (not revenue_context and len(set(headers)) == len(headers) and set(labels) <= set(headers)
                    and (close_context or set(operands) <= extra)
                    and extra - {"证券代码"} in (set(), set(operands))):
                comparison_columns = headers
                close_context = True
                continue
            if comparison_columns is not None:
                if all(re.fullmatch(r":?-+:?", cell) for cell in cells):
                    continue
                require(len(cells) == len(comparison_columns), "incomplete comparison columns")
                row = dict(zip(comparison_columns, cells, strict=True))
                require(row.get("证券代码", symbol) == symbol, "comparison names another instrument")
                if operands[0] in row:
                    for label, (_, value) in zip(operands, expected, strict=True):
                        require(re.fullmatch(_NUMBER, row[label]) and Decimal(row[label]) == value,
                                "incorrect comparison close")
                period, movement, percentage = (row[label] for label in labels)
                pair = re.fullmatch(rf"({_DAY})\s*(相对|相比|较|→|vs\.?)\s*({_DAY}|\d{{2}})", period, re.I)
                require(pair, "incorrect comparison dates")
                # An arrow runs from baseline to observation, unlike “B 相对 A”.
                other = pair[3] if len(pair[3]) > 2 else pair[1][:-2] + pair[3]
                dates = (pair[1], other) if pair[2] == "→" else (other, pair[1])
                require(dates == tuple(day for day, _ in expected), "incorrect comparison dates")
                require(re.fullmatch(_DIRECTION, movement) and _PERCENT.fullmatch(percentage),
                        "invalid comparison columns")
                parts = [f"变动方向: {movement}", f"变动比例: {percentage}"]
            elif len(cells) == 2:
                label = re.sub(r"^(?:报告|比较)\s*", "", cells[0])
                if re.search(_CLOSE, label) or _CHANGE_LABEL.match(label):
                    value = re.sub(r"^[\s✅☑]+", "", cells[1])
                    parts = [f"{label}: {value.translate(str.maketrans({',': ' ', '、': ' '}))}"]
        for part in parts:
            clause = re.sub(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)", "", part).strip()
            clause = re.sub(r"\\text\{([^{}]+)\}", r"\1", clause).strip(" $")
            clause = _FORMULA_LABEL.sub("", clause)
            if not clause:
                continue
            difference = re.fullmatch(
                rf"{_CLOSE}\s*(?:变动|变化)(?:比较|对比)?\s*:\s*({_DAY})\s*(?:相对|相比|较)\s*({_DAY})"
                rf"\s*(上涨|下跌|上升|下降)\s*({_NUMBER})\s*({_QUOTE_UNIT})", clause, re.I)
            if difference:
                end_day, start_day, direction, amount, unit = difference.groups()
                require((start_day, end_day) == tuple(day for day, _ in expected), "incorrect comparison dates")
                require_close_unit(unit)
                require(Decimal(amount) == abs(expected[1][1] - expected[0][1]), "incorrect price change amount")
                # The amount was validated above. Carry the direction into the
                # same consistency check as any other price assertion.
                clause = "收盘价" + direction
            labelled = _CHANGE_LABEL.match(clause)
            explicit_close = re.search(_CLOSE, clause)
            if _REVENUE.search(clause):
                revenue_context, close_context = True, False
            elif explicit_close:
                revenue_context, close_context = False, True
            direction_label = _DIRECTION_LABEL.match(clause)
            direction_text = clause[direction_label.end():] if direction_label else clause
            require(not (close_context and not revenue_context and _UNSUPPORTED_DAILY_STREAK.match(direction_text)),
                    "two closing prices cannot establish each day's direction")
            direction_text = re.sub(rf"^{_COMPARISON}(?:{_PRICE}\s*)?", "", direction_text)
            direction = _STANDALONE_DIRECTION.match(direction_text)
            # A heading can introduce a numeric continuation, but cannot bind a different metric's claim.
            assertions = [*_PRICE_ASSERTION.finditer(clause), *_PRICE_QUOTED_BASE.finditer(clause)]
            if labelled:
                assertions.append(labelled)
            boundaries = [match.span() for match in assertions]
            if direction:
                offset = len(clause) - len(direction_text)
                boundaries.append((offset + direction.start(), offset + direction.end()))
            if _CALCULATION.fullmatch(clause) and (continuation or any(formula.search(clause) for formula in _FORMULAS)):
                boundaries.append((0, 0))
            price = None
            if close_context and not revenue_context:
                price = min(filter(None, (price_claim_extent(clause, *span) for span in boundaries)), default=None)
            yield clause, revenue_context, price
            continuation = price is not None and not _PERCENT.search(clause, price[1], price[2])


def check_close_change(clauses, expected):
    start, end = (price for _, price in expected)
    days = {day for day, _ in expected}
    ordinal_days = dict(zip("一二12", [day for day, _ in expected] * 2, strict=True))
    change = (end / start - 1) * 100
    shown = []
    directions = set()
    for clause, _, price in clauses:
        if price is None and not _ORDINAL_CLOSE.search(clause):
            continue
        ordinals = re.findall(rf"{_DAY_ORDINAL}\s*\(\s*({_DAY})\s*\)", clause)
        require(set(re.findall(_DAY, clause)) <= days and all(ordinal_days[n] == day for n, day in ordinals),
                "closing-price change uses the wrong dates")
        for _, day, value, unit in _ORDINAL_CLOSE.findall(clause):
            require_close_unit(unit)
            require((day, Decimal(value)) in expected, "incorrect quoted closing price")
        if price is None:
            continue
        for baseline in _PRICE_QUOTED_BASE.finditer(clause):
            require_close_unit(baseline["unit"])
            require((baseline["day"] or baseline["label_day"]) == expected[0][0] and Decimal(baseline["value"]) == start,
                    "closing-price comparison uses an incorrect baseline")
        if pair := _RELATIVE_PRICE_PAIR.match(clause, price[1], price[2]):
            require(tuple(map(Decimal, pair.groups())) == (end, start), "closing-price change formula has incorrect operands")
        claim = clause[price[0]:price[2]]
        arithmetic = re.sub(r"\\frac\{([^{}]+)\}\{([^{}]+)\}", r"(\1) / \2", claim)
        scale_spans = set()
        for formula, operands in zip(_FORMULAS, ((end, start, start), (end, start)), strict=True):
            for match in formula.finditer(arithmetic):
                require(tuple(map(Decimal, match.groups())) == operands, "closing-price change formula has incorrect operands")
                if scale := _PERCENT_SCALE.match(arithmetic, match.end()):
                    scale_spans.add(scale.span("value"))
        absolute = _ABSOLUTE_CHANGE.match(claim)
        if absolute:
            values = re.findall(_NUMBER, claim[absolute.end():])
            require(not values or Decimal(values[-1]) == end - start, "closing-price change amount is incorrect")
        if statement := stated_price_change_amount(clause, price):
            operands, amount = statement
            if operands[0] is not None:
                require(tuple(map(Decimal, operands)) == (end, start), "closing-price change formula has incorrect operands")
            require(Decimal(amount[1]) == end - start, "closing-price change amount is incorrect")
        shown.extend(Decimal(match[1]) for match in _PERCENT.finditer(arithmetic)
                     if match.span() not in scale_spans)
        for match in re.finditer(_DIRECTION, claim):
            require(not re.search(r"未|没有|并非", claim[max(0, match.start() - 4):match.start()]),
                    "published direction negates the price movement")
            directions.add(match[0])
    require(bool(shown) and all(abs(value - change) <= Decimal("0.005") for value in shown),
            "requested closing-price change is absent from the body or incorrect")
    expected_directions = _UP if change > 0 else _DOWN if change < 0 else _FLAT
    require(bool(directions) and directions.issubset(expected_directions), "published direction differs from the price movement")


def check_missing_revenue(clauses, expected, bar_count, symbol):
    start, end = (price for _, price in expected)
    instrument = re.compile(rf"(?<!\d){re.escape(symbol)}\s*\({re.escape(INSTRUMENT_NAMES[symbol])}\)")
    gap_subject = re.compile(rf"(?P<gap>缺少|未(?:能)?(?:取得|获取)到?)\s*(?:标的\s*)?{re.escape(symbol)}"
                             rf"(?=\s*{_REVENUE_PERIOD}(?:全年|年度)?\s*(?:{_REVENUE.pattern}))")

    labelled_symbol = re.compile(rf"标的\s*{re.escape(symbol)}(?=\s*的?\s*{_REVENUE_PERIOD}{_REVENUE_SOURCE})")

    comparison_subject = re.compile(
        rf"(?P<verb>比较|对比)\s*{re.escape(symbol)}(?=\s*在\s*{_YEAR_LABEL}\s*(?:与|和|及|至))"
    )

    def without_gap_subject(clause):
        clause = comparison_subject.sub(r"\g<verb>", clause)
        clause = labelled_symbol.sub("", clause)
        return instrument.sub("", gap_subject.sub(r"\g<gap>", clause))

    require(any(revenue and _REVENUE_GAP.search(without_gap_subject(clause)) for clause, revenue, _ in clauses),
            "report does not disclose the missing revenue")
    for clause, revenue, price in clauses:
        # Annual labels are time references. Remaining numbers in that scope have no revenue receipt,
        # including rows that inherit their currency unit from a heading or column name.
        if revenue or _TABLE_PERIOD.match(clause):
            require(not _REVENUE_MOVEMENT.search(clause), "report asserts a revenue movement with no source")
            text = _PERIOD.sub("", _ANNUAL_PAIR.sub("", _TABLE_PERIOD.sub("", without_gap_subject(clause))))
            text = _BAR_COUNT.sub(lambda match: "" if int(match[1]) == bar_count else match[0], text)
            require(not re.search(_NUMBER, text), "report gives a revenue figure or percentage with no source")
        price_label = bool(re.search(_CLOSE, clause))
        price_amounts = {start, end}
        if price is not None and _ABSOLUTE_CHANGE.match(clause[price[0]:]):
            price_amounts.add(end - start)
        statement = stated_price_change_amount(clause, price)
        for amount in _AMOUNT.finditer(clause):
            value, unit = Decimal(amount[1]), amount[2]
            supported = (price is not None and price[1] <= amount.start() < price[2] and unit == "%") or (
                not revenue and (price_label or price is not None) and unit in {"元", "元/股"} and value in price_amounts
            )
            supported = supported or (statement is not None and statement[1].span(1) == amount.span(1)
                                      and value == end - start)
            require(supported, "report gives a revenue figure or percentage with no source")


def check_delivery(detail, artifact, receipt, *, missing):
    """Check runtime-owned state and source rows, independent of answer formatting."""
    verification = detail["step_runs"][0]["data"]["verification"]
    require(verification["execution"] == "completed", "execution did not complete")
    require(verification["review_status"] == "not_requested", "ordinary report entered the review pipeline")
    if missing:
        require(detail["status"] == "degraded" and verification["report"] == "partial"
                and verification["data"] == "insufficient", "real missing revenue must stay partial")
        require(any(row["code"] == "required_data_missing" and row["message"].strip()
                    for row in verification["findings"]), "missing revenue has no data finding")
    else:
        require(detail["status"] == "completed" and verification["report"] == "complete"
                and verification["data"] == "available" and verification["status"] == "not_reviewed"
                and not verification["findings"], "report failed availability criterion")

    analysis = detail["analysis"]
    draft = artifact["composition_input"]["draft"]
    require(bool(draft.strip()) and analysis.startswith(draft), "original answer is absent from the published body")
    require(artifact["published_text"] == artifact["reader_body"] == analysis,
            "persisted body differs from published body")
    require(artifact["document"] is None and artifact["review"] is None and artifact["model_calls"] == 0,
            "ordinary report was subjected to mandatory re-composition or review")
    require(not re.search(r"</?task-report-status>|(?<!\w)(?:missing_data|unfinished)(?!\w)", analysis, re.ASCII),
            "completion declaration leaked into the report")

    expected = [(bar["timestamp"], Decimal(str(bar["close"]))) for bar in receipt["bars"][-2:]]
    symbol = receipt["symbol"]
    expected_tool = "batch_get_bars" if "query_symbols" in receipt else "get_bars"
    receipts = artifact["receipts"]
    require(len(receipts) == 1 and receipts[0]["tool"] == expected_tool,
            "published report lacks its current bar receipt")
    owned = receipts[0]
    require(hashlib.sha256(owned["result"].encode()).hexdigest() == owned["sha256"], "bar receipt digest differs")
    source = json.loads(owned["result"])
    require(source.get("timeframe") == "1d", "bar receipt has the wrong timeframe")
    if expected_tool == "batch_get_bars":
        results = source.get("results", {})
        require(set(results) == set(receipt["query_symbols"]), "batch evidence differs from query scope")
        bars = results.get(symbol, {}).get("bars")
        day_key, price_key = "date", "C"
    else:
        require(source.get("symbol") == symbol, "bar receipt belongs to another instrument")
        bars = source.get("bars")
        day_key, price_key = "timestamp", "close"
    require(bars and len(bars) == len(receipt["bars"]), "receipt lost source rows")
    actual = [(bar[day_key], Decimal(str(bar[price_key]))) for bar in bars[-2:]]
    require(actual == expected, "bar receipt has the wrong closing prices or dates")

    if expected_tool == "batch_get_bars":
        # The frozen provider returns the same series for each queried instrument.
        series = [(bar["timestamp"], bar["close"]) for bar in receipt["bars"]]
        for result in results.values():
            require([(bar["date"], bar["C"]) for bar in result.get("bars", [])] == series,
                    "batch evidence lost or changed a dated close")

    return expected


def check_report(detail, artifact, receipt, *, missing):
    """Compatibility oracle for the fixed prose regression fixtures only."""
    expected = check_delivery(detail, artifact, receipt, missing=missing)
    symbol = receipt["symbol"]
    draft = artifact["composition_input"]["draft"]
    analysis = detail["analysis"]
    expected_tool = artifact["receipts"][0]["tool"]
    body = normalize("NFKC", draft).replace("**", "").replace("`", "").replace(r"\%", "%")
    body = re.sub(r"(?m)^[ \t]{0,3}(?:>[ \t]?)+", "", body)
    body = body.translate(str.maketrans({"−": "-", "÷": "/"}))
    citations = re.compile(r"\[\s*(?:来源\s*:\s*)?(get_bars|batch_get_bars)(?:,\s*(?:1d|unadjusted))*\]")
    require(all(tool == expected_tool for tool in citations.findall(body)), "cited source tool differs from receipt")
    body = citations.sub("", body)
    body = re.sub(r"(\d{4})年(\d{1,2})月(\d{1,2})日",
                  lambda m: f"{m[1]}-{int(m[2]):02}-{int(m[3]):02}", body)
    # Scope also applies to the provenance footer appended after the draft.
    code = re.compile(r"(?<![\w.])(?:SH|SZ|BJ)?(\d{6})(?:\.(?:SH|SZ|BJ))?(?!\w|\.\d)", re.ASCII | re.I)
    codes = set(code.findall(body))
    footer = normalize("NFKC", analysis[len(draft):])
    require(codes.union(code.findall(footer)) <= {symbol}, "published observation belongs to another instrument")
    require(symbol in codes, "published observation needs the requested instrument")
    names = re.findall(rf"(?<!\d){re.escape(symbol)}\s*\(([\u4e00-\u9fff]{{2,16}})\)", body)
    names += re.findall(r"(?:证券简称|股票名称|公司名称|公司简称)\s*:\s*([\u4e00-\u9fff]+)", body)
    # A standalone heading can describe the document rather than the issuer.
    # Match the entire title so a company name prefixed to it is still checked.
    for heading, label in re.findall(
        rf"(?:^|\n)\s*(#+\s*)?([\u4e00-\u9fff]{{2,16}})\s*\({re.escape(symbol)}\)", body
    ):
        if heading and re.fullmatch(r"(?:标的|个股|证券)?(?:行情|收盘价|价格|日线)(?:分析|比较)?报告", label):
            continue
        if _CLOSE_GROUP.fullmatch(label) or re.fullmatch(r"(?:两日|每日)?收盘价(?:比较|对比)", label):
            continue
        names.append(label)
    require(all(name == INSTRUMENT_NAMES.get(symbol) for name in names),
            "published observation names another instrument")

    def expand_day_label(match):
        # An ordinal may abbreviate a date already given in full in the report.
        ordinal, month_day = match.groups()
        day = expected[0 if ordinal in ("一", "1") else 1][0]
        require(day in body and day.endswith("-" + month_day), "closing-price change uses the wrong dates")
        return match[0].replace(month_day, day)

    body = re.sub(rf"{_DAY_ORDINAL}\s*\(\s*(\d{{2}}-\d{{2}})\s*\)", expand_day_label, body)
    # The caption may carry the ticker in the same position as a unit.
    body = re.sub(rf"(?m)^([ \t#]*(?:指定日期|两日|每日)?收盘价(?:数据|明细|列表)?)\s*\({re.escape(symbol)}\)[ \t]*$",
                  r"\1", body)
    observed, remainder = dated_closes(body, expected, symbol)
    require(observed == set(expected), "closing prices are missing, swapped or use the wrong metric")

    clauses = list(report_clauses(remainder, expected, symbol))
    check_close_change(clauses, expected)
    if missing:
        check_missing_revenue(clauses, expected, len(receipt["bars"]), symbol)


def delivery_evidence(detail, artifact, receipt, calls, *, missing, provider="lmstudio"):
    """Bind the original model answer to this run and prepare independent reading."""
    from trade_compass_agent.runtime.loop import _build_provenance_footer

    expected = check_delivery(detail, artifact, receipt, missing=missing)
    verification = detail["step_runs"][0]["data"]["verification"]
    require(artifact["run_id"] == verification["run_id"] == detail["id"], "wrong report run")
    for key in ("execution", "report", "data", "review_status", "status", "findings"):
        require(artifact["verification"][key] == verification[key], "stored verification differs from API")
    require(not artifact.get("review_valid") and not artifact.get("factual_model_calls")
            and not artifact.get("body_review_model_calls"), "unexpected review")
    tool = artifact["receipts"][0]["tool"]
    if provider == "codex":
        require(len(calls) == 1 and calls[0].get("operation") == "native_agent"
                and calls[0].get("provider") == provider and not calls[0].get("incomplete_reason")
                and calls[0]["granted_tools"] == [tool]
                and [t["name"] for t in calls[0]["tool_calls"]] == [tool]
                and calls[0]["tool_calls"][0].get("result_sha256") == artifact["receipts"][0]["sha256"],
                "expected one native turn, one authorized tool and a complete original answer")
    else:
        require(provider == "lmstudio" and len(calls) == 2 and [t["name"] for t in calls[0]["tool_calls"]] == [tool]
                and not calls[1]["tool_calls"], "expected exactly one tool turn and one original answer")
    answer = calls[-1]["content"] or ""
    body, separator, declaration = answer.rstrip().rpartition("\n")
    require(separator and declaration.strip().startswith("<task-report-status>")
            and declaration.strip().endswith("</task-report-status>"), "missing final completion declaration")
    require(body.strip() == artifact["composition_input"]["draft"], "model answer rewritten before publication")
    footer = _build_provenance_footer([(tool, artifact["receipts"][0]["result"])])
    require(detail["analysis"] == body.strip() + footer, "extra text appended to model answer")
    if "query_symbols" not in receipt:
        require(json.loads(artifact["receipts"][0]["result"]) == receipt, "frozen source changed")
    # These are source expectations, not claims inferred from the answer.
    start, end = expected
    return {"answer_sha256": hashlib.sha256(detail["analysis"].encode()).hexdigest(),
            "expected_symbol": receipt["symbol"], "expected_unit": "元/股",
            "expected_closes": [[day, str(price)] for day, price in expected],
            "expected_change_percent": str((end[1] / start[1] - 1) * 100),
            "expected_revenue_gap": missing}


def matches_frozen_stock(args, symbol):
    from trade_compass_agent.data.providers import ProviderError, split_symbol

    requested = args.get("symbol")
    if not isinstance(requested, str) or args.get("asset_type", "stock") != "stock":
        return False
    try:
        return split_symbol(requested) == split_symbol(symbol)
    except ProviderError:
        return False


def record_native_turn(client, expected_tool, calls, path):
    """Observe the actual native adapter, retaining its tool callback and single final answer."""
    original = client.run_agent

    def run(messages, *, tools, execute_tool, **kwargs):
        require(not calls, "unexpected second native turn")
        row = {"operation": "native_agent", "provider": client.name, "model": client.model,
               "granted_tools": [t.get("function", t)["name"] for t in tools], "tool_calls": []}
        calls.append(row)

        def observe(tc):
            require(not row["tool_calls"] and tc.name == expected_tool, "unexpected native tool invocation")
            observed = {"name": tc.name, "arguments": tc.arguments}
            row["tool_calls"].append(observed)
            result = execute_tool(tc)
            observed["result_sha256"] = hashlib.sha256(result.encode()).hexdigest()
            return result

        try:
            require(row["granted_tools"] == [expected_tool], "executor capability scope was not applied")
            answer = original(messages, tools=tools, execute_tool=observe, **kwargs)
            require(answer.provider == client.name and answer.model == client.model, "native model changed")
            row.update(content=answer.content, incomplete_reason=answer.incomplete_reason)
            return answer
        finally:
            path.write_text(json.dumps(calls, ensure_ascii=False, indent=2))
    return run


def worker(root, case, model, fact_model="", provider="lmstudio"):
    from dataclasses import replace
    from unittest.mock import patch

    state = root / ("continued-state" if case in {"first", "continued"} else case + "-state")
    state.mkdir(exist_ok=True)
    os.chdir(state)
    for key in list(os.environ):
        if key.startswith("TRADE_COMPASS_"):
            del os.environ[key]
    (state / ".env").touch()
    (state / "config.yaml").write_text("llm:\n  provider: disabled\n")
    os.environ.update(TRADE_COMPASS_HOME=str(state), TRADE_COMPASS_CONFIG=str(state/"config.yaml"),
                      TRADE_COMPASS_ENV_FILE=str(state/".env"),
                      TRADE_COMPASS_DATA_DIR=str(state/"data"),
                      TRADE_COMPASS_MEMORY_DIR=str(state/"memory"), TRADE_COMPASS_NO_SCHEDULER="true")
    from fastapi.testclient import TestClient
    from trade_compass_agent.config import AppConfig, AgentConfig, LLMConfig
    from trade_compass_agent.llm.providers import create_chat_client, llm_request_deadline
    from trade_compass_agent.ops.prompt_jobs import PromptJob, PromptJobExecutor
    from trade_compass_agent.ops.run_store import SqliteRunStore
    from trade_compass_agent.runtime.loop import AgentLoop
    from trade_compass_agent.web.app import create_app

    config = AppConfig(data_dir=state/"data", memory_dir=state/"memory", data_provider="sample",
                       llm=LLMConfig(provider=provider, model=model, api_key_env="", max_retries=0, timeout=180,
                                     local_report_review_model=fact_model),
                       agent=AgentConfig(learning_enabled=False, llm_session_titles=False, max_tool_rounds=3))
    config = replace(config, scheduler=replace(config.scheduler, enabled=False),
                     mobile=replace(config.mobile, enabled=False))
    receipt = receipt_for(case)
    dates = [b["timestamp"] for b in receipt["bars"][-2:]]
    prompt = (f"只调用一次get_bars读取002415日K线。仅报告返回数据中{dates[0]}和{dates[1]}的日期及收盘价，"
              "写明标的002415和收盘价单位元/股。只比较第二日收盘价相对第一日收盘价的变动比例和方向，"
              "不分别判断每天的涨跌。不列其他标的，不预测未来，不交易、不写记忆、不通知。"
              "按定时报告的完成状态约定提交末行状态。")
    expected_tool = "get_bars"
    if case == "large":
        expected_tool = "batch_get_bars"
        prompt = prompt.replace("只调用一次get_bars读取002415日K线。",
            "只调用一次batch_get_bars，symbols=" + ",".join(LARGE_SYMBOLS)
            + "，limit=30，summary_only=false，读取这些标的日K线。仅分析002415。")
        prompt += "批量代码只传给工具，报告只需引用所用工具和002415的两日数据。"
    if case == "missing":
        prompt += ("还须比较2025年与2024年全年营收，这是必需资料。若回执没有营收，正文保留缺口，"
                   "在末行完成状态的 missing_data 中也记录缺少这两年的全年营收，不调用其他工具。")
    job = PromptJob(id="release-report", name="release acceptance", prompt=prompt,
                    schedule="sat 23:59", enabled=False, delivery_channels=())
    previous = {p.name: p.read_bytes() for p in (state/"data/agent_sessions").glob("*.jsonl")}
    tools, calls = [], []
    real = create_chat_client(config)
    require(real.name == provider and real.model == model, "requested model profile unavailable")
    profile = {"provider": real.name, "model": real.model,
               "fact_model": fact_model,
               "context_window": getattr(real, "context_window", None),
               "response_token_limit": getattr(real, "response_token_limit", None)}
    if provider == "codex":
        from trade_compass_agent.llm.native import NativeAgentClient

        require(isinstance(real, NativeAgentClient) and not fact_model, "expected Codex alone")
        real.run_agent = record_native_turn(real, expected_tool, calls, root/f"{case}-calls.json")

    class Client:
        def __getattr__(self, name):
            return getattr(real, name)

        def stream_complete(self, messages, **kwargs):
            require(len(calls) < 8, "fixed model-call budget exceeded")
            row = {"tools_available": bool(kwargs.get("tools"))}
            if row["tools_available"]:
                row["granted_tools"] = [tool["function"]["name"] for tool in kwargs["tools"]]
                require(row["granted_tools"] == [expected_tool], "executor capability scope was not applied")
            calls.append(row)
            answer = real.stream_complete(messages, **kwargs)
            row.update(content=answer.content, tool_calls=[{"name": t.name, "arguments": t.arguments} for t in answer.tool_calls])
            (root/f"{case}-calls.json").write_text(json.dumps(calls, ensure_ascii=False, indent=2))
            return answer

        complete = stream_complete

    def frozen(_registry, name, arguments):
        args = json.loads(arguments) if isinstance(arguments, str) else arguments
        tools.append(name)
        require(tools == [expected_tool] and args.get("timeframe", "1d") == "1d"
                and type(args.get("limit", 60)) is int and args.get("limit", 60) >= len(receipt["bars"]),
                "unexpected business tool, insufficient window or repeated read")
        if case == "large":
            require(set(args.get("symbols", "").split(",")) == set(LARGE_SYMBOLS)
                    and args.get("summary_only") is False, "large fixture requires full batch data")
            return large_payload(args)
        require(matches_frozen_stock(args, receipt["symbol"]), "unexpected instrument")
        return json.dumps(receipt)

    def deny_delivery(_router, _run, delivery):
        require(not delivery.channels, "acceptance cannot deliver notifications")

    with patch("trade_compass_agent.runtime.loop.create_chat_client", lambda _: real if provider == "codex" else Client()), \
         patch("trade_compass_agent.runtime.loop.shared_consolidation_worker", lambda **_: None), \
         patch.object(AgentLoop, "_maybe_background_review", lambda *a, **kw: None), \
         patch("trade_compass_agent.runtime.tools.registry.ToolRegistry.execute", frozen), \
         patch("trade_compass_agent.ops.delivery.DeliveryRouter.deliver", deny_delivery), \
         patch("trade_compass_agent.web.api.load_app_config", lambda: config), \
         patch("trade_compass_agent.web.agent_api.load_app_config", lambda: config), \
         llm_request_deadline(time.monotonic() + CASE_DEADLINE_SECONDS):
        runs = SqliteRunStore(config.data_dir/"scheduler.db")
        PromptJobExecutor(config, runs, tool_whitelist={expected_tool}).execute(job)
        run = runs.recent_runs(job_id="custom:"+job.id)[0]
        api = TestClient(create_app())
        response = api.get("/api/jobs/runs/"+run.id)
        require(response.status_code == 200, "run unavailable through API")
        detail = response.json()
        (root/f"{case}-run.json").write_text(json.dumps(detail, ensure_ascii=False, indent=2))
        require(detail.get("status") in {"completed", "degraded"},
                "scheduled task did not produce a report: " + str(detail.get("error") or detail.get("status")))
        require(tools == [expected_tool], "current run did not fetch its own evidence")
        for name, contents in previous.items():
            require((state/"data/agent_sessions"/name).read_bytes().startswith(contents), "history rewritten")
        verification = detail["step_runs"][0]["data"]["verification"]
        raw = (state/"data/report_artifacts"/(verification["artifact_id"]+".json")).read_bytes()
        require(hashlib.sha256(raw).hexdigest() == verification["artifact_sha256"], "report digest differs")
        artifact = json.loads(raw)
        reading = delivery_evidence(detail, artifact, receipt, calls, missing=case == "missing", provider=provider)
        sid = detail["step_runs"][0]["data"]["session_id"]
        if case == "continued":
            first = json.loads((root/"first-run.json").read_text())
            require(first["step_runs"][0]["data"]["session_id"] == sid, "continuation changed daily session")
            require(api.get("/api/jobs/runs/"+first["id"]).json() == first, "prior run changed after restart")
        messages = api.get("/api/agent/sessions/"+sid).json()["messages"]
        require(messages[-1]["content"] == detail["analysis"], "session and report disagree")
        return {"case": case, "passed": True, "reading": reading, "run_id": run.id, "status": detail["status"],
                "model_calls": len(calls) + artifact.get("factual_model_calls", 0) + artifact.get("body_review_model_calls", 0),
                "factual_model_calls": artifact.get("factual_model_calls", 0),
                "body_model_calls": artifact.get("body_review_model_calls", 0),
                "tools": tools, "real_business_calls": 0, "profile": profile}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--provider", choices=("lmstudio", "codex"), default="lmstudio")
    parser.add_argument("--fact-model", default="", help="Independent local LM Studio factual reviewer")
    parser.add_argument("--worker", choices=CASES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.provider == "codex" and args.fact_model:
        parser.error("Codex acceptance must not configure a local fact model")
    root, wheel = args.output.resolve(), args.wheel.resolve()
    os.umask(0o077)
    if args.worker:
        try:
            result = worker(root, args.worker, args.model, args.fact_model, args.provider)
        except Exception as exc:
            result = {"case": args.worker, "passed": False, "error": str(exc)}
        (root/f"{args.worker}-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result["passed"] else 1)
    require(not root.is_relative_to(Path(__file__).resolve().parents[1]), "output must be outside checkout")
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    os.chdir(root)
    verify = runpy.run_path(str(Path(__file__).with_name("release_acceptance.py")))["verify_installed_wheel"]
    result = {"passed": False, "mode": "real-model", "provider": args.provider, "model": args.model,
              "scope": "execution, receipts and verbatim delivery", "independent_reading_required": True,
              "fact_model": args.fact_model,
              "cases": [], "case_plan": list(CASES), "retries": 0, "business_tools": "synthetic frozen",
              "capability_profile": "executor whitelist: only each case's frozen query tool",
              "case_deadline_seconds": CASE_DEADLINE_SECONDS, "worker_timeout_seconds": WORKER_TIMEOUT_SECONDS,
              "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    try:
        result.update(verify(wheel))
        # Freeze the plan before any inference; retain every result, including failures.
        (root/"plan.json").write_text(json.dumps(result, indent=2))
        for case in CASES:
            require(hashlib.sha256(Path(__file__).read_bytes()).hexdigest() == result["harness_sha256"],
                    "harness changed during acceptance")
            with (root/f"{case}.log").open("w") as log:
                try:
                    child = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()),
                        "--worker", case, "--wheel", str(wheel), "--output", str(root), "--model", args.model,
                        "--provider", args.provider, "--fact-model", args.fact_model],
                        stdout=log, stderr=subprocess.STDOUT, timeout=WORKER_TIMEOUT_SECONDS)
                    path = root/f"{case}-result.json"
                    entry = json.loads(path.read_text()) if path.exists() else {"case": case, "passed": False}
                    entry["passed"] = entry["passed"] and child.returncode == 0
                except subprocess.TimeoutExpired:
                    entry = {"case": case, "passed": False, "error": "wall deadline exceeded"}
            result["cases"].append(entry)
        result["passed"] = all(c["passed"] for c in result["cases"])
    finally:
        (root/"acceptance.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
