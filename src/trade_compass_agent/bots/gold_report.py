"""Have the Bot reconcile the evidence boundaries of a gold review before delivery."""

from __future__ import annotations

from datetime import date
import json
import logging
import math
import re

from trade_compass_agent.runtime.exceptions import TurnInterruptedError
from trade_compass_agent.runtime.tools.gold_review import INTERNATIONAL_SPOT_HISTORY, TOOL, report_facts

logger = logging.getLogger(__name__)

_REVIEW = """你是正在交付这份黄金复盘的 Agent。根据本轮工具回执核对并交付正文。
开头摘要须根据回执重写。先交代已测得的各条走势，再交代当前不能判断的归因。
汇率或基金跟踪偏差缺项时，整体涨跌的成因尚不能完整拆分。摘要和分析中都不要排除缺项因素，
也不要把剩余跌幅归给某一因素。即使 15:00 汇率接近不变，也只能描述该时点的参考汇率变化。
写作时对照开头与归因段。最终只写给用户看的复盘，省略自检过程、工具名和内部字段值。
在相关分析段交代缺数据的影响即可，报告末尾会附上数据缺项，请勿重复列清单。
保留有证据的分析、原有提醒条件和观察清单。若阈值只是建议，明确写成建议。
报告开头由程序列出「518880 收盘（未复权）」，请直接在分析中引用「上方收盘数据」。
改写时删除正文和摘要里对 518880 当日收盘价或现价的任何复述（包括表格单元格），程序会保留唯一的收盘数值。
如果收盘栏为缺项，只说明本次无法核实当日收盘。日内最低价、最新报价、净值、复权技术指标各自有不同的字段和口径，
可以按自己的字段描述，不能用于填补收盘价。历史起点和其他定量分析仍可保留，标明日期和口径。
逐项区分程序已经测得的数字、独立参考走势和缺项。
Standard Bullion 序列是批发现货参考。天天基金累计收益率曲线换算的基金区间回报只保留两位小数。
基金总回报若使用带华安分红记录的两端官净，应写清按期间无分红和拆分的原始披露核算。
若取得基金总回报但缺少同区间正式基准，应保留基金回报并直说缺少基准，不能把两者合称为缺项。
对没有可核实数值的归因，正文和摘要均说明缺项，删除所有大小、方向、上限、下限、占比和替代估算。
折溢价变化只能支撑该指标的描述，不能代替产品因素的合计归因。
完整区间的 15:00 汇率、较短区间的纽约参考汇率及其他观察数据都只描述各自口径和覆盖范围，
不能用它们计算 15:30 黄金归因的量级或界限。不能把境内金与 ETF 涨跌差当作基金跟踪偏差。
复盘区间和缺项日期由程序列出。摘要和归因段用“本区间”“见下方数据缺项”等引用，省略这些日期的复述。
正文其他位置需要引用黄金回执里的日期时，只原样使用「日期引用」给出的标记，程序负责显示真实日期。
例如表格中的金价或净值端点日期，直接用对应标记。不同区间分别引用各自实际端点。
外部事件日历及其他工具提供的日期仍可按各自来源写出。不要把时点当日期，也不要从请求区间猜实际端点。
若来源不足，保留已核对内容，明确还缺什么。
草稿不是事实来源。仅按回执中的可用数据展开，未取得的时间、外部事件或行情不得补写。只输出业务分析，不转述写作要求或字段状态。返回修订后的完整 Markdown 正文。"""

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


# Keep the typed receipt intact. Render machine-readable missing-value
# annotations only in the human-facing copy, never in stored evidence.
_MISSING_FIELD = r"""(?:["']?value["']?\s*[:：=]\s*null|["']?data_status["']?\s*[:：=]\s*["']?unavailable["']?)"""
_MISSING_ANNOTATION = re.compile(rf"[(（]\s*`?{_MISSING_FIELD}`?\s*[)）]", re.I)
_MISSING_VALUE = re.compile(rf"(?<![A-Za-z0-9_/?&])`?(?:{_MISSING_FIELD}|unavailable)`?(?![A-Za-z0-9_/])", re.I)


_CLOCK = re.compile(r"(?<![\d:])(?:[01]?\d|2[0-3])[:：][0-5]\d(?!\d)")


def _review_draft(draft, request, evidence):
    # Keep times from the user's task (including reminder conditions) and
    # tools. A time invented in a model draft must not seed the final report.
    def key(match):
        return match[0].replace("：", ":").zfill(5)

    times = {key(m) for text in (request, *(raw for _, raw in evidence if isinstance(raw, str)))
             for m in _CLOCK.finditer(text)}
    return _CLOCK.sub(lambda m: m[0] if key(m) in times else "未核实的时点", draft)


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
    try:
        revised = call(_REVIEW, json.dumps({
            "程序收盘栏": closing_line,
            "数据回执": list(by_period.values()),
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
        revised = _MISSING_VALUE.sub("数据缺失", _MISSING_ANNOTATION.sub("（缺少可核实的数据）", revised))
        revised = _DATE_REFERENCE.sub(lambda match: date_references.get(match[0], "日期未核实"), revised)
        return "\n\n".join(filter(None, (closing_line, comparison_line, revised, known_gaps, spot_credit))), has_gaps

    lines = ["本轮复盘文字未完成。已核实的取数和计算如下。"]
    for receipt in by_period.values():
        facts = list(report_facts(receipt, "gold-review"))
        if facts:
            for fact in facts:
                lines.append(f"- {fact.label} {fact.display_value()}{fact.unit} · {fact.observed_at}")
    return "\n\n".join(filter(None, [closing_line, comparison_line, *lines, known_gaps, spot_credit])), has_gaps
