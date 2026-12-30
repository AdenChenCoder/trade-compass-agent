"""Strict original report cells. Never infer a numeric premise from flattened page text."""
from datetime import date
from decimal import Decimal
import re

TITLES = {3: "第一季度报告", 6: "半年度报告摘要", 9: "第三季度报告", 12: "年度报告摘要"}
TITLE = re.compile(r"([12][0-9]{3})年(" + "|".join(TITLES.values()) + ")")
PARENT = "归属于上市公司股东的净利润"


def report_title(end):
    return f"{end.year}年{TITLES[end.month]}"


def _headings(end):
    if end.month == 12:
        return f"{end.year}年", f"{end.year-1}年"
    if end.month == 9:
        return "年初至报告期末", "本报告期"
    return "本报告期", "上年同期"


def _column(rows, current, other):
    """Identify the cumulative column by header, never by the offset from the label."""
    found = [(n, row.index(current)) for n, row in enumerate(rows)
             if row.count(current) == row.count(other) == 1]
    if len(found) == 1:
        return found[0]


def _cell(page, table, end):
    rows = [["".join((c or "").split()) for c in row] for row in table["rows"]]
    column = _column(rows, *_headings(end))
    if not column or not table.get("row_cells"):
        return
    n, j = column
    context = "".join(table.get("context_before", "").split()).replace(":", "：")
    units = re.findall(r"单位：([^，,。；;]+?)(?=币种：|[，,。；;]|$)", context)
    if (any(u != "元" for u in units) or re.search(r"币种：(?!人民币)", context)):
        return
    for i, row in enumerate(rows):
        if i <= n or len(row) <= j:
            continue
        # A comparison column can precede this one. Require exactly one row heading.
        headings = [c for c in row[:j] if c and not re.fullmatch(r"[-0-9,.]+", c)]
        if headings != [PARENT+"（元）"] and not (headings == [PARENT] and units):
            continue
        boxes = table["row_cells"]
        head, value = boxes[n][j], boxes[i][j]
        if not head or not value or head[::2] != value[::2]:
            continue
        amount = table["rows"][i][j]
        if (not isinstance(amount, str) or not re.fullmatch(r"-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\.[0-9]{2}",
                                                            amount.strip()) or len(amount) > 24):
            continue
        number = Decimal(row[j].replace(",", ""))
        if Decimal(str(float(number))) != number:
            continue
        yield dict(period=str(end), amount_yuan=float(number), page=page["page"], table=table["index"],
                   row=i+1, column=j+1)


def filed_profit(parsed, blocks):
    """Only the identified issuer's unambiguous, delivered table. Keep cell provenance."""
    if parsed["limitations"] or not parsed["pages"] or parsed["pages"][0]["page"] != 1:
        return
    cover = "".join(parsed["pages"][0]["text"].split())[:240]
    dates = set(TITLE.findall(cover))
    if len(dates) != 1:
        return
    year, title = dates.pop()
    month = next(m for m, label in TITLES.items() if label == title)
    end = date(int(year), month, 31 if month in (3, 12) else 30)
    matches = [cell for p in parsed["pages"] for t in p.get("tables", []) for cell in _cell(p, t, end)]
    # Accept only a fully delivered page. The flat text may interleave wrapped table cells.
    if len(matches) == 1 and (len(blocks) == 1 or matches[0]["page"] < blocks[1]["first"]):
        return matches[0]


_GUIDANCE = {"第一季度": (3, 31), "半年度": (6, 30), "前三季度": (9, 30), "年度": (12, 31)}
_AMOUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_RANGE = re.compile(rf"(盈利：|亏损：)?({_AMOUNT})(万元|元)?[～~—–至-]({_AMOUNT})(万元|元)?")
_PREVIOUS = re.compile(rf"(盈利：|亏损：|-)?({_AMOUNT})(万元|元)?")


def _amount(token, sign, unit):
    if len(token) > 24:
        return
    number = Decimal(token.replace(",", ""))
    scale = 10000 if unit == "万元" else 1
    value = number*scale * (-1 if sign in ("亏损：", "-") else 1)
    step = Decimal(1).scaleb(number.as_tuple().exponent)*scale
    if step >= Decimal("0.01") and abs(value) < 10**16 and Decimal(str(float(value))) == value:
        return float(value), float(step)


def _guidance_table(page, table, end):
    """Verify column spans even for a merged range next to the comparative amount."""
    context = "".join(table.get("context_before", "").split()).replace(":", "：")
    interval = rf"{end.year}年1月1日[至—–-]{end.year}年{end.month}月{end.day}日"
    if not re.search(interval, context) or re.search(r"币种：(?!人民币)", context):
        return
    unit = re.search(r"单位：(万元|元)(?:币种：人民币)?$", context)
    if "单位：" in context and not unit:
        return
    rows = [["".join((c or "").split()).replace(":", "：") for c in row] for row in table["rows"]]
    column = _column(rows, "本报告期", "上年同期")
    if not column or not table.get("row_cells"):
        return
    n, first = column
    j = rows[n].index("上年同期")
    if j <= first:
        return
    for i in range(n+1, len(rows)):
        row = rows[i]
        if len(row) <= j or "".join(row[:first]) != PARENT:
            continue
        boxes = table["row_cells"]
        head, value = boxes[n][j], boxes[i][j]
        if not head or not value or head[::2] != value[::2]:
            continue
        current = _RANGE.fullmatch("".join(row[first:j]))
        previous = _PREVIOUS.fullmatch(row[j])
        if not current or not previous:
            continue
        sign, lo, left, hi, right = current.groups()
        prior_sign, amount, prior_unit = previous.groups()
        units = {v for v in (left, right, prior_unit, unit and unit[1]) if v}
        if len(units) != 1 or not unit and not (left and right and prior_unit):
            continue
        scale = units.pop()
        lower, upper, base = _amount(lo, sign, scale), _amount(hi, sign, scale), _amount(amount, prior_sign, scale)
        if not (lower and upper and base) or lower[0] > upper[0]:
            continue
        yield dict(period=str(end), low=lower[0], high=upper[0], previous_yuan=base[0], step_yuan=base[1],
                   page=page["page"], table=table["index"], row=i+1, column=j+1)


def guidance_comparison(parsed, blocks):
    """Comparative supplied by the issuer, not the new period's actual or an analyst estimate."""
    if parsed["limitations"] or not parsed["pages"] or parsed["pages"][0]["page"] != 1:
        return
    cover = "".join(parsed["pages"][0]["text"].split())[:240]
    dates = set(re.findall(r"([12][0-9]{3})年(" + "|".join(_GUIDANCE) + ")业绩预告", cover))
    if len(dates) != 1:
        return
    year, title = dates.pop()
    end = date(int(year), *_GUIDANCE[title])
    matches = [cell for p in parsed["pages"] for t in p.get("tables", []) for cell in _guidance_table(p, t, end)]
    if len(matches) == 1 and (len(blocks) == 1 or matches[0]["page"] < blocks[1]["first"]):
        return matches[0]
