"""Have the Bot reconcile the evidence boundaries of a gold review before delivery."""

from __future__ import annotations

from datetime import date
import json
import logging
import math
import re

from trade_compass_agent.runtime.exceptions import TurnInterruptedError
from trade_compass_agent.runtime.tools.gold_review import FUND_RETURN_CHART, HUAAN, INTERNATIONAL_SPOT_HISTORY, TOOL, report_facts

logger = logging.getLogger(__name__)

_REVIEW = """为用户写一份简洁的黄金复盘正文。以已核实走势开头，再解释证据支持的原因和仍无法判断的部分。
上方已有未复权收盘价和复盘区间，末尾已有缺项清单。正文不要复述这些栏目、写作过程或字段名。
草稿只供参考，保留有依据的分析、原有提醒条件和观察清单，建议阈值须标明为建议。
区分日内最低价、报价、净值和收盘价。不同覆盖范围或不同时间的参考走势不能替代归因。
若汇率或跟踪偏差缺项，不能完整拆分涨跌原因，也不能推测缺项因素的方向、数值、上限或下限。
折溢价变化不是产品因素合计，ETF 与境内金的收益差不是基金跟踪偏差。基金总回报与基准分别判断。
黄金数据日期用所给日期标记引用。外部事件日期沿用其原始来源。只返回用户需要的 Markdown 正文。"""

_REQUIRED = {
    "international_gold_return": "国际金价区间涨跌",
    "fund_total_return": "基金区间总回报",
    "fx_contribution_to_cny_gold": "汇率归因",
    "fund_tracking_difference": "基金正式跟踪偏差",
    "close_premium_change": "收盘折溢价区间变化",
}

_DATE_REFERENCE = re.compile(r"\{\{日期:([^{}\n]+)\}\}")


def _date_references(receipts):
    days = set()
    for receipt in receipts:
        for series in receipt.get("series", {}).values():
            for endpoint in ("first", "last"):
                day = series.get(endpoint, {}).get("date")
                if day:
                    days.add(day)
        for calculation in receipt["calculations"]:
            days.update(row["date"] for group in calculation.get("operands", ()) for row in group)
    return {f"{{{{日期:{index}}}}}": day for index, day in enumerate(sorted(days), 1)}


def _comparison_period(receipt):
    for calculation in receipt["calculations"]:
        if calculation["metric"] == "etf_price_return" and calculation["data_status"] == "available":
            first, last = calculation["operands"][0]
            return first["date"], last["date"]
    return None


def _closing_observation(receipts):
    """Use the last raw close of the latest requested window, regardless of NAV coverage."""
    latest_end = max(receipt["end_date"] for receipt in receipts)
    observations = {}
    for receipt in receipts:
        start, end = receipt["start_date"], receipt["end_date"]
        if end != latest_end:
            continue
        series = receipt.get("series", {}).get("etf_close_cny_per_share", {})
        if series.get("data_status") != "available":
            continue
        row = series.get("last", {})
        day, value = row.get("date"), row.get("value")
        if not isinstance(day, str) or type(value) not in {int, float} or not math.isfinite(value) or value <= 0:
            continue
        try:
            in_window = date.fromisoformat(start) <= date.fromisoformat(day) <= date.fromisoformat(end)
        except ValueError:
            continue
        if in_window:
            observations.setdefault(day, set()).add(value)
    if not observations:
        return "缺项，本次未取得该区间的未复权场内收盘价。", True
    day = max(observations)
    if len(observations[day]) != 1:
        return f"{day} 缺项，同日未复权收盘回执不一致。", True
    value, = observations[day]
    return f"{day} · {value} 元/份", False


_CLOCK = re.compile(r"(?<![\d:])(?:[01]?\d|2[0-3])[:：][0-5]\d(?!\d)")


def _review_draft(draft, request, evidence):
    # Keep times from the user's task (including reminder conditions) and
    # tools. A time invented in a model draft must not seed the final report.
    def key(match):
        return match[0].replace("：", ":").zfill(5)

    times = {key(m) for text in (request, *(raw for _, raw in evidence if isinstance(raw, str)))
             for m in _CLOCK.finditer(text)}
    return _CLOCK.sub(lambda m: m[0] if key(m) in times else "未核实的时点", draft)


def _writing_fact(fact):
    rows = [row for group in json.loads(fact.scope)["operands"] for row in group]
    sources = sorted({row["source_url"] for row in rows})
    item = {"指标": fact.label, "数值": fact.display_value(), "单位": fact.unit,
            "日期": fact.observed_at, "来源": sources}
    if fact.metric == "fund_total_return":
        if FUND_RETURN_CHART in sources:
            item["口径"] = "天天基金累计收益率曲线换算，保留两位小数"
        elif rows and all(HUAAN in row.get("supporting_source_urls", []) for row in rows):
            item["口径"] = "两端官方单位净值，华安披露期间无分红或拆分"
    return item


def finish_gold_review(draft, evidence, call, check_active, *, request=""):
    """Run a final read-only writing step for gold reports with unmeasured inputs."""
    evidence = list(evidence)
    by_period = {}
    receipts = []
    for name, raw in evidence:
        if name != TOOL:
            continue
        try:
            receipt = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if (not isinstance(receipt, dict) or receipt.get("symbol") != "SH:518880"
                or not isinstance(receipt.get("calculations"), list)):
            continue
        receipts.append(receipt)
        by_period[(receipt["start_date"], receipt["end_date"])] = receipt
    unresolved = {
        period: [row for row in receipt["calculations"]
                 if row["metric"] in _REQUIRED and row["data_status"] != "available"]
        for period, receipt in by_period.items()
    }
    if not by_period:
        return draft, False

    date_references = _date_references(by_period.values())
    close_text, close_missing = _closing_observation(receipts)
    closing_line = "**518880 收盘（未复权）** · " + close_text
    periods = {period for receipt in by_period.values() if (period := _comparison_period(receipt))}
    comparison_line = ""
    if periods:
        comparison_line = "**复盘区间** · " + "；".join(f"{start} 至 {end}" for start, end in sorted(periods))
    has_gaps = close_missing or any(unresolved.values())
    check_active()
    notes = []
    for (start, end), missing in unresolved.items():
        period = _comparison_period(by_period[(start, end)])
        period_text = f"{period[0]} 至 {period[1]}" if period else f"查询范围 {start} 至 {end}"
        for row in missing:
            reason = row.get("reason", "")
            description = f" · {reason}" if reason.startswith("缺少 ") else "缺少可核实的输入"
            notes.append(f"- {period_text} · {_REQUIRED[row['metric']]}{description}。")
    known_gaps = "### 数据缺项\n\n" + "\n".join(notes) if notes else ""
    spot_credit = ""
    if any(receipt.get("series", {}).get("international_gold_usd_per_oz", {}).get(
        "first", {}).get("source_url", "").startswith(INTERNATIONAL_SPOT_HISTORY + "?") for receipt in by_period.values()):
        spot_credit = "国际黄金报价来源 · [Data by Standard Bullion](https://standardbullion.com/gold-price-api)"
    # Use the same labelled values, periods and precision as the fallback.
    # Never hand the writer raw field names or null-valued calculations.
    facts = [fact for receipt in by_period.values() for fact in report_facts(receipt, "gold-review")]
    try:
        revised = call(_REVIEW, json.dumps({
            "程序收盘栏": closing_line,
            "核实数据": [_writing_fact(fact) for fact in facts],
            "缺项": notes,
            "来源说明": spot_credit,
            "日期引用": date_references,
            "草稿": _review_draft(draft, request, evidence),
        }, ensure_ascii=False)).strip()
    except TurnInterruptedError:
        raise
    except Exception as exc:
        check_active()
        logger.warning("Gold review writing did not complete (%s)", type(exc).__name__)
        revised = ""
    if revised:
        # The model sees the authoritative line and may echo it verbatim.
        revised = "\n".join(line for line in revised.splitlines() if line.strip() != closing_line).strip()
    if revised:
        revised = _DATE_REFERENCE.sub(lambda match: date_references.get(match[0], "日期未核实"), revised)
        return "\n\n".join(filter(None, (closing_line, comparison_line, revised, known_gaps, spot_credit))), has_gaps

    lines = ["本轮复盘文字未完成。已核实的取数和计算如下。"]
    for fact in facts:
        lines.append(f"- {fact.label} {fact.display_value()}{fact.unit} · {fact.observed_at}")
    return "\n\n".join(filter(None, [closing_line, comparison_line, *lines, known_gaps, spot_credit])), has_gaps
