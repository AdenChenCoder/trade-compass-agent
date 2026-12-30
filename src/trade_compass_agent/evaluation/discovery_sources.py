"""Public, issuer-bound evidence for the native discovery workspace."""
from datetime import date, datetime
import json
import time

from trade_compass_agent.evaluation import discovery_online as online, discovery_sections as sections
from trade_compass_agent.evaluation import discovery_publications
from trade_compass_agent.evaluation.discovery_shadow import ZONE
from trade_compass_agent.ops.trading_calendar import prev_trading_day, is_trading_day


def latest_close():
    now = datetime.now(ZONE)
    return now.date() if now.hour >= 19 and is_trading_day(now.date()) else prev_trading_day(now.date())


def _view(row):
    return {"本日": row["today"], "财务": row["financials"],
            "公告ID标题入库时间节选": list(row["notices"]), "section_options": {}, "public_filing": True,
            "expectations_enabled": True, "catalogue_enabled": True, "price_report_scenarios": True}


def catalog():
    view = _view(dict(today={}, financials=None, notices=[]))
    choices = online.offers(view, adaptive=True, comparisons=True)
    choices["financials"] += "。仅含观察日前已披露、更新并入库的资料，当晚新报表不进入定价基线。"
    choices["analyst_reports"] = discovery_publications.HELP
    choices["analyst_eps"] += "。按发布日期回溯，事后抓取，无历史入库时间，仅为机构样本。"
    from trade_compass_agent.evaluation import discovery_activity, discovery_indices
    choices["trading_activity"] = discovery_activity.HELP
    return dict(choices, CSI=discovery_indices.HELP, pdf=(
        "仅限本证券已见公告编号。先读 证券代码/pdf/公告ID 核验发行人。返回 sections=N 时，原键加 /段号 读第 2 至 N+1 段。"
        "超过已编入段落的 indexed_through 页时，原键加 /page/原页码 可查至 page_count 页。"
        "页码按PDF物理顺序，非印刷页码。换页沿用原件版本与时点，非独立披露。"))


def fetch(key, data, day, records):
    from trade_compass_agent.evaluation.agent_research import _hash

    subject, _, tool = key.partition("/")
    if subject == "MARKET" and tool.startswith("analyst_reports/"):
        return discovery_publications.fetch(subject, tool, day, records, market=data)
    if subject == "CSI" or subject.startswith("CSI:"):
        from trade_compass_agent.evaluation import discovery_indices
        return discovery_indices.fetch(subject, tool, day, latest_close())
    if subject not in data or tool.split("/")[0] not in catalog():
        return dict(status="unavailable", gap="outside_catalog")
    from trade_compass_agent.evaluation.discovery_baseline import QUOTE_TOOLS
    view = _view(data[subject])
    if tool in QUOTE_TOOLS and view["本日"].get("price_gap"):
        return dict(status="unavailable", gap=view["本日"]["price_gap"])
    if cutoff := data[subject].get("notice_cutoff"):
        bound = datetime.fromisoformat(cutoff)
        if bound.tzinfo is None or str(bound.astimezone(ZONE).date()) != day:
            raise ValueError("公告截止日期不一致。")
        view["notice_cutoff"] = bound
    # The frozen projection keys each row by code; the older provider contract
    # verifies identity inside both quote and financial records.
    for field in ("本日", "财务"):
        row = view[field]
        if row is not None:
            if row.get("SECUCODE", subject) != subject:
                raise ValueError("资料证券身份不匹配。")
            view[field] = dict(row, SECUCODE=subject)
    if tool.split("/")[0] == "trading_activity":
        from trade_compass_agent.evaluation import discovery_activity
        return discovery_activity.fetch(subject, tool, day, view["本日"], latest_close())
    for action in records:
        r = action.get("receipt", {})
        if r.get("subject") != subject or r.get("as_of") != day or r.get("status") != "observed":
            continue
        if r["digest"] != _hash(r["result"]):
            raise ValueError("证据已改变。")
        if r["tool"] in ("report_index", "filing_search"):
            view["公告ID标题入库时间节选"].extend(r["result"].get("articles", []))
        if r.get("archive") and tool.startswith(r["tool"] + "/"):
            base = f"{day}/{subject}"
            doc_id = base + "/online/" + r["tool"]
            doc = dict(id=doc_id, subject=subject, available=day, text=json.dumps(r))
            view["section_options"].update(sections.added_sections(
                {"filing_sections": {doc_id: r["archive"]}}, base, doc))
    if tool.partition("/")[0] == "analyst_reports":
        return discovery_publications.fetch(subject, tool, day, records)
    if tool not in online.offers(view, adaptive=True, comparisons=True):
        return dict(status="unavailable", gap="unknown_filing_or_section")
    return online.fetch(subject, date.fromisoformat(day), tool, view, adaptive=True, comparisons=True)


def web(name, query, records, data_dir):
    """Only the free public backends. Follow links returned by this workspace."""
    from trade_compass_agent.runtime.tools import search
    from trade_compass_agent.runtime.tools.fetch_url import fetch_url_content

    if name == "read_public_page":
        urls = {item.get("url") for a in records if a["tool"] == "search_public_web"
                for item in a["receipt"].get("result", {}).get("results", [])}
        if not query.startswith("https://") or query not in urls:
            return dict(status="unavailable", gap="unknown_search_result")
        result = fetch_url_content(query)
        text = result.get("content", "")
        if text.startswith(("(blocked URL:", "(failed to fetch URL:")):
            return dict(status="execution_failed", cause="blocked_or_failed_page")
        ok = (text.strip() and text != "(empty response)"
              and result.get("pdf_evidence", {}).get("status") != "unavailable")
    else:
        deadline = time.monotonic() + 12
        for backend in (search._web_search_ddg, search._web_search_news):
            options = {"prefer_direct": True} if backend is search._web_search_ddg else {}
            result = json.loads(backend(query=query, limit=5, deadline=deadline, data_dir=data_dir, **options))
            if not result.get("error"):
                break
        if result.get("provider") == "brave":
            for item in result.get("results", []):
                if item.get("url", "").startswith("/go/v1/"):
                    item["url"] = "https://search.brave.com" + item["url"]
        ok = result.get("results")
    if result.get("error"):
        return dict(status="execution_failed", cause="public_source_failed")
    return dict(status="observed" if ok else "unavailable", captured=datetime.now(ZONE).isoformat(),
                source=name, result=result, scope="current_web")
