from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from trade_compass_agent.runtime.tools.research_tasks import RESEARCH_TASK_SCHEMAS, RESEARCH_TASK_NAMES, tool_research_tasks
from trade_compass_agent.data.providers import ALL_TIMEFRAMES
from trade_compass_agent.runtime.types import TurnEvent
from trade_compass_agent.runtime.market_stack import MarketStack
from trade_compass_agent.runtime.tools.research import RESEARCH_TOOL_SCHEMAS, tool_strategy_research
from trade_compass_agent.runtime.specialists import subagents
from trade_compass_agent.runtime.tools.dispatch import tool_dispatch_specialists
from trade_compass_agent.bots.evidence_boundary import PUBLIC_TEXT_TOOLS
from trade_compass_agent.runtime.tools.fetch_url import tool_fetch_url
from trade_compass_agent.runtime.tools.market import (
    tool_get_bars,
    tool_get_events,
    tool_get_fundamentals,
    tool_get_market_pulse,
)
from trade_compass_agent.runtime.tools.memory import tool_search_memory, tool_write_memory
from trade_compass_agent.runtime.tools.skills import tool_load_skill
from trade_compass_agent.runtime.tools.search import (
    tool_search_announcements,
    tool_search_concept_boards,
    tool_search_hot_stocks,
    tool_search_industry_boards,
    tool_search_institute_recommend,
    tool_search_lhb,
    tool_search_market_activity,
    tool_search_market_flash,
    tool_search_research_reports,
    tool_search_stock_news,
    tool_search_x,
    tool_search_x_kol,
    tool_search_xueqiu_hot,
    tool_sina_realtime_quote,
    tool_eastmoney_news,
    tool_web_search,
)
from trade_compass_agent.runtime.tools.ta import (
    tool_compute_bollinger,
    tool_compute_ma,
    tool_compute_macd,
    tool_compute_rsi,
    tool_compute_volume_ratio,
)
from trade_compass_agent.runtime.tools.signals import tool_emit_signal
from trade_compass_agent.runtime.tools.portfolio import (
    tool_analyze_portfolio,
    tool_check_exit_signals,
    tool_place_paper_trade,
)
from trade_compass_agent.runtime.tools.stock_structure import (
    tool_get_block_trades,
    tool_get_chip_distribution,
    tool_get_institutional_holdings,
    tool_get_margin_data,
    tool_get_shareholder_structure,
)
from trade_compass_agent.runtime.tools.batch import (
    tool_batch_get_bars,
    tool_batch_get_fundamentals,
    tool_batch_search_news,
)
from trade_compass_agent.runtime.tools.scheduler_tool import (
    LIST_SCHEDULED_TASKS_SCHEMA,
    REMOVE_SCHEDULED_TASK_SCHEMA,
    SCHEDULE_TASK_SCHEMA,
)
from trade_compass_agent.runtime.tools.self_improve import MEMORY_WRITE_SCHEMA, SKILL_MANAGE_SCHEMA
from trade_compass_agent.runtime.tools.catalyst_calendar import (
    CATALYST_CALENDAR_TOOL_SCHEMA,
    tool_build_catalyst_calendar,
)
from trade_compass_agent.runtime.tools.idea_generation import (
    IDEA_GENERATION_TOOL_SCHEMA,
    tool_build_idea_generation,
)
from trade_compass_agent.runtime.tools.operations import (
    is_builtin_operation_tool,
    tool_run_builtin_operation,
)

logger = logging.getLogger(__name__)


PARALLEL_SAFE_TOOLS: frozenset[str] = frozenset({
    # Market data reads (may write to bar cache — different files per symbol, benign)
    "get_bars", "get_market_pulse", "get_fundamentals", "get_events",
    # TA computations (fetch bars internally)
    "compute_ma", "compute_rsi", "compute_macd", "compute_bollinger", "compute_volume_ratio",
    # Search / quote (standalone HTTP, no shared state)
    "search_stock_news", "search_announcements", "search_market_flash",
    "search_hot_stocks", "search_lhb", "search_concept_boards",
    "search_xueqiu_hot", "search_market_activity", "search_industry_boards",
    "search_research_reports", "search_institute_recommend", "search_x", "search_x_kol",
    "sina_realtime_quote", "eastmoney_news", "web_search", "fetch_url",
    # Structure / flow reads
    "get_fund_flow", "get_shareholder_structure",
    "get_institutional_holdings", "get_margin_data", "get_block_trades",
    # Read-only state queries
    "get_risk_status", "get_market_constraints", "check_exit_signals",
    "analyze_portfolio", "search_decisions", "list_scheduled_tasks",
})

_BAR_TOOLS = {
    "get_bars", "batch_get_bars", "compute_ma", "compute_rsi", "compute_macd",
    "compute_bollinger", "compute_volume_ratio",
}

BASE_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_bars",
            "description": "Fetch OHLCV bars for exactly one symbol. For multiple symbols use batch_get_bars; never put a comma-separated list in symbol. count is the fetched total; bars contains at most the latest 30, with returned_count and bars_truncated declaring that window. volume uses _meta.volume_unit; unknown must not be relabeled as shares or lots. is_sample data cannot establish real market facts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "One instrument code. Qualify exchange indices with sh or sz; bare codes use the default market. No lists."},
                    "asset_type": {"type": "string", "enum": ["stock", "etf", "index"], "description": "Expected instrument type. Set index when requesting index points."},
                    "timeframe": {"type": "string", "enum": sorted(ALL_TIMEFRAMES), "default": "1d"},
                    "limit": {"type": "integer", "default": 60},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_market_pulse",
            "description": "Fetch sector strength and limit-up summary.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fundamentals",
            "description": "Fetch fundamentals for a symbol: PE(TTM), PB, ROE, market cap, float/total shares, industry, latest turnover rate.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string"}},
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_events",
            "description": "Fetch recent disclosure events for a symbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "limit": {"type": "integer", "default": 5},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "Read a public HTTP(S) page or PDF. PDFs retain page/table/cell evidence, units and periods; unavailable or unrecognized tables are explicitly reported.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_skill",
            "description": "Load skill content by name. Optionally load a reference sub-document (e.g. reference='buffett' loads references/buffett.md).",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "reference": {"type": "string", "description": "Optional reference file name (without .md) to load from the skill's references/ directory."},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dispatch_specialists",
            "description": (
                "Run one or more named specialist/subagent assets. Built-in specialists include "
                "equity_research, intraday_tech, risk_advisor, screener, debate, "
                "macro_sentiment, and chokepoint_analyst."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "specialist": {"type": "string"},
                                "task": {"type": "string"},
                            },
                            "required": ["specialist", "task"],
                        },
                    }
                },
                "required": ["tasks"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_memory",
            "description": "Search the hierarchical memory tree (tree/ directory) by keyword. Returns time-scoped notes and insights from past sessions, not current market or execution evidence. A result with truncated=true is incomplete and may omit qualifications; do not derive a factual conclusion from it. For searching KNOWLEDGE.md/USER.md entries, use write_knowledge action=list instead.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords (e.g. '半导体', 'RSI策略', '止损经验')"},
                    "limit": {"type": "integer", "default": 8, "description": "Max results (default 8)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_memory",
            "description": "Write a note to the hierarchical memory tree (tree/ directory) under a scope bucket. Use for session-level notes, market observations, and working drafts. For writing persistent knowledge or user profile, use write_knowledge instead.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,31}$",
                              "description": "Lowercase ASCII bucket identifier, e.g. 'market-notes', 'trade-log', 'analysis'. Translate a descriptive category into a suitable identifier and report the actual identifier to the user."},
                    "content": {"type": "string", "description": "Note content to write"},
                },
                "required": ["scope", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_risk_status",
            "description": "Check risk cooldown status: consecutive losses, whether cooldown is active, and portfolio realized PnL summary.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_market_constraints",
            "description": "Check A-share trading constraints for a symbol. Returns sellable_today_qty (shares you can sell TODAY — already accounts for T+1), position_qty, min_lot, price limits. ALWAYS use sellable_today_qty to determine sell feasibility; never infer T+1 status from memory.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string"}},
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compute_rsi",
            "description": "Compute RSI for a symbol. Returns current value and overbought/oversold interpretation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "timeframe": {"type": "string", "enum": sorted(ALL_TIMEFRAMES), "default": "1d"},
                    "period": {"type": "integer", "default": 14},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compute_macd",
            "description": "Compute MACD line, signal, histogram, and cross status for a symbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "timeframe": {"type": "string", "enum": sorted(ALL_TIMEFRAMES), "default": "1d"},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compute_bollinger",
            "description": "Compute Bollinger Bands (upper/middle/lower) and %B position for a symbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "timeframe": {"type": "string", "enum": sorted(ALL_TIMEFRAMES), "default": "1d"},
                    "period": {"type": "integer", "default": 20},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compute_volume_ratio",
            "description": "Compute current volume vs N-day average volume ratio (expansion/shrinkage).",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "timeframe": {"type": "string", "enum": sorted(ALL_TIMEFRAMES), "default": "1d"},
                    "period": {"type": "integer", "default": 5},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compute_ma",
            "description": "Compute moving averages (MA) deterministically. Returns MA values, price position vs each MA, and trend alignment.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "timeframe": {"type": "string", "enum": sorted(ALL_TIMEFRAMES), "default": "1d"},
                    "periods": {"type": "string", "default": "5,10,20,60", "description": "Comma-separated MA periods"},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_stock_news",
            "description": "Search recent news articles for a specific stock (东方财富). Returns titles, summaries, sources.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "limit": {"type": "integer", "default": 10},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_announcements",
            "description": "Search recent company announcements and disclosures (巨潮/东方财富). Returns announcement titles and dates.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "limit": {"type": "integer", "default": 8},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "General web search for market research, industry analysis, or any topic. Free multi-engine search by default; DeepSeek or Tavily when explicitly configured. Results are research leads. Publication dates and ranking scores are provider metadata, not verified evidence; check original sources for dates and claims even with date filters. For DeepSeek, keep queries within 128 characters, including site:/after:/before: filters.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query in Chinese or English"},
                    "limit": {"type": "integer", "default": 5},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_market_flash",
            "description": "Get latest 财联社 flash news alerts — real-time market events, sector moves, policy signals.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 20},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_hot_stocks",
            "description": "Get trending/hot stocks ranking (东方财富人气榜) — indicates market attention and crowding.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 15},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_lhb",
            "description": "Get Dragon-Tiger list (龙虎榜) — shows institutional and hot-money buy/sell activity for recent days.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Optional: filter by stock code"},
                    "limit": {"type": "integer", "default": 10},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_concept_boards",
            "description": "Get concept/theme board ranking (概念板块) — identifies which market themes are hot today.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 15},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_xueqiu_hot",
            "description": "Get Xueqiu (雪球) stock popularity/follow ranking — social media sentiment indicator.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 15},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_market_activity",
            "description": "Get intraday unusual activity (盘口异动) — sudden volume spikes, rapid price moves, large block orders.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 20},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_industry_boards",
            "description": "Get industry sector ranking (行业板块) — shows which industry sectors are leading or lagging today.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 15},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_research_reports",
            "description": "Get recent analyst research reports for a stock (个股研报) — report titles, institutions, ratings.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "limit": {"type": "integer", "default": 8},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_institute_recommend",
            "description": "Get institutional ratings (机构推荐). target_price is empty unless an explicit single price is available.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "limit": {"type": "integer", "default": 8},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_x",
            "description": "Search X (Twitter) via xAI Grok — real-time posts from trading community, KOLs, company accounts. Requires XAI_API_KEY.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What to search for on X (e.g., 'NVDA earnings', '茅台 分析')"},
                    "handles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional: specific X handles to search (without @, max 20)",
                    },
                    "days_back": {"type": "integer", "default": 7, "description": "How many days back to search"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_x_kol",
            "description": "Extract structured investment signals from X KOL posts (default: Serenity/白毛股神). Returns stock mentions, thesis summaries, conviction levels, and chokepoint indicators.",
            "parameters": {
                "type": "object",
                "properties": {
                    "handles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "X handles to track (default: aleabitoreddit/Serenity)",
                    },
                    "topic": {"type": "string", "description": "Optional topic filter (e.g., 'CPO', '人形机器人', '稀土')"},
                    "days_back": {"type": "integer", "default": 14, "description": "How many days back to search"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sina_realtime_quote",
            "description": "Get Sina A-share quotes and US index snapshots: gb_dji (Dow), gb_ixic (Nasdaq Composite), gb_inx (S&P 500). US indices may be delayed; use market_date/as_of and do not treat latest_quote as a verified close. Other overseas markets are unsupported. Partial failures are returned per symbol. No token needed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "string", "description": "Comma-separated A-share codes and/or supported US indices, e.g. '600519,gb_dji,gb_ixic,gb_inx'"},
                },
                "required": ["symbols"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "eastmoney_news",
            "description": "Get latest A-share financial news (24/7 available). Covers market updates, policy, sector moves.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 10, "description": "Number of news items"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "emit_signal",
            "description": "Record a structured trading signal after completing analysis. This supplements — never replaces — the user-facing report: always still write the full structured analysis in your reply before or after calling this tool.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock code, e.g. '600519'"},
                    "rating": {
                        "type": "string",
                        "enum": ["strong_buy", "buy", "hold", "sell", "strong_sell"],
                        "description": "Directional view: strong_buy/buy/hold/sell/strong_sell",
                    },
                    "confidence": {"type": "number", "description": "Confidence 0.0-1.0"},
                    "entry_price": {"type": "number", "description": "Suggested entry price"},
                    "stop_loss": {"type": "number", "description": "Stop-loss price"},
                    "target_price": {"type": "number", "description": "Target/take-profit price"},
                    "reasoning": {"type": "string", "description": "2-4 sentence justification citing tool results"},
                    "source_specialist": {"type": "string", "description": "Which specialist produced this"},
                    "source_tools": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tools used (e.g. ['get_bars', 'compute_rsi'])",
                    },
                    "source_skills": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Skills that influenced this signal (e.g. ['momentum-scan', 'risk-veto'])",
                    },
                },
                "required": ["symbol", "rating", "confidence", "reasoning"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_portfolio",
            "description": "Get portfolio positions, consistent account valuations, cash and recent_trades (actual ledger executions with quantity, timestamp and trade_id). recent_closed_trades are FIFO lot settlements, not separate executions.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "image_ocr",
            "description": "Extract text from an image file using local OCR. Use when the user attached an image containing text (K-line screenshots, tables, announcements).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Image file path (from [附件·图片] placeholder)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "image_analyze",
            "description": "Analyze/describe an image using a vision model. Use when the user attached an image and you need semantic understanding (chart patterns, UI screenshots, diagrams).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Image file path (from [附件·图片] placeholder)"},
                    "prompt": {"type": "string", "description": "Analysis prompt (default: describe trading-related content)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "place_paper_trade",
            "description": "Execute a paper trade (buy or sell). The price is always the actual execution price: buy execution price for buys, sell execution price for sells. Auto-detects market rules (T+0/T+1, price limits) from symbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_instruction": {"type": "string", "description": "Exact quote from the CURRENT interactive user message explicitly requesting this trade. Omit for autonomous decisions. Analysis requests are not trade instructions; scheduled tasks cannot use this field."},
                    "symbol": {"type": "string", "description": "Stock code"},
                    "side": {"type": "string", "enum": ["buy", "sell"]},
                    "quantity": {"type": "integer", "description": "Number of shares"},
                    "price": {"type": "number", "description": "Required only for broker_fill, user_confirmed, or compatibility mode. Ignored when price_source=market_quote because the server determines the fill."},
                    "reason": {"type": "string", "description": "Trade rationale"},
                    "price_source": {"type": "string", "enum": ["market_quote", "broker_fill", "user_confirmed"], "default": "market_quote", "description": "Use market_quote for paper execution. broker_fill requires a broker-provided fill; user_confirmed is allowed only when the user explicitly supplied the executed price."},
                    "record_decision": {"type": "boolean", "default": True, "description": "Create a Decision Journal entry for a buy. Set false when only importing an existing position."},
                    "account": {"type": "string", "default": "short_stock", "description": "Account: short_stock, etf_rotation, mid_term, long_term, mixed"},
                    "previous_close": {"type": "number", "description": "Previous close for price limit check"},
                    "is_st": {"type": "boolean", "default": False},
                    "suspended": {"type": "boolean", "default": False},
                    "is_t0": {"type": "boolean", "description": "Override T+0 flag (auto-detected if omitted)"},
                    "price_limit_pct": {"type": "number", "description": "Override price limit % (auto-detected if omitted)"},
                },
                "required": ["symbol", "side", "quantity", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "batch_paper_trades",
            "description": "Execute multiple paper trades in one call. Useful for bulk position sync or real account mirroring. Each price is the actual execution price. A provided cost/average price may be used only for a buy that syncs an existing position; a sell must use its actual sell price or a fresh market quote, never the entry cost.",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_instruction": {"type": "string", "description": "Exact quote from the CURRENT interactive user message explicitly requesting external trade/position synchronization. Never use this tool for autonomous trades."},
                    "trades": {
                        "type": "array",
                        "description": "List of trades to execute",
                        "items": {
                            "type": "object",
                            "properties": {
                                "symbol": {"type": "string"},
                                "side": {"type": "string", "enum": ["buy", "sell"], "default": "buy"},
                                "quantity": {"type": "integer"},
                                "price": {"type": "number", "description": "Actual execution price per share. For buys that sync existing positions, use the actual cost basis. For sells, MUST use the actual sell price or a fresh market quote; NEVER use entry/average cost."},
                                "reason": {"type": "string", "default": "批量录入"},
                                "price_source": {"type": "string", "enum": ["market_quote", "broker_fill", "user_confirmed", "external_import"], "default": "external_import"},
                                "record_decision": {"type": "boolean", "default": False, "description": "Position imports do not create decisions unless explicitly enabled."},
                                "account": {"type": "string", "default": "short_stock"},
                                "previous_close": {"type": "number"},
                                "is_st": {"type": "boolean", "default": False},
                            },
                            "required": ["symbol", "quantity", "price"],
                        },
                    },
                },
                "required": ["trades"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_decisions",
            "description": "Search past trade decisions with their execution_trades from the ledger. Use execution_trades for each fill's exact quantity, price, timestamp and trade_id; decision quantity/resolved_quantity describe entry or cumulative settlement, not one sell.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Filter by stock symbol (optional)"},
                    "status": {"type": "string", "enum": ["pending", "partial", "resolved", "reflected"], "description": "Filter by decision status"},
                    "limit": {"type": "integer", "description": "Max results (default 10)", "default": 10},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_instrument",
            "description": "Recall the instrument page for a stock. Contains key levels, trade history, and notes accumulated over time. Use before trading a previously tracked stock.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock code (e.g. 002938)"},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_instrument_page",
            "description": "Update a section of the instrument page for a stock. Sections: 关注理由, 关键价位, 交易历史, 笔记. Creates page if not exists.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock code"},
                    "section": {"type": "string", "description": "Section to update (关注理由/关键价位/交易历史/笔记)"},
                    "content": {"type": "string", "description": "New content for the section"},
                    "name": {"type": "string", "description": "Stock name (used if creating new page)"},
                },
                "required": ["symbol", "section", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_timeline",
            "description": "Recall time-scoped trading summaries from the TimeTree hierarchy, or trace a concept's appearance across days. Use to review what happened today/this_week/a specific date, or to see when a concept was active.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "description": "Time scope: 'today', 'this_week', 'this_month', 'YYYY-MM-DD', 'YYYY-WNN'. Returns the sealed summary for that period.",
                    },
                    "concept": {
                        "type": "string",
                        "description": "Optional concept/symbol to trace across days. When provided, returns day nodes mentioning this concept within lookback_days.",
                    },
                    "lookback_days": {
                        "type": "integer",
                        "description": "How many days back to search for concept timeline (default 30).",
                        "default": 30,
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_exit_signals",
            "description": "Check all held positions for exit signals: stop-loss breach, target reached, drawdown threshold.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "kline_forecast",
            "description": "Predict future K-line bars using Kronos foundation model. Returns predicted OHLCV bars with confidence bands. Requires PyTorch + Kronos.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock code to forecast"},
                    "horizon": {"type": "integer", "default": 10, "description": "Number of future bars to predict (default 10)"},
                    "model_size": {"type": "string", "default": "small", "description": "Model size: mini/small/base"},
                    "sample_count": {"type": "integer", "default": 5, "description": "Number of sample paths for confidence estimation"},
                    "lookback": {"type": "integer", "default": 120, "description": "Number of historical bars to use (max 400)"},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chart_pattern",
            "description": "Render K-line chart with Bollinger Bands and MA overlays, compute TA indicators (RSI/MACD/MA/Bollinger), then analyze visual candlestick/technical patterns using Vision LLM. Returns structured report with indicator cross-validation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock code to analyze"},
                    "bars": {"type": "integer", "default": 40, "description": "Number of K-line bars to render (default 40)"},
                    "multi_timeframe": {"type": "boolean", "default": False, "description": "If true, also include weekly chart for multi-timeframe analysis"},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fund_flow",
            "description": "Get fund flow data: main force inflow and industry/concept sector flows.",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["main_force", "industry", "concept", "summary"],
                        "default": "summary",
                        "description": "Data category. 'summary' returns all categories.",
                    },
                    "limit": {"type": "integer", "default": 10, "description": "Number of items to return."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_shareholder_structure",
            "description": "Get shareholder structure: top-10 circulating holders, holder count trend, institutional vs retail ratio. Data from quarterly reports.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string"}},
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_chip_distribution",
            "description": "Get chip distribution (CYQ): profit ratio, avg cost, 70%/90% cost concentration zones. Pre-computed by Eastmoney.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string"}},
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_institutional_holdings",
            "description": "Get fund/institutional holdings: which funds hold the stock, position sizes, quarter-over-quarter changes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "limit": {"type": "integer", "default": 10},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_margin_data",
            "description": "Get margin trading data (融资融券): financing balance, short selling balance. Exchange official data.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "limit": {"type": "integer", "default": 10},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_block_trades",
            "description": "Get block trades (大宗交易): recent large off-market trades with premium/discount. Exchange official data.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "limit": {"type": "integer", "default": 10},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "batch_get_bars",
            "description": "Fetch OHLCV bars for multiple symbols in parallel. Use sh or sz for exchange indices. Returns compact summaries by default. Full mode returns at most the latest 30 bars per symbol; bars_count is the fetched total, returned_count and bars_truncated describe the returned window. volume uses _meta.volume_unit; unknown must not be relabeled as shares or lots. is_sample data cannot establish real market facts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "string", "description": "Comma-separated instrument codes (max 20)"},
                    "timeframe": {"type": "string", "enum": sorted(ALL_TIMEFRAMES), "default": "1d"},
                    "limit": {"type": "integer", "default": 60},
                    "summary_only": {"type": "boolean", "default": True, "description": "If true, return compact per-symbol summaries; if false, return full bar data"},
                },
                "required": ["symbols"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "batch_get_fundamentals",
            "description": "Fetch fundamentals (PE, PB, market cap, industry) for multiple symbols in one call. Uses East Money batch API for speed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "string", "description": "Comma-separated stock codes, e.g. '600519,300750,000001' (max 30)"},
                },
                "required": ["symbols"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "batch_search_news",
            "description": "Search recent news for multiple symbols in parallel. Returns top headlines per symbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "string", "description": "Comma-separated stock codes, e.g. '600519,300750' (max 10)"},
                    "limit_per_symbol": {"type": "integer", "default": 5, "description": "Max news items per symbol"},
                },
                "required": ["symbols"],
            },
        },
    },
]

BASE_TOOL_SCHEMAS.extend([CATALYST_CALENDAR_TOOL_SCHEMA, IDEA_GENERATION_TOOL_SCHEMA, *RESEARCH_TOOL_SCHEMAS])
BASE_TOOL_SCHEMAS.extend(RESEARCH_TASK_SCHEMAS)
for _schema in BASE_TOOL_SCHEMAS:
    _function = _schema["function"]
    if _function["name"] in _BAR_TOOLS:
        _function["description"] += (
            " For China Securities Index publisher data use CSI:NNNNNN or NNNNNN.CSI"
            " (six digits, 1d only, 1-250 bars, index points)."
        )
    elif _function["name"] == "emit_signal":
        _function["parameters"]["properties"].update({
            "account": {"type": "string", "description": "Account this signal applies to; omit for an unscoped view."},
            "strategy_id": {"type": "string", "description": "Saved research strategy ID; provide with strategy_version."},
            "strategy_version": {"type": "string", "description": "Exact saved strategy version."},
            "research_run_id": {"type": "string", "description": "Optional saved run for this symbol and version; evidence reference only."},
        })
    elif _function["name"] == "place_paper_trade":
        _function["parameters"]["properties"]["signal_id"] = {
            "type": "string", "description": "Explicit signal reference for this symbol and account. Omit if unrelated; never infer from latest symbol alone.",
        }
TOOL_SCHEMAS = BASE_TOOL_SCHEMAS

def _refresh_dynamic_schema(schema: dict[str, Any]) -> dict[str, Any]:
    function = schema.get("function", {})
    if function.get("name") != "dispatch_specialists":
        return schema
    refreshed = json.loads(json.dumps(schema, ensure_ascii=False))
    refreshed["function"]["description"] = _dispatch_specialists_description()
    from trade_compass_agent.runtime.specialists.assets import load_specialist_profiles
    names = sorted(load_specialist_profiles())
    refreshed["function"]["parameters"]["properties"]["tasks"]["items"]["properties"]["specialist"]["enum"] = names
    return refreshed


def _dispatch_specialists_description() -> str:
    try:
        from trade_compass_agent.runtime.specialists.assets import load_specialist_profiles

        profiles = load_specialist_profiles()
    except Exception:
        profiles = {}
    if not profiles:
        return "Run one or more named specialist/subagent assets."
    names = ", ".join(sorted(profiles))
    return (
        "Run one or more named specialist/subagent assets. Available folder-backed "
        f"specialists: {names}."
    )

SESSION_SEARCH_SCHEMA = {
    "name": "session_search",
    "description": "Search past conversation sessions (chat history) by keyword. Returns session summaries with timestamps. Use to recall what was discussed, what decisions were made, or what the user said. Different from search_memory (which searches the memory tree/notes).",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search keywords (e.g. '半导体', 'risk management', '上次讨论')",
            },
            "limit": {
                "type": "integer",
                "description": "Max results to return (default 5)",
            },
        },
        "required": ["query"],
    },
}

SCHEDULER_TOOL_SCHEMAS = [
    {"type": "function", "function": SCHEDULE_TASK_SCHEMA},
    {"type": "function", "function": LIST_SCHEDULED_TASKS_SCHEMA},
    {"type": "function", "function": REMOVE_SCHEDULED_TASK_SCHEMA},
]

SELF_IMPROVE_SCHEMAS = [
    {"type": "function", "function": MEMORY_WRITE_SCHEMA},
    {"type": "function", "function": SKILL_MANAGE_SCHEMA},
    {"type": "function", "function": SESSION_SEARCH_SCHEMA},
]


_CRITICAL_TOOLS = {"place_paper_trade", "batch_paper_trades"}


class ToolRegistry:
    def __init__(
        self,
        stack: MarketStack,
        on_event: Callable[[TurnEvent], None] | None = None,
        *,
        mcp_registry=None,
        memory_store=None,
        skill_store=None,
        session_summary_store=None,
        observation_store=None,
        exclude_tools: set[str] | None = None,
        memory_actor: str = "agent",
        skill_actor: str = "agent",
        bot_context=None,
    ) -> None:
        self.stack = stack
        self.bot_context = bot_context
        self.on_event = on_event
        self._mcp = mcp_registry
        self._memory_store = memory_store
        self._skill_store = skill_store
        self._session_summary_store = session_summary_store
        self._obs_store = observation_store
        self._tools_disabled = False
        self._exclude_tools: set[str] = exclude_tools or set()
        self.allowed_tools: frozenset[str] | None = None
        self.allowed_symbols: frozenset[str] | None = None
        self._consecutive_failures: dict[str, int] = {}
        self._memory_actor: str = memory_actor
        self._skill_actor: str = skill_actor
        self._trade_user_message = ""
        self._completed_user_orders: list[dict] = []
        self._trade_authorization: dict | None = None
        self._trade_context_evidence: dict = {}
        self._loaded_skills: list[str] = []
        self._last_trade_id: str | None = None
        self.trade_execution_guard = None
        self.planning_reference_date = None
        self.short_stock_review = None

    def set_trade_context(self, message: str, *, attachments: str = "", previous_reply: str = "", request_id: str | None = None) -> None:
        from uuid import uuid4
        self._research_request_id = request_id or uuid4().hex
        self._trade_user_message = message if self._memory_actor == "agent" else ""
        self._completed_user_orders = []
        self._trade_authorization = None
        self._loaded_skills = []
        self._last_trade_id = None
        self._trade_context_evidence = {"attachments": attachments, "previous_reply": previous_reply, "tool_results": []}

    def reconcile_interrupted_trade(self) -> str | None:
        from trade_compass_agent.runtime.tool_receipts import record_receipt
        from trade_compass_agent.runtime.tools.portfolio import revoke_and_reconcile_paper_trade

        trade_id = self._last_trade_id
        self._last_trade_id = None
        reconciled = revoke_and_reconcile_paper_trade(
            self.stack.config.data_dir,
            self.stack.config.trading_costs,
            trade_id,
            memory_dir=self.stack.config.memory_dir,
            blocking=False,
        )
        if reconciled is None:
            return None
        if self._trade_authorization:
            payload = json.loads(reconciled)
            if payload.get("status") == "executed":
                self._completed_user_orders.append(
                    {k: payload[k] for k in ("symbol", "side", "quantity", "price", "account") if k in payload}
                )
            payload["user_authorization"] = self._trade_authorization
            reconciled = json.dumps(payload, ensure_ascii=False)
        if self.short_stock_review is not None:
            self.short_stock_review.record_order({}, reconciled, attempt_id=trade_id)
        return record_receipt("place_paper_trade", reconciled)

    def _is_autonomous_trade(self, args: dict, *, importing: bool = False) -> bool:
        from trade_compass_agent.portfolio.trading_policy import AutonomousTradingStore, TradeRejected

        quote = args.get("user_instruction")
        self._trade_authorization = None
        if quote is not None:
            if not isinstance(quote, str) or not quote.strip() or quote not in self._trade_user_message:
                raise TradeRejected("交易指令引用必须来自本轮用户明确要求，不能引用历史或后台任务", "invalid_user_instruction")
            if importing:
                self._authorize_user_order(args, importing=True)
            return False
        if importing:
            raise TradeRejected("同步外部成交需要引用本轮用户的明确同步指令", "user_instruction_required")
        if not AutonomousTradingStore(self.stack.config.data_dir).read():
            raise TradeRejected("自主交易已关闭；可继续分析，或执行用户明确的交易指令", "autonomous_trading_disabled")
        return True

    def _authorize_user_order(self, args: dict, *, importing: bool = False) -> None:
        from trade_compass_agent.runtime.trade_authorization import authorize_user_trade, order_scope

        self._trade_authorization = authorize_user_trade(
            self.stack.config, self._trade_user_message, order_scope(args, importing=importing),
            self._completed_user_orders,
            supporting_context=self._trade_context_evidence,
        )

    def disable_tools(self) -> None:
        self._tools_disabled = True

    @property
    def schemas(self) -> list[dict[str, Any]]:
        if self._tools_disabled:
            return []
        schemas = [_refresh_dynamic_schema(schema) for schema in BASE_TOOL_SCHEMAS]
        schemas.extend(SCHEDULER_TOOL_SCHEMAS)
        if self.bot_context is None and self._memory_actor == "agent":
            schemas.append(subagents.tool_schema())
        if self.short_stock_review is not None and self.short_stock_review.candidates:
            from trade_compass_agent.runtime.tools.short_stock_review import SCHEMA

            schemas.append(SCHEMA)
        if self._memory_store or self._skill_store:
            schemas.extend(SELF_IMPROVE_SCHEMAS)
        if self._mcp is not None:
            try:
                schemas.extend(self._mcp.tool_schemas)
            except Exception:
                pass
        if self.bot_context is not None:
            schemas = self.bot_context.schemas
        if self._exclude_tools:
            schemas = [
                s for s in schemas
                if s.get("function", {}).get("name") not in self._exclude_tools
                and s.get("name") not in self._exclude_tools
            ]
        if self.allowed_tools is not None:
            schemas = [s for s in schemas if s.get("function", s).get("name") in self.allowed_tools]
        if self._memory_actor != "agent":
            schemas = [s for s in schemas if s.get("function", s).get("name") not in RESEARCH_TASK_NAMES]
        return schemas

    def execute(self, name: str, arguments: str | dict | None) -> str:
        from trade_compass_agent.runtime.tool_receipts import record_receipt
        review = self.short_stock_review if name == "place_paper_trade" else None
        attempt_id = None
        if review is not None:
            arguments, attempt_id = review.order_arguments(arguments)
        result = self._execute_with_errors(name, arguments)
        if review is not None:
            review.record_order(arguments, result, attempt_id=attempt_id)
        return record_receipt(name, result)

    def _execute_with_errors(self, name: str, arguments: str | dict | None) -> str:
        from trade_compass_agent.portfolio.trading_policy import TradeRejected
        from trade_compass_agent.llm.providers import check_execution_active
        from trade_compass_agent.runtime.exceptions import ModelRateLimited, TurnInterruptedError
        check_execution_active()

        if self.bot_context is not None:
            try:
                self.bot_context.guard(name, arguments)
            except ValueError as exc:
                return json.dumps({"error": str(exc)}, ensure_ascii=False)

        if self._tools_disabled or name in self._exclude_tools or (self.allowed_tools is not None and name not in self.allowed_tools):
            return json.dumps({"error": f"Tool '{name}' is not available in this context"}, ensure_ascii=False)
        if name in RESEARCH_TASK_NAMES and self._memory_actor != "agent":
            return json.dumps({"error": "Research task management is only available in interactive conversations"})
        if self.allowed_symbols is not None and name in _BAR_TOOLS | {
            "get_fundamentals", "sina_realtime_quote", "search_announcements", "search_stock_news",
        }:
            try:
                args = json.loads(arguments) if isinstance(arguments, str) else arguments or {}
                batch = name in {"sina_realtime_quote", "batch_get_bars"}
                value = args.get("symbols" if batch else "symbol", "")
                from trade_compass_agent.ops.research_evidence import scoped_research_symbol

                requested = value.split(",") if batch else [value]
                if not all(scoped_research_symbol(item, self.allowed_symbols) for item in requested):
                    return json.dumps({"error": "Instrument is outside this research task's scope"})
            except (ValueError, AttributeError, TypeError):
                return json.dumps({"error": "Invalid research instrument arguments"})
        from trade_compass_agent.runtime.tool_dispatch_guard import dispatch_tool_call

        def execute():
            result = self._execute(name, arguments)
            if self.bot_context is not None and name in PUBLIC_TEXT_TOOLS:
                result = self.bot_context.capture_external_result(name, result)
            return result

        try:
            result = dispatch_tool_call(self, name, arguments, execute)
            if self._trade_user_message and name in {"analyze_portfolio", "get_market_constraints", "image_ocr", "image_analyze", "fetch_url"}:
                self._trade_context_evidence["tool_results"].append({"tool": name, "arguments": arguments, "result": result})
            if name in {"place_paper_trade", "batch_paper_trades"} and self._trade_authorization:
                payload = json.loads(result)
                fills = payload.get("results", []) if name == "batch_paper_trades" else [payload]
                self._completed_user_orders.extend(
                    {k: fill[k] for k in ("symbol", "side", "quantity", "price", "account") if k in fill}
                    for fill in fills if fill.get("status") == "executed"
                )
                payload["user_authorization"] = self._trade_authorization
                result = json.dumps(payload, ensure_ascii=False)
            self._consecutive_failures.pop(name, None)
            return result
        except TradeRejected as exc:
            self._consecutive_failures.pop(name, None)
            return json.dumps(exc.payload, ensure_ascii=False)
        except TurnInterruptedError:
            raise
        except Exception as exc:
            check_execution_active()
            if name == subagents.TOOL and isinstance(exc, ModelRateLimited):
                raise
            if self.bot_context is not None and name in PUBLIC_TEXT_TOOLS:
                return json.dumps({"error": "本次没有取得可用的外部资料", "tool": name}, ensure_ascii=False)
            error_payload: dict[str, Any] = {"error": str(exc), "tool": name}
            try:
                args = json.loads(arguments) if isinstance(arguments, str) else arguments or {}
                error_payload.update({k: args[k] for k in ("symbol", "timeframe", "query") if k in args})
            except (TypeError, ValueError):
                pass
            if name in _CRITICAL_TOOLS:
                count = self._consecutive_failures.get(name, 0) + 1
                self._consecutive_failures[name] = count
                if count >= 2:
                    error_payload["escalation"] = (
                        f"⚠️ {name} 已连续失败{count}次，疑似系统bug。"
                        "请向用户报告此故障，不要用 write_memory 替代交易操作。"
                    )
            return json.dumps(error_payload, ensure_ascii=False)

    def run_subagent_batch(self, batch, *, journal=None, expected_batch_id=None):
        schemas = self.schemas
        offered = {schema.get("function", schema).get("name") for schema in schemas}
        if subagents.TOOL not in offered:
            return json.dumps({"error": "当前执行角色无子任务委派权限"}, ensure_ascii=False)
        if self.bot_context is not None:
            self.bot_context.guard(subagents.TOOL, None)
            # The Bot normally discovers these readers via bot_tool_info.
            allowed = self.bot_context.allowed_tools - offered - self._exclude_tools
            if self.allowed_tools is not None:
                allowed &= self.allowed_tools
            schemas.extend(schema for schema in BASE_TOOL_SCHEMAS if schema["function"]["name"] in allowed)
        return subagents.run_batch(
            batch, config=self.stack.config, schemas=schemas,
            read_tool=self.execute, on_event=self.on_event, journal=journal, expected_batch_id=expected_batch_id,
        )

    def _execute(self, name: str, arguments: str | dict | None) -> str:
        args: dict[str, Any] = {}
        if isinstance(arguments, str) and arguments.strip():
            args = json.loads(arguments)
        elif isinstance(arguments, dict):
            args = arguments
        memory_dir = self.stack.config.memory_dir
        if name == subagents.TOOL:
            journal = None
            if self.bot_context is not None:
                from trade_compass_agent.bots.subagent_journal import BotSubagentJournal

                journal = BotSubagentJournal(self.bot_context.service, self.bot_context.claim)
            return self.run_subagent_batch(subagents.Batch.model_validate(args), journal=journal)
        if self.bot_context is not None and name == "bot_tool_info":
            return json.dumps(self.bot_context.tool_info(args.get("name")), ensure_ascii=False)
        if self.bot_context is not None and name == "bot_use_tool":
            from trade_compass_agent.runtime.schema_validator import validate_schema
            target = args.get("name")
            if target not in self.bot_context.discovered_tools:
                raise ValueError("先读取此工具的输入定义")
            definition = self.bot_context.tool_info(target)
            validate_schema(args.get("arguments"), definition["function"]["parameters"])
            # Re-enter the normal executor: every nested call gets the same
            # lease, capability, budget and existing business policy checks.
            self.bot_context.dispatched_use_tools.append(str(target))
            return self.execute(target, args["arguments"])
        if self.bot_context is not None and name.startswith("bot_"):
            return self.bot_context.execute(name, args, self.stack)

        if name in {"save_strategy_research", "run_strategy_backtest", "get_strategy_research"}:
            return tool_strategy_research(self.stack, name, args)

        if name == "record_short_stock_review":
            if self.short_stock_review is None or name in self._exclude_tools:
                return json.dumps({"error": "本轮未开放短线候选评估记录"}, ensure_ascii=False)
            self.trade_execution_guard()
            return json.dumps(self.short_stock_review.record(args), ensure_ascii=False)

        if name == "get_bars":
            return tool_get_bars(
                self.stack,
                asset_type=args.get("asset_type"),
                symbol=str(args.get("symbol", "")),
                timeframe=str(args.get("timeframe", "1d")),
                limit=int(args.get("limit", 60)),
            )
        if name == "get_market_pulse":
            return tool_get_market_pulse(self.stack)
        if is_builtin_operation_tool(name):
            return tool_run_builtin_operation(self.stack.config, name, args)
        if name == "get_fundamentals":
            return tool_get_fundamentals(self.stack, symbol=str(args.get("symbol", "")))
        if name == "get_events":
            return tool_get_events(
                self.stack,
                symbol=str(args.get("symbol", "")),
                limit=int(args.get("limit", 5)),
            )
        if name == "load_skill":
            skill_name = str(args.get("name", ""))
            reference = args.get("reference") or None
            result = tool_load_skill(memory_dir=memory_dir, name=skill_name, reference=reference)
            if not result.lstrip().startswith("{"):
                if skill_name and skill_name not in self._loaded_skills:
                    self._loaded_skills.append(skill_name)
                from trade_compass_agent.memory.skill_store import SkillStore
                SkillStore(memory_dir / "skills").record_use(skill_name)
                if self.on_event:
                    self.on_event(
                        TurnEvent(
                            event="skill_loaded",
                            data={"name": skill_name, "status": "ok"},
                        )
                    )
            return result
        if name == "fetch_url":
            return tool_fetch_url(str(args.get("url", "")))
        if name == "dispatch_specialists":
            tasks = args.get("tasks") or []
            return tool_dispatch_specialists(
                self.stack,
                list(tasks),
                config=self.stack.config,
                on_event=self.on_event,
            )
        if name == "search_memory":
            query = str(args.get("query", ""))
            self._reinforce_on_search(query)
            self._cross_recall_observations(query)
            return tool_search_memory(
                memory_dir,
                query,
                limit=int(args.get("limit", 8)),
            )
        if name == "write_memory":
            return tool_write_memory(
                memory_dir,
                str(args.get("scope", "general")),
                str(args.get("content", "")),
            )
        if name == "write_knowledge" and self._memory_store:
            from trade_compass_agent.runtime.tools.self_improve import tool_memory_write
            legacy_source = str(args.get("source", "") or args.get("scope", "") or "")
            def evaluate_memory(system, user):
                from trade_compass_agent.llm import create_chat_client
                from trade_compass_agent.llm.providers import ChatMessage
                return create_chat_client(self.stack.config).complete([
                    ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)]).content or ""
            return tool_memory_write(
                self._memory_store,
                action=str(args.get("action", "")),
                content=str(args.get("content", "")),
                target=str(args.get("target", "memory")),
                old_text=str(args.get("old_text", "")),
                source=legacy_source,
                actor=self._memory_actor,
                governance=self.stack.config.memory.governance,
                entry_id=args.get("entry_id"), expected_version=args.get("expected_version"),
                reason=str(args.get("reason", "")), evidence=args.get("evidence", []),
                replacements=args.get("replacements", []), llm_call=evaluate_memory, status=str(args.get("status", "all")),
                observations=self._obs_store,
            )
        if name == "skill_manage" and self._skill_store:
            from trade_compass_agent.runtime.tools.self_improve import tool_skill_manage
            return tool_skill_manage(
                self._skill_store,
                action=str(args.get("action", "")),
                name=str(args.get("name", "")),
                content=str(args.get("content", "")),
                old_text=str(args.get("old_text", "")),
                new_text=str(args.get("new_text", "")),
                actor=self._skill_actor,
                expected_version=args.get("expected_version"), reason=str(args.get("reason", "")),
                evidence=args.get("evidence", []), reference=str(args.get("reference", "")), version=str(args.get("version", "")),
            )
        if name == "session_search" and self._session_summary_store:
            query = str(args.get("query", ""))
            self._cross_recall_observations(query)
            return self._tool_session_search(
                query=query,
                limit=int(args.get("limit", 5)),
            )
        if name in RESEARCH_TASK_NAMES:
            return tool_research_tasks(self.stack.config, name, args, actor=self._memory_actor,
                                       user_message=self._trade_user_message, request_id=getattr(self, "_research_request_id", ""))
        if name == "schedule_task":
            from trade_compass_agent.runtime.tools.scheduler_tool import tool_schedule_task
            return tool_schedule_task(
                self.stack.config,
                name=str(args.get("name", "")),
                prompt=str(args.get("prompt", "")),
                schedule=str(args.get("schedule", "")),
                trading_day_only=bool(args.get("trading_day_only", False)),
            )
        if name == "list_scheduled_tasks":
            from trade_compass_agent.runtime.tools.scheduler_tool import tool_list_scheduled_tasks
            return tool_list_scheduled_tasks(self.stack.config)
        if name == "remove_scheduled_task":
            from trade_compass_agent.runtime.tools.scheduler_tool import tool_remove_scheduled_task
            return tool_remove_scheduled_task(self.stack.config, task_id=str(args.get("task_id", "")))
        if name == "get_risk_status":
            return self._tool_get_risk_status()
        if name == "get_market_constraints":
            return self._tool_get_market_constraints(str(args.get("symbol", "")))
        if name == "compute_rsi":
            return tool_compute_rsi(
                self.stack,
                symbol=str(args.get("symbol", "")),
                timeframe=str(args.get("timeframe", "1d")),
                period=int(args.get("period", 14)),
            )
        if name == "compute_macd":
            return tool_compute_macd(
                self.stack,
                symbol=str(args.get("symbol", "")),
                timeframe=str(args.get("timeframe", "1d")),
            )
        if name == "compute_bollinger":
            return tool_compute_bollinger(
                self.stack,
                symbol=str(args.get("symbol", "")),
                timeframe=str(args.get("timeframe", "1d")),
                period=int(args.get("period", 20)),
            )
        if name == "compute_volume_ratio":
            return tool_compute_volume_ratio(
                self.stack,
                symbol=str(args.get("symbol", "")),
                timeframe=str(args.get("timeframe", "1d")),
                period=int(args.get("period", 5)),
            )
        if name == "compute_ma":
            return tool_compute_ma(
                self.stack,
                symbol=str(args.get("symbol", "")),
                timeframe=str(args.get("timeframe", "1d")),
                periods=str(args.get("periods", "5,10,20,60")),
            )
        if name == "search_stock_news":
            return tool_search_stock_news(
                self.stack,
                symbol=str(args.get("symbol", "")),
                limit=int(args.get("limit", 10)),
            )
        if name == "search_announcements":
            return tool_search_announcements(
                self.stack,
                symbol=str(args.get("symbol", "")),
                limit=int(args.get("limit", 8)),
            )
        if name == "web_search":
            return tool_web_search(
                query=str(args.get("query", "")),
                limit=int(args.get("limit", 5)),
                data_dir=self.stack.config.data_dir,
            )
        if name == "search_market_flash":
            return tool_search_market_flash(
                limit=int(args.get("limit", 20)),
            )
        if name == "search_hot_stocks":
            return tool_search_hot_stocks(
                limit=int(args.get("limit", 15)),
            )
        if name == "search_lhb":
            return tool_search_lhb(
                symbol=args.get("symbol") or None,
                limit=int(args.get("limit", 10)),
            )
        if name == "search_concept_boards":
            return tool_search_concept_boards(
                limit=int(args.get("limit", 15)),
            )
        if name == "search_xueqiu_hot":
            return tool_search_xueqiu_hot(
                limit=int(args.get("limit", 15)),
            )
        if name == "search_market_activity":
            return tool_search_market_activity(
                limit=int(args.get("limit", 20)),
            )
        if name == "search_industry_boards":
            return tool_search_industry_boards(
                limit=int(args.get("limit", 15)),
            )
        if name == "search_research_reports":
            return tool_search_research_reports(
                symbol=str(args.get("symbol", "")),
                limit=int(args.get("limit", 8)),
            )
        if name == "search_institute_recommend":
            return tool_search_institute_recommend(
                symbol=str(args.get("symbol", "")),
                limit=int(args.get("limit", 8)),
            )
        if name == "search_x":
            handles_raw = args.get("handles")
            return tool_search_x(
                query=str(args.get("query", "")),
                handles=handles_raw,
                days_back=int(args.get("days_back", 7)),
            )
        if name == "search_x_kol":
            handles_raw = args.get("handles")
            return tool_search_x_kol(
                handles=handles_raw if isinstance(handles_raw, list) else None,
                topic=str(args.get("topic", "")),
                days_back=int(args.get("days_back", 14)),
            )
        if name == "sina_realtime_quote":
            return tool_sina_realtime_quote(
                symbols=str(args.get("symbols", "")),
            )
        if name == "eastmoney_news":
            return tool_eastmoney_news(
                limit=int(args.get("limit", 10)),
            )
        if name == "emit_signal":
            return tool_emit_signal(
                self.stack,
                symbol=args.get("symbol"),
                rating=args.get("rating"),
                confidence=args.get("confidence"),
                entry_price=args.get("entry_price"),
                stop_loss=args.get("stop_loss"),
                target_price=args.get("target_price"),
                reasoning=args.get("reasoning"),
                source_specialist=args.get("source_specialist", "agent"),
                source_tools=args.get("source_tools"),
                source_skills=args.get("source_skills"),
                account=args.get("account"),
                strategy_id=args.get("strategy_id"),
                strategy_version=args.get("strategy_version"),
                research_run_id=args.get("research_run_id"),
            )
        if name == "analyze_portfolio":
            return tool_analyze_portfolio(self.stack, planning_reference_date=self.planning_reference_date)
        if name == "place_paper_trade":
            if self.trade_execution_guard is not None:
                self.trade_execution_guard()
            from uuid import uuid4

            quantity = int(args.get("quantity") or 0)
            autonomous = self._is_autonomous_trade(args)
            if autonomous and args.get("price_source", "market_quote") != "market_quote":
                from trade_compass_agent.portfolio.trading_policy import TradeRejected
                raise TradeRejected("自主模拟交易必须使用市场成交价", "market_quote_required")
            trade_id = str(args.get("trade_id") or uuid4().hex[:16])
            self._last_trade_id = trade_id
            try:
                result = tool_place_paper_trade(
                    self.stack,
                    symbol=args.get("symbol"),
                    side=args.get("side"),
                    quantity=quantity,
                    trade_id=trade_id,
                    _autonomous=autonomous,
                    _loaded_skills=list(self._loaded_skills),
                    _execution_guard=self.trade_execution_guard,
                    _before_trade_commit=self.short_stock_review.before_trade_commit if self.short_stock_review else None,
                    _user_authorization_guard=self._authorize_user_order if not autonomous else None,
                    price=args.get("price"),
                    price_source=args.get("price_source", "market_quote"),
                    record_decision=args.get("record_decision", True),
                    signal_id=args.get("signal_id"),
                    reason=args.get("reason", ""),
                    account=args.get("account", "short_stock"),
                    previous_close=args.get("previous_close"),
                    is_st=args.get("is_st", False),
                    suspended=args.get("suspended", False),
                    is_t0=args.get("is_t0"),
                    price_limit_pct=args.get("price_limit_pct"),
                )
            except BaseException as exc:
                from trade_compass_agent.llm.providers import LLMExecutionCancelled

                if not isinstance(exc, (TimeoutError, LLMExecutionCancelled)):
                    self._last_trade_id = None
                raise
            self._last_trade_id = None
            return result
        if name == "batch_paper_trades":
            self._is_autonomous_trade(args, importing=True)
            from trade_compass_agent.runtime.tools.portfolio import tool_batch_paper_trades
            return tool_batch_paper_trades(self.stack, trades=args.get("trades", []))
        if name == "search_decisions":
            from trade_compass_agent.memory.decision_reconciler import reconcile_decisions
            from trade_compass_agent.memory.decision_store import DecisionStore
            reconcile_decisions(self.stack.config.data_dir, self.stack.config.trading_costs)
            store = DecisionStore(self.stack.config.data_dir)
            results = store.search(symbol=args.get("symbol"), status=args.get("status"), limit=args.get("limit", 10))
            from trade_compass_agent.runtime.tools.portfolio import _get_portfolio
            portfolio = _get_portfolio(self.stack)
            return json.dumps([
                {**r.__dict__, "execution_trades": portfolio.trade_history(
                    trade_ids={r.entry_trade_id, *r.outcome_trade_ids}),
                 "execution_note": "决策的 quantity/resolved_quantity 是买入及累计结算数量，逐笔成交以 execution_trades 的数量、时间、trade_id 为准。"}
                for r in results
            ], ensure_ascii=False, default=str)
        if name == "recall_timeline":
            from trade_compass_agent.memory.time_tree import TimeTree
            tt = TimeTree(self.stack.config.data_dir / "time_tree.db")
            concept = args.get("concept")
            if concept:
                nodes = tt.concept_timeline(concept, lookback_days=args.get("lookback_days", 30))
                if not nodes:
                    return json.dumps({"found": False, "concept": concept}, ensure_ascii=False)
                return json.dumps(
                    [{"date": n.id, "summary": n.summary[:200], "concepts": n.key_concepts, "symbols": n.key_symbols} for n in nodes],
                    ensure_ascii=False,
                )
            scope = args.get("scope", "today")
            return tt.recall(scope) or json.dumps({"found": False, "scope": scope}, ensure_ascii=False)
        if name == "recall_instrument":
            from trade_compass_agent.memory.instrument_store import InstrumentStore
            inst_store = InstrumentStore(self.stack.config.memory_dir)
            page = inst_store.recall(args["symbol"])
            if page is None:
                return json.dumps({"found": False, "symbol": args["symbol"]}, ensure_ascii=False)
            return page
        if name == "update_instrument_page":
            from trade_compass_agent.memory.instrument_store import InstrumentStore
            inst_store = InstrumentStore(self.stack.config.memory_dir)
            return json.dumps(
                inst_store.update_section(
                    symbol=args["symbol"], section=args["section"],
                    content=args["content"], name=args.get("name", ""),
                ),
                ensure_ascii=False,
            )
        if name == "check_exit_signals":
            return tool_check_exit_signals(self.stack)
        if name == "kline_forecast":
            from trade_compass_agent.runtime.tools.kline_forecast import tool_kline_forecast
            return tool_kline_forecast(self.stack, **args)
        if name == "chart_pattern":
            from trade_compass_agent.runtime.tools.chart_pattern import tool_chart_pattern
            return tool_chart_pattern(self.stack, **args)
        if name == "get_fund_flow":
            from trade_compass_agent.data.fund_flow import tool_get_fund_flow
            import json as _json
            category = str(args.get("category", "summary"))
            limit = int(args.get("limit", 10))
            return _json.dumps(tool_get_fund_flow(category=category, limit=limit), ensure_ascii=False)
        if name == "get_shareholder_structure":
            return tool_get_shareholder_structure(symbol=str(args.get("symbol", "")))
        if name == "get_chip_distribution":
            return tool_get_chip_distribution(symbol=str(args.get("symbol", "")))
        if name == "get_institutional_holdings":
            return tool_get_institutional_holdings(
                symbol=str(args.get("symbol", "")),
                limit=int(args.get("limit", 10)),
            )
        if name == "get_margin_data":
            return tool_get_margin_data(
                symbol=str(args.get("symbol", "")),
                limit=int(args.get("limit", 10)),
            )
        if name == "get_block_trades":
            return tool_get_block_trades(
                symbol=str(args.get("symbol", "")),
                limit=int(args.get("limit", 10)),
            )
        if name == "batch_get_bars":
            return tool_batch_get_bars(
                self.stack,
                symbols=str(args.get("symbols", "")),
                timeframe=str(args.get("timeframe", "1d")),
                limit=int(args.get("limit", 60)),
                summary_only=bool(args.get("summary_only", True)),
            )
        if name == "batch_get_fundamentals":
            return tool_batch_get_fundamentals(
                self.stack,
                symbols=str(args.get("symbols", "")),
            )
        if name == "batch_search_news":
            return tool_batch_search_news(
                self.stack,
                symbols=str(args.get("symbols", "")),
                limit_per_symbol=int(args.get("limit_per_symbol", 5)),
            )
        if name == "build_catalyst_calendar":
            return tool_build_catalyst_calendar(**args)
        if name == "build_idea_generation":
            return tool_build_idea_generation(**args)
        if name == "image_ocr":
            from trade_compass_agent.runtime.tools.image_tools import tool_image_ocr
            return tool_image_ocr(config=self.stack.config, **args)
        if name == "image_analyze":
            from trade_compass_agent.runtime.tools.image_tools import tool_image_analyze
            return tool_image_analyze(config=self.stack.config, **args)
        if self._mcp is not None and self._mcp.is_mcp_tool(name):
            return self._mcp.execute(name, args)
        return json.dumps({"error": f"unknown tool: {name}"}, ensure_ascii=False)

    def _tool_get_risk_status(self) -> str:
        from trade_compass_agent.risk import CooldownTracker
        from trade_compass_agent.portfolio import JsonPaperPortfolio

        config = self.stack.config
        tracker = CooldownTracker(
            config.data_dir / "cooldown_state.json",
            threshold=3,
        )
        portfolio = JsonPaperPortfolio(
            config.data_dir / "paper_trades.jsonl",
            costs=config.trading_costs,
        )
        realized = portfolio.realized_trades()
        recent_pnl = [t.pnl for t in realized[-10:]] if realized else []
        return json.dumps(
            {
                "cooldown_active": tracker.is_active(),
                "consecutive_losses": tracker.state.consecutive_losses,
                "cooldown_threshold": tracker.threshold,
                "total_realized_trades": len(realized),
                "recent_10_pnl": recent_pnl,
            },
            ensure_ascii=False,
        )

    def _tool_get_market_constraints(self, symbol: str) -> str:
        from datetime import date as date_type

        from trade_compass_agent.portfolio import JsonPaperPortfolio
        from trade_compass_agent.portfolio.market_rules import infer_market_rules
        from trade_compass_agent.portfolio.accounts import AccountStore

        config = self.stack.config
        portfolio = JsonPaperPortfolio(
            config.data_dir / "paper_trades.jsonl",
            costs=config.trading_costs,
        )
        rules = infer_market_rules(symbol)
        today = date_type.today()
        position_qty = 0
        bought_today_qty = 0
        for trade in portfolio.trades:
            if trade.symbol != symbol:
                continue
            if trade.side == "buy":
                position_qty += trade.quantity
                if trade.timestamp.date() == today:
                    bought_today_qty += trade.quantity
            else:
                position_qty -= trade.quantity
        position_qty = max(position_qty, 0)
        sellable_qty = max(position_qty - bought_today_qty, 0) if not rules.is_t0 else position_qty

        account_store = AccountStore(config.data_dir / "accounts.json")
        accounts = account_store.list()
        total_capital = sum(a.capital for a in accounts)
        from trade_compass_agent.portfolio.trading_policy import account_balances

        is_st = any(
            t.is_st for t in portfolio.trades if t.symbol == symbol
        )
        is_min_lot = position_qty > 0 and position_qty <= rules.min_lot
        return json.dumps(
            {
                "symbol": symbol,
                "board": rules.board,
                "is_st": is_st,
                "position_qty": position_qty,
                "sellable_today_qty": sellable_qty,
                "bought_today_qty": bought_today_qty,
                "price_limit_pct": rules.price_limit_pct,
                "min_lot": rules.min_lot,
                "is_min_lot": is_min_lot,
                "is_t0": rules.is_t0,
                "total_capital": total_capital,
                "account_balances": account_balances(portfolio, config.data_dir),
                "lot_note": (
                    f"持仓{position_qty}股=最小手数{rules.min_lot}股，无法部分减仓，只能全部卖出或继续持有"
                    if is_min_lot
                    else None
                ),
            },
            ensure_ascii=False,
        )

    def _tool_session_search(self, query: str, limit: int = 5) -> str:
        if not self._session_summary_store:
            return json.dumps({"error": "Session search not available"}, ensure_ascii=False)
        results = self._session_summary_store.search(query, limit=limit)
        if not results:
            return json.dumps({"results": [], "message": f"No past sessions found for '{query}'"}, ensure_ascii=False)
        return json.dumps(
            {
                "results": [
                    {
                        "session_id": r.session_id,
                        "title": r.title,
                        "summary": r.summary,
                        "turn_count": r.turn_count,
                        "symbols": r.symbols,
                        "started_at": r.started_at,
                    }
                    for r in results
                ],
                "total": len(results),
            },
            ensure_ascii=False,
        )

    def _reinforce_on_search(self, query: str) -> None:
        """Reinforce KNOWLEDGE/USER entries that relate to the search query."""
        if not self._memory_store:
            return
        try:
            query_lower = query.lower()
            for target in ("memory", "user"):
                for entry in self._memory_store.list_active(
                    target,
                    min_confidence=self.stack.config.memory.governance.min_inject_confidence,
                ):
                    if any(term in entry.text.lower() for term in query_lower.split() if len(term) >= 2):
                        self._memory_store.reinforce(entry.text[:50], target)
                        break
        except Exception as exc:
            logger.debug("Reinforce on search failed: %s", exc)

    def _cross_recall_observations(self, query: str) -> None:
        """Cross-recall: bump observation recall when the agent searches any store.

        ObservationStore.search() already tracks recall for its own results
        (inline recall). This method provides a second signal path: when the
        agent searches memory tree or session summaries, we also search
        observations with the same query to accumulate cross-store signals.

        Guards: skip overly broad queries (< 4 chars) and limit to 3 results
        to prevent false recall_count inflation.
        """
        if not self._obs_store:
            return
        query = query.strip()
        if len(query) < 4:
            return
        try:
            self._obs_store.search(query, limit=3)
        except Exception as exc:
            logger.debug("Cross-recall observations failed: %s", exc)
