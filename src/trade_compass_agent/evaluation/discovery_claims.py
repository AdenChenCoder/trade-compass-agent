"""Publication holds for directly comparable claims. This never certifies a thesis."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re
import unicodedata

from trade_compass_agent.runtime import report_metrics as metrics


_DIGIT = re.compile(r"\d")
_AMOUNT = re.compile(
    r"(?<![\d.])(" + metrics._NUMBER + r")\s*(?:(亿|万)?\s*(个百分点|股|%|(?:美|港|欧|日)?元)(?!/)"
    r"|(亿|万)(?=\s*(?:$|[,、()]|高于|低于|大于|小于)))")
_ROLE = re.compile(r"上年同期|上一同期|去年同期|上期|本期|当期|报告期")
_RELATION = re.compile(r"高于|大于|低于|小于|增至|降至|升至|跌至|增加到|下降到")
_CHANGE = re.compile(r"(?:同比)?(增加|减少|增长|下降)了?$")
_SCALE = {"亿": metrics._SCALE["亿元"], "万": metrics._SCALE["万元"], None: Decimal(1)}
_FIELDS = {"TOTAL_OPERATE_INCOME": ("营业总收入", "元"), "PARENT_NETPROFIT": ("归母净利润", "元"),
           "SJLTZ": ("归母净利润", "%"), "YSTZ": ("营业总收入", "%")}


@dataclass(frozen=True)
class Reading:
    metric: str
    unit: str
    value: Decimal
    precision: Decimal
    role: str
    period: str | None
    change: bool = False


def reported_figures(receipt):
    """Preview only the dated, same-issuer cumulative fields from the checked receipt."""
    facts = []
    for row in receipt["result"].get("rows") or ():
        if not isinstance(row, dict) or row.get("SECUCODE") != receipt["subject"]:
            continue
        try:
            period = date.fromisoformat(str(row.get("REPORTDATE"))[:10])
        except ValueError:
            continue
        for key in _FIELDS:
            if (value := metrics._number(row.get(key))) is not None:
                facts.append(dict(field=key, period=f"{period.year}:01-{period.month:02d}", value=str(value)))
    return facts


def _sentences(text):
    # Normalize once before filtering. Full-width and compatibility digits
    # belong to the same numeric grammar as the rest of the claim.
    return [s for s in re.split(r"[。；;！\n]", unicodedata.normalize("NFKC", text)) if _DIGIT.search(s)]


def _normalized_readings(text):
    """Bind a value to its immediate label. Never match on a date, number or other clause alone."""
    end, period, label = 0, None, ""
    rows = []
    for match in _AMOUNT.finditer(text):
        prefix, end = text[end:match.start()], match.end()
        if re.search(metrics._NONFACT, prefix):
            break
        period = metrics._period(prefix) or period
        roles = _ROLE.findall(prefix)
        role = ("current" if roles[-1] in {"本期", "当期", "报告期"} else "prior") if roles else ""
        tail = re.split(r"[,、()]", prefix)[-1].strip().replace(" ", "")
        if not rows and tail.endswith(("高于", "低于", "大于", "小于", "超过", "不足")):
            continue
        if not role and tail.endswith(("从", "由")):
            role = "prior"
        if not role and tail.endswith(("至", "增加到", "下降到")):
            role = "current"
        negative = tail.endswith("负")
        tail = re.sub(r"(?:为|约|达|实现|[:=]|负|人民币)+$", "", tail)
        change = _CHANGE.search(tail)
        if change:
            tail = tail[:change.start()]
        tail = _RELATION.sub("", _ROLE.sub("", metrics._PERIOD.sub("", tail))).rstrip("从由")
        # A threshold, a bound on a forecast or a ratio is not a reported level.
        if tail:
            label = metrics._METRICS.get(tail, tail)
        value, scale = metrics._number(match[1]), _SCALE[match[2] or match[4]]
        if value is None:
            continue
        if negative or change and change[1] in {"减少", "下降"}:
            value = -abs(value)
        precision = Decimal(1).scaleb(value.as_tuple().exponent) * scale / 2
        rows.append(Reading(label, match[3] or "元", value * scale, precision, role, period, bool(change)))
    return rows


def _same_measure(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    # Never turn a qualified metric (e.g. a different profit basis) into its parent.
    if a in metrics._ALIASES or b in metrics._ALIASES:
        return False
    return min(len(a), len(b)) >= 3 and (a.endswith(b) or b.endswith(a))


def _wrong_direction(text, rows):
    if len(rows) != 2 or rows[0].unit != rows[1].unit or not _same_measure(rows[0].metric, rows[1].metric):
        return False
    amounts = list(_AMOUNT.finditer(text))
    if len(amounts) != 2:
        return False
    operator = _RELATION.search(text, amounts[0].end(), amounts[1].start())
    if not operator:
        return False
    greater = operator[0] in {"高于", "大于", "降至", "跌至", "下降到"}
    return rows[0].value <= rows[1].value if greater else rows[0].value >= rows[1].value


def _change(claim, rows):
    # Derive a change only from two identified endpoints in the same passage.
    levels = {r.role: r for r in rows if r.role and not r.change}
    if len(rows) != 2 or not {"prior", "current"} <= levels.keys():
        return
    old, new = levels["prior"], levels["current"]
    if old.unit != new.unit:
        return
    delta = new.value - old.value
    if (old.unit == claim.unit != "%") or (old.unit == "%" and claim.unit == "个百分点"):
        return delta
    if claim.unit == "%" and old.value > 0:
        return delta / old.value * 100


def _check(claim, passages):
    # Keep contradictory readings. A supporting source cannot cancel conflicting evidence.
    results, other_basis = set(), False
    for passage in passages:
        rows = []
        for r in passage:
            if not _same_measure(claim.metric, r.metric):
                continue
            if claim.period and r.period and claim.period != r.period:
                if claim.period[:5] == r.period[:5] and claim.period[-2:] == r.period[-2:]:
                    other_basis = True
                continue
            rows.append(r)
        if claim.change and rows and not any(r.change for r in rows):
            delta = _change(claim, rows)
            if delta is not None:
                results.add(abs(delta - claim.value) < claim.precision)
            continue
        if claim.role and any(r.role == claim.role for r in rows):
            rows = [r for r in rows if r.role == claim.role]
        for row in rows:
            if row.change != claim.change or (claim.role and row.role and row.role != claim.role):
                continue
            if row.unit != claim.unit:
                results.add(None)
            else:
                results.add(abs(row.value - claim.value) < max(row.precision, claim.precision))
    if results == {False}:
        return "conflict"
    if False in results or results == {None} or (not results and other_basis):
        return "ambiguous"


def _passages(note, proof, symbol):
    """Read every comparable source, only for issuers with an actual quantitative claim."""
    for row in proof.get("observations") or [proof]:
        if row.get("subject", note["subject"]).partition(".")[0] != symbol:
            continue
        for sentence in _sentences(row.get("excerpt") or ""):
            if values := _normalized_readings(sentence):
                yield values
        for fact in row.get("figures", ()):
            metric, unit = _FIELDS[fact["field"]]
            yield [Reading(metric, unit, Decimal(fact["value"]), Decimal(0), "", fact["period"], unit == "%")]


def conflict(note, proof):
    """Scope by issuer. Unmatched prose remains unverified, never certified as supported."""
    if note["action"] not in {"alert", "correct"} or not proof or proof["status"] != "observed":
        return None
    issuers = {}
    default = None if note.get("members") else note["subject"].partition(".")[0]
    finding = re.sub(r"(?<!\d)(\d{6})\.(?:SH|SZ|BJ)\b", r"\1 ", note["finding"], flags=re.I)
    for text, symbol, _ in metrics._segments(finding, default):
        text = re.sub(metrics._SYMBOL, "", text)
        for sentence in _sentences(text):
            claims = _normalized_readings(sentence)
            if _wrong_direction(sentence, claims):
                return "conflict"
            if claims and symbol not in issuers:
                issuers[symbol] = list(_passages(note, proof, symbol))
            for reading in claims:
                if issue := _check(reading, issuers[symbol]):
                    return issue
    return None


def _assertion(text):
    return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", text)).casefold()


def same_observation(left, right, *, same_source, excerpt):
    """Conservative identity hint for a proposed new topic. Never merge two original reports."""
    a, b = _assertion(left), _assertion(right)
    if (min(len(a), len(b)) >= 8 and (a.startswith(b) or b.startswith(a))
            and re.findall(metrics._NUMBER, left) == re.findall(metrics._NUMBER, right)):
        return True
    if not same_source or not excerpt:
        return False
    if a and a == b and a in _assertion(excerpt):
        return True
    x, y = (_normalized_readings(unicodedata.normalize("NFKC", text)) for text in (left, right))
    if not x or {(r.unit, r.value) for r in x} != {(r.unit, r.value) for r in y}:
        return False
    return all(any(_same_measure(r.metric, s.metric) and r.value == s.value and r.unit == s.unit
                   and r.period == s.period and r.change == s.change for s in y) for r in x)
