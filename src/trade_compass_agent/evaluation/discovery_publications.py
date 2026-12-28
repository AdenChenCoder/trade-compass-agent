"""Opt-in research over dates chosen by the Agent, within the frozen issuer and publication horizon."""
from datetime import date, datetime
import re

import requests

from trade_compass_agent.data import analyst_reports
from trade_compass_agent.data.network import run_with_timeout
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import ZONE


HELP = ("MARKET/analyst_reports/开始日/结束日/页码 可在选公司前按发布日期查全市场研报，"
        "rows 仅列本日目录中的公司，subject 为代码，hits 为筛选前报告数，outside 为本页范围外篇数。"
        "空行仍可能有下一页。全市场目录只供探索，核实个股另用 完整证券代码/analyst_reports/开始日/结束日/页码。"
        "按发布日期自选闭区间，YYYY-MM-DD，"
        "结束日早于观察日。从第 1 页开始，有 next_page 可按需续读。可对比事前假设、修订与反例，"
        "区分多篇和多机构。历史入库时间未知，EPS 按数据商财年，不能把目标价当作市场预期。"
        "仅个股结果可作为判断的 support，不单独触发提醒。")
_QUERY = re.compile(r"analyst_reports/([0-9]{4}-[0-9]{2}-[0-9]{2})/([0-9]{4}-[0-9]{2}-[0-9]{2})/([1-9][0-9]*)")
_SOURCE = "东方财富研报"


def _previous(code, day, start, through, page, records):
    """Only successful reads in the current investigation authorize a continuation."""
    previous = []
    if page == 1:
        return previous
    prefix = f"analyst_reports/{start}/{through}/"
    for action in records:
        r = action.get("receipt", {})
        tool = r.get("tool", "")
        if (action.get("tool") != "research_data" or action.get("status") != "observed"
                or r.get("status") != "observed" or r.get("as_of") != day or r.get("subject") != code
                or r.get("source") != _SOURCE or not tool.startswith(prefix)
                or action.get("key") != code + "/" + tool):
            continue
        result = r["result"]
        if result["page"] == 1:
            previous.clear()
        n = result["page"]
        if (tool == prefix + str(n) and n <= len(previous)+1 and r["digest"] == _hash(result)
                and (result["start"], result["through"]) == (str(start), str(through))):
            previous[n-1:] = [result]
    return previous[:page-1] if len(previous) >= page-1 and previous[page-2]["next_page"] == page else None


def fetch(code, tool, day, records, *, market=None):
    match = _QUERY.fullmatch(tool)
    if not match:
        return dict(status="unavailable", gap="invalid_publication_query")
    try:
        start, through = date.fromisoformat(match[1]), date.fromisoformat(match[2])
        current, page = date.fromisoformat(day), int(match[3])
        if not start <= through < current <= datetime.now(ZONE).date():
            raise ValueError("invalid period")
    except ValueError:
        return dict(status="unavailable", gap="invalid_publication_window")
    previous = _previous(code, day, start, through, page, records)
    scope = _hash(sorted(market)) if market is not None else None
    if previous is None or any(p.get("scope") != scope for p in previous):
        return dict(status="unavailable", gap="unseen_publication_page")
    try:
        payload = run_with_timeout(lambda: analyst_reports.fetch_page(code, start, through, page),
                                   12, "dated analyst publications")
        result = analyst_reports.publications(payload, code, start, through, page, current.year, previous,
                                              market=market)
        if scope:
            result["scope"] = scope
        status = "unavailable" if "gap" in result else "observed"
    except (requests.RequestException, TimeoutError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        result, status = dict(cause=type(exc).__name__), "execution_failed"
    return dict(source=_SOURCE, subject=code, as_of=day, tool=tool, captured=datetime.now(ZONE).isoformat(),
                status=status, result=result, digest=_hash(result))
