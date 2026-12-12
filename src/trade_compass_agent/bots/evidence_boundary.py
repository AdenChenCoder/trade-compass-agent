"""The Bot's evidence tools and actions that require a separate human mandate."""
from __future__ import annotations

PUBLIC_TEXT_TOOLS = {
    "web_search": "网页搜索结果",
    "fetch_url": "网页资料",
    "search_stock_news": "证券资讯",
    "search_announcements": "公告查询结果",
    "search_research_reports": "研报查询结果",
    "get_events": "市场事件资料",
    "get_fundamentals": "证券基本面资料",
}

SCOPED_TEXT_TOOLS = {
    "bot_read_artifact": "已读取的研究成果",
    "bot_read_watchlists_and_catalysts": "自选股催化资料",
}

AUTHORITY_ACTIONS = frozenset({"create_responsibility", "propose_rules", "propose_skill", "remember", "propose_order", "stop_work"})
