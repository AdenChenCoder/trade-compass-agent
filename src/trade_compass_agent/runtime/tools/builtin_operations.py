"""Built-in Trade Compass operations.

Each function is an async operation handler with signature:
    async def handler(ctx: StepContext) -> StepOutput

Deterministic operations do pure computation; agent operations invoke
ScheduledAgentSession through the shared agent-session runner.
"""

from __future__ import annotations


import asyncio
import json
import logging
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from trade_compass_agent.evaluation.signal_store import append_signal, latest_signals_by_symbol
from trade_compass_agent.ops.agent_session import run_agent_step
from trade_compass_agent.ops.job_definition import StepContext, StepOutput
from trade_compass_agent.runtime.tools.artifact_tracking import update_artifact_tracking

logger = logging.getLogger(__name__)


async def agent_research_check(ctx: StepContext) -> StepOutput:
    from trade_compass_agent.ops.research_executor import run_research_agent
    data = await asyncio.to_thread(run_research_agent, ctx.config, ctx.upstream["check"].data,
                                   timeout=ctx.step_timeout_seconds or 3600)
    return StepOutput(message=data["research_result"]["summary"], data=data)


def _memory_llm_call(config, system_prompt: str, user_content: str) -> str:
    """Keep reasoning enabled for memory judgments and evidence validation."""
    from trade_compass_agent.llm.providers import ChatMessage, create_chat_client, llm_review_model_profile

    with llm_review_model_profile():
        return create_chat_client(config).complete([
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=user_content),
        ]).content or ""


def _summary_llm_call(config, system_prompt: str, user_content: str) -> str:
    """Compress existing facts without making knowledge or trading judgments."""
    from trade_compass_agent.llm.providers import llm_maintenance_mode

    with llm_maintenance_mode():
        return _memory_llm_call(config, system_prompt, user_content)


async def agent_autonomous_trading(ctx: StepContext) -> StepOutput:
    """Reassess the market and execute the agent's own paper-trading decisions."""
    from uuid import uuid4
    from trade_compass_agent.ops.autonomous_trading import JOB_ID, skip_reason
    from trade_compass_agent.runtime.tools.portfolio import _market_now

    reason = skip_reason(ctx.config.data_dir)
    if reason:
        return StepOutput(message=reason, data={"skipped": True, "reason": reason})
    step_id = f"execution-{ctx.run_id or uuid4().hex}"
    from trade_compass_agent.ops.run_content import read_morning_plan
    from trade_compass_agent.runtime.tools.short_stock_review import prepare_short_stock_review

    morning_plan = read_morning_plan(ctx.config.data_dir, ctx.date.isoformat())
    started_at = _market_now()
    candidate_prompt = ""
    review = None
    if started_at.date() == ctx.date:
        review = await asyncio.to_thread(prepare_short_stock_review, ctx.config, morning_plan, now=_market_now)
        if ctx.run_id:
            review.persist(ctx.config.data_dir, ctx.date, ctx.run_id)
        ctx.short_stock_review = review
        ctx.report_evidence.extend(review.evidence)
        rows = [
            {
                "标的": row["symbol"],
                "入选线索": "盘中资金榜" if row["source"] == "intraday_flow" else "晨间筛选",
                **({"L5 评级": row["l5_rating"]} if "l5_rating" in row else {}),
                "行情": row.get("live_quote"),
                "历史日线": row.get("daily_bars"),
                "证据缺口": row.get("gaps", []),
            }
            for row in review.candidates.values()
        ]
        candidate_prompt = (
            "\n以下为本轮短线股票账户的新建仓评估名单。榜单只提供发现线索，未给出行情时点。"
            f"候选取证核验时间（上海）为 {review.observed_at}。"
            "下方行情是本轮工具取得并在该时刻核验的报价，可依据各自的行情日期和时间作判断。"
            "上一交易日日线用于判断历史结构，交易前须另行核验实时价。"
            "晨间候选按 L5 评级排列，先核验强买入和买入，再核验其余标的。逐只评估证据充足的股票。"
            "盘中新发现的股票按同一套短线入场规则独立核验。"
            "未下单时用候选评估记录工具逐只提交判断和理由，提交后再结束本轮；"
            "已经核验的多只股票可以在同一轮发出各自的记录调用，无需逐只等待前一条回执。"
            "区分入场条件不满足与证据不足。已有下单回执时直接使用该回执。"
            "名单之外的持仓继续按原流程管理。"
            "报告用中文写候选来源、已提交的判断和依据，未提交的保留待判断，并保留真实数据缺口。"
            "候选记录工具名称、参数和状态码只供调用，报告正文无需展示。\n"
            + json.dumps(rows, ensure_ascii=False) + "\n"
        )

    prompt = (
        f"本轮盘中自主模拟交易启动时间（上海）为 {started_at.isoformat(timespec='seconds')}。\n"
        "本轮持续取证，启动时间不限制后续行情。按每次决策时已取得且仍有效的行情判断，"
        "后续工具回执可更新候选快照，获取时间不能代替行情观测时间。"
        "不得使用决策后的数据；尚未结束的分钟K线不能作为已收盘证据，"
        "不影响独立有效的实时报价。缺少策略必需的已完成K线时保留证据缺口。\n"
        "先 load_skill(name=autonomous-paper-trading)，按该流程查看当前账户、"
        "读取今日晨间计划与近期执行记录、刷新市场热点和行情，判断买入、卖出或持有。\n"
        "这是已授权的执行任务：形成当前可执行的买卖决策后直接 place_paper_trade，"
        "不要只发信号或等待用户确认；无需为产生交易而强行下单。"
        "收尾报告必须区分已成交（含 trade_id）、拒单及处理结果、未交易原因。"
        f"{candidate_prompt}"
        "\n以下为按任务日期读取的晨间计划原始记录，保留缺口和降级状态。"
        "它是前序研究依据，不是下单指令或当前行情；须按现行规则用本轮回执核验。"
        "缺失、失败或不可读时明确说明，历史搜索结果不得冒充今日计划。"
        "可基于新证据改变建议；涉及晨间候选或持仓建议时，说明沿用或改变的依据。\n"
        + json.dumps(morning_plan, ensure_ascii=False)
    )
    output = await run_agent_step(ctx, prompt, JOB_ID, step_id=step_id)
    if review is not None:
        output.data["short_stock_review"] = review.snapshot()
    output.message = output.data["analysis"]
    output.data["session_id"] = f"scheduler-{JOB_ID}-{step_id}-{ctx.date.isoformat()}"
    return output


# ═══════════════════════════════════════════════════════════════════════════
# premarket operations
# ═══════════════════════════════════════════════════════════════════════════

async def scan_portfolio_exits(ctx: StepContext) -> StepOutput:
    """Scan positions for exit signals using threshold rules."""
    _, positions = _load_portfolio_mtm(ctx.config)
    signal_map = _load_signal_map(ctx.config)
    alert_records = []
    alerts: list[str] = []
    for p in positions:
        emitted = _exit_alerts_for_position(p, signal_map)
        alerts.extend(emitted)
        alert_records.extend({"symbol": p.symbol, "message": msg} for msg in emitted)

    positions_detail = []
    for p in positions:
        pnl_pct = _position_pnl_pct(p)
        positions_detail.append({
            "symbol": p.symbol,
            "account": p.account.value if hasattr(p.account, "value") else str(p.account),
            "quantity": p.quantity,
            "avg_cost": p.avg_cost,
            "last_price": p.last_price,
            "price_is_fresh": p.price_is_fresh,
            "entry_trade_ids": list(getattr(p, "entry_trade_ids", ())),
            "pnl_pct": round(pnl_pct, 2),
        })

    return StepOutput(
        message=f"{len(positions)}个持仓, {len(alerts)}条预警",
        data={"positions": positions_detail, "alerts": alerts, "alert_records": alert_records},
    )


async def reconcile_portfolio_memory(ctx: StepContext) -> StepOutput:
    """Compare OMS positions against instrument pages to detect drift."""
    import re
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    portfolio = JsonPaperPortfolio(
        ctx.config.data_dir / "paper_trades.jsonl",
        costs=ctx.config.trading_costs,
    )
    oms_positions = {p.symbol: p.quantity for p in portfolio.positions()}
    portfolio.resolve_names()
    from trade_compass_agent.memory.instrument_store import InstrumentStore
    instruments = InstrumentStore(ctx.config.memory_dir)
    for symbol, name in getattr(portfolio, "_symbol_names", {}).items():
        if symbol in oms_positions:
            instruments.reconcile_name(symbol, name,
                recovery_dir=ctx.config.data_dir / "recovery" / "instrument-identities")

    instruments_dir = ctx.config.memory_dir / "instruments"
    memory_held: dict[str, str] = {}
    if instruments_dir.is_dir():
        for md_file in instruments_dir.glob("*.md"):
            symbol = md_file.stem
            try:
                text = md_file.read_text(encoding="utf-8")
            except Exception:
                continue
            if re.search(r"已平仓|已清仓", text):
                continue
            if re.search(r"持仓\d+股|持有|成本价|短线账户持仓|综合成本", text):
                memory_held[symbol] = md_file.name

    discrepancies: list[str] = []
    for sym in sorted(set(oms_positions) | set(memory_held)):
        in_oms = sym in oms_positions
        in_mem = sym in memory_held
        if in_oms and not in_mem:
            discrepancies.append(f"{sym}: OMS持仓{oms_positions[sym]}股，但无instrument页面")
        elif in_mem and not in_oms:
            discrepancies.append(f"{sym}: instrument页面标记持有，但OMS无持仓（可能已清仓未同步）")
        # quantity mismatch is harder to detect from markdown; skip for now

    if not discrepancies:
        return StepOutput(message="持仓与记忆一致", data={"discrepancies": []})

    return StepOutput(
        message=f"发现{len(discrepancies)}处持仓-记忆不一致",
        data={"discrepancies": discrepancies},
    )


_OVERNIGHT_NEWS_TOOL_WHITELIST = {
    "batch_search_news",
    "eastmoney_news",
    "fetch_url",
    "get_events",
    "load_skill",
    "search_announcements",
    "search_memory",
    "search_stock_news",
    "web_search",
    "write_memory",
}


async def scan_overnight_news(ctx: StepContext) -> StepOutput:
    """Agent operation: scan overnight news/announcements for held stocks."""
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    portfolio = JsonPaperPortfolio(
        ctx.config.data_dir / "paper_trades.jsonl",
        costs=ctx.config.trading_costs,
    )
    symbols = [p.symbol for p in portfolio.positions()]
    if not symbols:
        return StepOutput(message="空仓，无需扫描隔夜新闻", data={"summary": "空仓"})

    prompt = (
        f"请搜索以下 A 股标的的最新新闻和公告（昨日收盘后至今）：{', '.join(symbols)}\n"
        "重点关注：业绩预告、重大合同、股东增减持、监管处罚、行业政策变化。\n"
        "请简要总结每只股票的关键信息。如无重大消息，标注'无重大消息'。"
    )
    return await run_agent_step(
        ctx, prompt, "premarket", step_id="overnight_news",
        tool_whitelist=_OVERNIGHT_NEWS_TOOL_WHITELIST,
    )


_GLOBAL_MARKET_TOOL_WHITELIST = {
    "analyze_portfolio",
    "eastmoney_news",
    "fetch_url",
    "get_market_pulse",
    "load_skill",
    "search_market_flash",
    "search_memory",
    "sina_realtime_quote",
    "web_search",
    "write_memory",
}


async def check_global_markets(ctx: StepContext) -> StepOutput:
    """Agent operation: analyze global market impact on A-shares."""
    from trade_compass_agent.data.premarket_indices import US_INDEX_CLOSE_TOOL, read_us_index_closes
    from trade_compass_agent.runtime.tools.search import tool_sina_realtime_quote

    snapshot, closes = await asyncio.gather(
        asyncio.to_thread(tool_sina_realtime_quote, symbols="gb_dji,gb_ixic,gb_inx"),
        asyncio.to_thread(read_us_index_closes, ctx.date, ctx.config),
    )
    ctx.report_evidence.append(("sina_realtime_quote", snapshot))
    if closes is not None:
        ctx.report_evidence.append((US_INDEX_CLOSE_TOOL, json.dumps(closes, ensure_ascii=False)))
    close_prompt = (
        f"## 美股日线收盘回执\n{json.dumps(closes, ensure_ascii=False)}\n"
        "按回执列本轮取得的美东交易日与收盘值。对 missing_indices 可另查对应日期的可信来源。"
        "无法补齐时说明缺项及对判断的影响。\n\n"
    ) if closes is not None else ""
    prompt = (
        f"今天是 {ctx.date.isoformat()}，请分析全球市场对今日 A 股的影响：\n"
        "1. 美股三大指数最近一个已完成交易日的收盘情况（注明美东交易日期）\n"
        "2. 港股恒生指数表现\n"
        "3. 人民币汇率变动\n"
        "4. 大宗商品（原油、黄金）走势\n"
        "5. 综合判断对 A 股今日开盘的影响（利好/利空/中性）\n"
        "请简洁输出，每项 1-2 句话。\n\n"
        f"{close_prompt}"
        f"## 美股三大指数行情快照\n{snapshot}\n"
        "这是可能延迟的最新报价，不是已核实的收盘记录。按 market_date、market_time 和 as_of "
        "核对美东交易日期、夏令时、休市和提前收市；历史日期任务不能使用当前报价替代历史收盘。"
        "回执缺少收盘价时，请用新闻或交易所资料交叉核实；不能核实则明确写收盘数据缺口，"
        "可另列带时间的最新报价。prev_close 是快照对应的前一交易日收盘，不能当作本日收盘。"
        "逐项保留 errors 中的数据缺口，不用零值或其他市场替代。"
    )
    output = await run_agent_step(
        ctx, prompt, "premarket", step_id="global_market",
        tool_whitelist=_GLOBAL_MARKET_TOOL_WHITELIST,
    )
    output.data["us_index_snapshot"] = json.loads(snapshot)
    if closes is not None:
        output.data["us_index_closes"] = closes
    return output


def _premarket_market_prompt(market: dict) -> str:
    # The original checkpoints reach the publication verifier as upstream evidence.
    snapshot = market.get("us_index_snapshot")
    closes = market.get("us_index_closes")
    if not isinstance(closes, dict):
        return ("## 全球市场快照\n" + json.dumps(snapshot, ensure_ascii=False) + "\n\n"
                "全球市场快照只按其品种、时间和实际报价口径使用；仅凭最新报价不能判定已经核实的收盘价。")

    session_day = closes.get("market_date")
    missing = "、".join(closes.get("missing_indices", []))
    market_day = f"{session_day}（美东）" if session_day else "最近已收市交易日"
    heading = f"## Tushare Pro {market_day}日线收盘"
    lines = [heading]
    rows = closes.get("rows", [])
    for row in rows:
        change = f"，涨跌幅 {row['change_pct']}%" if "change_pct" in row else ""
        lines.append(f"- {row['name']} 收盘 {row['close']} 点{change}")
    if missing:
        lines.append(f"- 收盘待核对：{missing}")
        closed = {row["symbol"] for row in rows}
        quotes = snapshot.get("quotes", []) if isinstance(snapshot, dict) else []
        for row in quotes:
            if row["symbol"] in closed or (session_day is not None and row.get("market_date") != session_day):
                continue
            lines.append(f"- {row['name']} 最新报价 {row['price']} 点，报价时间 {row.get('market_time') or row.get('as_of')}")
    return "\n".join(lines)


async def agent_premarket_briefing(ctx: StepContext) -> StepOutput:
    """Agent operation: synthesize all premarket data into actionable briefing."""
    from trade_compass_agent.data.corporate_calendar import read_corporate_calendar, render_corporate_calendar
    from trade_compass_agent.llm.providers import check_execution_active

    portfolio = ctx.upstream.get("portfolio_scan", StepOutput.empty())
    news = ctx.upstream.get("overnight_news", StepOutput.empty())
    catalysts = ctx.upstream.get("catalyst_calendar", StepOutput.empty())
    global_mkt = ctx.upstream.get("global_market", StepOutput.empty())
    watchlists = ctx.config.watchlists
    symbols = dict.fromkeys([*(row["symbol"] for row in portfolio.data.get("positions", [])
                              if isinstance(row, dict) and isinstance(row.get("symbol"), str)),
                             *watchlists.stocks, *watchlists.etfs, *watchlists.mid_term])
    calendar = await asyncio.to_thread(read_corporate_calendar, ctx.date, symbols,
                                       sample=ctx.config.data_provider == "sample", data=ctx.config.data)
    calendar_text = render_corporate_calendar(calendar)
    check_execution_active()
    ctx.report_evidence.append(("premarket_corporate_calendar", json.dumps(calendar, ensure_ascii=False)))

    prompt = (
        f"报告交易日为 {ctx.date.isoformat()}，本次执行时间为 {datetime.now(ZoneInfo(ctx.config.scheduler.timezone)).isoformat()}。"
        "请基于以下信息给出盘前操作建议。若实际执行或取数已超过目标日盘前，标题须标明补验，"
        "不能把盘中或收盘数据当作目标日开盘前已知信息；旧新闻须保留事件日期，不能冒充当日板块行情。\n\n"
        f"{_reflection_section(ctx)}"
        f"## 持仓预警\n{json.dumps(portfolio.data.get('alerts', []), ensure_ascii=False)}\n"
        f"## 持仓详情\n{json.dumps(portfolio.data.get('positions', []), ensure_ascii=False)}\n\n"
        f"## 隔夜新闻\n{news.data.get('analysis', '未获取')}\n\n"
        f"## 催化剂日历\n{json.dumps(catalysts.data, ensure_ascii=False, indent=2)}\n\n"
        f"## 公司日历\n{calendar_text}\n\n"
        f"## 全球市场\n{global_mkt.data.get('analysis', '未获取')}\n{_premarket_market_prompt(global_mkt.data)}\n\n"
        "请输出：1) 今日关注事项 2) 持仓操作建议（加/减/持有/观望） 3) 风险提示"
    )
    output = await run_agent_step(ctx, prompt, "premarket", step_id=f"agent_briefing-{ctx.run_id or uuid4().hex}",
                                  tool_whitelist=_REVIEW_TOOL_WHITELIST)
    output.data["corporate_calendar"] = calendar
    return output


# ═══════════════════════════════════════════════════════════════════════════
# morning_plan operations
# ═══════════════════════════════════════════════════════════════════════════

# Enough for a cold universe at the free source's paced 20 requests/second.
_SCREENING_FETCH_TIMEOUT_SECONDS = 300.0
_SCREENING_SYMBOL_TIMEOUT_SECONDS = 10.0


async def run_screening_engine(ctx: StepContext) -> StepOutput:
    """L1-L4 screening engine. Pure computation, no LLM."""
    return await asyncio.to_thread(_run_screening_engine_sync, ctx)


def _run_screening_engine_sync(ctx: StepContext) -> StepOutput:
    try:
        from trade_compass_agent.screening.config import ScreeningConfig
        from trade_compass_agent.screening.universe import resolve_universe, filter_st
        from trade_compass_agent.screening.engine import run_screening
        from trade_compass_agent.data.providers import create_bulk_daily_provider
        from trade_compass_agent.data.fund_flow import FundFlowProvider
        import time
        import pandas as pd

        cfg = ScreeningConfig.from_env()
        stocks = resolve_universe(cfg.boards)
        if not stocks:
            return StepOutput(message="无法获取股票列表", data={"error": "无法获取股票列表", "candidates": []})

        if cfg.exclude_st:
            stocks = filter_st(stocks)

        provider = create_bulk_daily_provider(
            cache_dir=ctx.config.data_dir / "market_cache",
            data=ctx.config.data,
        )
        df_map: dict[str, pd.DataFrame] = {}
        symbols = [s.symbol for s in stocks]
        errors: dict[str, str] = {}
        t0 = time.monotonic()
        deadline = t0 + _SCREENING_FETCH_TIMEOUT_SECONDS
        from trade_compass_agent.data.network import run_with_timeout, short_error_message

        prefetch = getattr(provider, "prefetch_bars", None)
        if callable(prefetch):
            prefetch(symbols, limit=cfg.trading_days, timeout=_SCREENING_FETCH_TIMEOUT_SECONDS * 2 / 3)
        sources: dict[str, str] = {}

        def _fetch_one(symbol: str) -> tuple[str, pd.DataFrame | None, str]:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return symbol, None, "取数时间预算已用完"
                bars = run_with_timeout(
                    lambda: provider.get_bars(symbol, timeframe="1d", limit=cfg.trading_days),
                    min(remaining, _SCREENING_SYMBOL_TIMEOUT_SECONDS), f"screening {symbol}",
                )
                if bars:
                    sources[symbol] = bars[-1].source or "unknown"
                    return symbol, pd.DataFrame([
                        {"open": b.open, "high": b.high, "low": b.low,
                         "close": b.close, "volume": b.volume,
                         "amount": getattr(b, "amount", b.volume * b.close)}
                        for b in bars
                    ]), ""
            except Exception as exc:
                return symbol, None, short_error_message(exc)
            return symbol, None, "无可用行情"

        from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeoutError
        max_workers = min(cfg.fetch_workers, len(symbols))
        pool = ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures = [pool.submit(_fetch_one, s) for s in symbols]
            done = 0
            for fut in as_completed(futures, timeout=max(0, deadline - time.monotonic())):
                sym, df, error = fut.result()
                if df is not None:
                    df_map[sym] = df
                else:
                    errors[sym] = error
                done += 1
                if done % 500 == 0:
                    logger.info("Screening data fetch: %d/%d (%.0fs)", done, len(symbols), time.monotonic() - t0)
        except FutureTimeoutError:
            pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        for symbol in symbols:
            if symbol not in df_map:
                errors.setdefault(symbol, "取数超时或未完成")
        coverage = {"requested": len(symbols), "received": len(df_map), "missing": len(errors)}
        warnings = [f"行情覆盖 {len(df_map)}/{len(symbols)}，{len(errors)} 只取数失败或超时；候选仅基于已取得行情，不能视为完整全市场排名。"] if errors else []
        logger.info("Screening data fetch complete: %d/%d symbols in %.1fs", len(df_map), len(symbols), time.monotonic() - t0)
        if not df_map:
            return StepOutput(message="选股取数失败：没有可用行情", data={
                "error": "没有可用行情，无法完成选股", "candidates": [],
                "coverage": coverage, "warnings": warnings, "errors": errors,
            })

        hot_industries: list[str] = []
        hot_concepts: list[str] = []
        try:
            fp = FundFlowProvider()
            hot_industries = [f.sector_name for f in fp.get_sector_flow(category="industry", limit=5) if f.net_inflow > 0]
            hot_concepts = [f.sector_name for f in fp.get_sector_flow(category="concept", limit=5) if f.net_inflow > 0]
        except Exception as exc:
            logger.warning("Failed to fetch hot sectors: %s", exc)

        result = run_screening(df_map, cfg, stocks=stocks, hot_industries=hot_industries, hot_concepts=hot_concepts)
        candidates = [{"symbol": s.symbol, "score": s.composite} for s in result.top_n]

        return StepOutput(
            message=f"行情覆盖{len(df_map)}/{len(symbols)}只 → L1通过{result.l1_passed} → 评分{result.scored_count}只 → Top {len(candidates)}",
            data={
                "universe": result.universe_size, "l1_passed": result.l1_passed,
                "scored": result.scored_count, "candidates": candidates,
                "coverage": coverage, "warnings": warnings, "errors": errors,
                "data_sources": {source: list(sources.values()).count(source) for source in sorted(set(sources.values()))},
            },
        )
    except Exception as exc:
        logger.warning("Screening engine failed: %s", exc)
        return StepOutput(message=f"选股引擎失败: {exc}", data={"error": str(exc), "candidates": []})


async def run_l5_screener(ctx: StepContext) -> StepOutput:
    """Agent operation: L5 AI screener on top candidates."""
    screening = ctx.upstream.get("screening", StepOutput.empty())
    candidates = screening.data.get("candidates", [])
    if not candidates:
        error = screening.data.get("error")
        summary = _summarize_l5_signals([], [])
        if error:
            summary.update(status="upstream_unavailable", reason=error)
        return StepOutput(
            message="筛选数据不可用，跳过 L5" if error else "无候选，跳过 L5",
            data={"signals_emitted": 0, "signals": [], "summary": summary},
        )

    symbols = [c["symbol"] for c in candidates[:10]]

    try:
        from trade_compass_agent.evaluation.signal_tracker import SignalTracker
        from trade_compass_agent.llm.providers import check_execution_active
        from trade_compass_agent.runtime.market_stack import MarketStack
        from trade_compass_agent.runtime.specialists.run import run_specialist
        from trade_compass_agent.runtime.specialists.signal_parsing import parse_screener_signals
        from trade_compass_agent.runtime.tool_receipts import capture_receipts

        stack = MarketStack.from_config(ctx.config)
        task = (
            f"## 候选列表（共 {len(symbols)} 只）\n"
            "请依次分析以下候选股票，使用工具获取数据后给出结构化评级：\n"
            + ", ".join(symbols)
        )
        with capture_receipts() as receipts:
            report = await asyncio.to_thread(run_specialist, stack, "screener", task, config=ctx.config)
        report = report if isinstance(report, str) else ""
        try:
            result = json.loads(report)
        except (ValueError, TypeError):
            result = None
        failure = (
            str(result.get("incomplete_reason") or result.get("error") or "")
            if isinstance(result, dict) else ""
        )
        signals = [] if failure else parse_screener_signals(report, symbols)
        from collections import Counter

        counts = Counter(signal.symbol for signal in signals)
        signals = [signal for signal in signals if counts[signal.symbol] == 1]
        summary = _summarize_l5_signals(signals, candidates[:10])
        reason = failure or (
            "L5 返回空响应" if not report.strip() else
            "L5 未返回可解析的候选评级" if not signals else
            "L5 仅完成部分候选评级" if summary["uncovered_candidates"] else ""
        )
        if reason:
            summary["reason"] = _truncate_text(reason, 280)
            summary["cause"] = (
                "specialist_incomplete" if failure else
                "empty_response" if not report.strip() else
                "unparsed_ratings" if not signals else "missing_ratings"
            )
        summary["tool_receipt_count"] = len(receipts)
        result_data = {
            "signals_emitted": len(signals),
            "signals": [_signal_payload(signal, candidates) for signal in signals],
            "summary": summary,
            "report_excerpt": _truncate_text(report, 1600),
            **({"degraded": True, "warnings": [summary["reason"]]} if reason else {}),
        }
        if not signals:
            return StepOutput(message="L5 候选复核未完成", data=result_data)

        from trade_compass_agent.runtime.tools.signals import _record_audit

        tracker = SignalTracker(ctx.config.data_dir)

        for signal in signals:
            check_execution_active()
            append_signal(ctx.config.data_dir, signal)
            _record_audit(ctx.config.data_dir, signal)
            tracker.track_signal(signal.model_dump(mode="json"))

        return StepOutput(message=f"L5 审判产出 {len(signals)} 条信号", data=result_data)
    except Exception as exc:
        logger.warning("L5 screener failed: %s", exc)
        raise


def _signal_payload(signal, candidates: list[dict]) -> dict:
    payload = signal.model_dump(mode="json")
    score_by_symbol = {
        str(candidate.get("symbol")): candidate.get("score")
        for candidate in candidates
        if isinstance(candidate, dict)
    }
    if signal.symbol in score_by_symbol:
        payload["screening_score"] = score_by_symbol[signal.symbol]
    return payload


def _summarize_l5_signals(signals, candidates: list[dict]) -> dict:
    by_rating = {rating: 0 for rating in ("strong_buy", "buy", "hold", "sell", "strong_sell")}
    top_signals = []
    for signal in sorted(signals, key=lambda item: item.confidence, reverse=True):
        rating = signal.rating.value
        by_rating[rating] = by_rating.get(rating, 0) + 1
        top_signals.append(
            {
                "symbol": signal.symbol,
                "rating": rating,
                "confidence": signal.confidence,
                "reason": _truncate_text(signal.reasoning, 180),
                "entry_price": signal.entry_price,
                "stop_loss": signal.stop_loss,
                "target_price": signal.target_price,
                "risk_reward_ratio": signal.risk_reward_ratio,
            }
        )
    covered = {signal.symbol for signal in signals}
    candidate_symbols = [str(item.get("symbol")) for item in candidates if isinstance(item, dict) and item.get("symbol")]
    missing = [symbol for symbol in candidate_symbols if symbol not in covered]
    return {
        "status": ("partial" if signals else "incomplete") if missing else ("ok" if signals else "no_candidates"),
        "total": len(signals),
        "by_rating": by_rating,
        "top_signals": top_signals[:10],
        "actionable_buys": [
            item["symbol"]
            for item in top_signals
            if item["rating"] in {"strong_buy", "buy"}
        ][:5],
        "risk_or_avoid": [
            item["symbol"]
            for item in top_signals
            if item["rating"] in {"sell", "strong_sell"}
        ][:5],
        "uncovered_candidates": missing[:10],
    }


def _truncate_text(text: str | None, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


async def check_positions(ctx: StepContext) -> StepOutput:
    """Check current positions and P&L. Pure computation."""
    from trade_compass_agent.portfolio.planning import planning_close_references, premarket_reference_date

    reference_date = premarket_reference_date(ctx.date) if ctx.job_id == "morning_plan" else None
    references = {}
    if reference_date:
        from trade_compass_agent.portfolio import JsonPaperPortfolio
        from trade_compass_agent.runtime.market_stack import MarketStack
        portfolio = JsonPaperPortfolio(ctx.config.data_dir / "paper_trades.jsonl", costs=ctx.config.trading_costs)
        positions = portfolio.positions()
        references = planning_close_references(MarketStack.from_config(ctx.config).provider,
                                               [p.symbol for p in positions], reference_date)
    else:
        _, positions = _load_portfolio_mtm(ctx.config)
    detail = []
    for p in positions:
        detail.append({
            "symbol": p.symbol,
            "account": p.account.value if hasattr(p.account, "value") else str(p.account),
            "quantity": p.quantity,
            "avg_cost": p.avg_cost, "last_price": p.last_price,
            "price_source": p.price_source,
            "price_is_fresh": p.price_is_fresh,
            "entry_trade_ids": list(getattr(p, "entry_trade_ids", ())),
            "pnl_pct": round(_position_pnl_pct(p), 2),
            **({"planning_reference": references[p.symbol]} if p.symbol in references else {}),
        })

    stale_symbols = [p.symbol for p in positions if not p.price_is_fresh and p.symbol not in references]
    return StepOutput(
        message=f"{len(positions)}个持仓" if positions else "空仓",
        data={
            "positions": detail,
            "count": len(positions),
            "warnings": [
                f"{len(stale_symbols)}个持仓未获取到实时/最新行情: {', '.join(stale_symbols[:20])}"
            ] if stale_symbols else [],
        },
    )


_SECTOR_FLOW_TOOL_WHITELIST = {
    "get_fund_flow",
    "get_market_pulse",
    "load_skill",
    "recall_timeline",
    "search_concept_boards",
    "search_industry_boards",
    "search_market_activity",
    "search_market_flash",
    "search_memory",
    "sina_realtime_quote",
    "write_memory",
}


async def scan_sector_capital_flow(ctx: StepContext) -> StepOutput:
    """Agent operation: analyze sector capital flows."""
    prompt = (
        f"今天是 {ctx.date.isoformat()}，请分析 A 股市场板块资金流向：\n"
        "1. 资金净流入 Top 5 行业板块\n"
        "2. 资金净流入 Top 5 概念板块\n"
        "3. 主力资金流向趋势（与昨日对比）\n"
        "4. 判断今日的热点方向和值得关注的板块"
    )
    return await run_agent_step(
        ctx, prompt, "morning_plan", step_id="sector_flow",
        tool_whitelist=_SECTOR_FLOW_TOOL_WHITELIST,
    )


async def agent_morning_plan(ctx: StepContext) -> StepOutput:
    """Agent operation: synthesize screening + positions + sectors into trading plan."""
    screening = ctx.upstream.get("screening", StepOutput.empty())
    screener_ai = ctx.upstream.get("screener_ai", StepOutput.empty())
    positions = ctx.upstream.get("portfolio_check", StepOutput.empty())
    sector = ctx.upstream.get("sector_flow", StepOutput.empty())
    ideas = ctx.upstream.get("idea_generation", StepOutput.empty())
    risk = ctx.upstream.get("risk_review", StepOutput.empty())

    candidates = screening.data.get("candidates", [])
    decision_context = _build_morning_decision_context(
        candidates=candidates,
        l5_data=screener_ai.data,
        positions_data=positions.data,
        sector_data=sector.data,
        ideas_data=ideas.data,
        risk_data=risk.data,
    )
    decision_context["screening_coverage"] = screening.data.get("coverage", {})
    decision_context["screening_warnings"] = screening.data.get("warnings", [])
    if screening.data.get("error"):
        decision_context["screening_error"] = screening.data["error"]

    prompt = (
        f"今天是 {ctx.date.isoformat()}，请基于下方 decision_context 生成今日 A 股交易计划。\n\n"
        f"{_reflection_section(ctx)}"
        "## 执行边界\n"
        "- 这是最终计划合成步骤；decision_context 是初始上下文，不是唯一依据。\n"
        "- 如判断需要最新数据，可调用可用数据工具补齐，例如持仓最新价、K线/均线/RSI、组合盈亏、候选入场价与风险约束。\n"
        "- 若持仓 price_is_fresh=false，可调用 analyze_portfolio 或 sina_realtime_quote/get_bars 核实后再判断盈亏；无法核实时写入「数据缺口」。\n"
        "- 盘前允许使用 planning_reference 中已核验的上一交易日收盘价作计划参考，必须标注日期与来源；"
        "它不改变 price_is_fresh=false，不能把 last_price 或盈亏字段当作实时估值。"
        "若需评估参考盈亏，明确注明参考价日期；交易执行前仍须重新核验实时价格。\n"
        "- 禁止把 price_source=last_trade 或 avg_cost_fallback 的 last_price 解读为最新价；这种情况下不得写「成本价持平」。\n"
        "- 禁止调用下单/交易执行工具；本步骤只产出计划、信号和记忆记录。\n"
        "- 可以调用 emit_signal 记录最终结构化信号，如需归档计划摘要，调用 write_memory，scope 使用 market-notes。"
        "候选名单和评分以 screening 回执为准，L5 评级仅代表筛选意见。"
        "盘前零价、零成交量不能证明实时行情有效，缺少观测时点的资金榜只能作为未核时的线索。\n"
        "- 输出必须聚焦：持仓动作、新建仓候选、观察清单、风险约束、数据缺口。\n\n"
        "## decision_context\n"
        f"{json.dumps(decision_context, ensure_ascii=False, indent=2)}\n\n"
        "请输出：1) 今日核心结论 2) 持仓操作建议 3) 新建仓/观察候选 4) 风险提示 5) 数据缺口。"
    )
    output = await run_agent_step(
        ctx,
        prompt,
        "morning_plan",
        step_id="agent_plan",
        tool_whitelist=_MORNING_PLAN_TOOL_WHITELIST,
    )
    output.data["short_stock_candidates"] = {
        "screening_status": (
            "unavailable" if screening.data.get("error") else
            "partial" if screening.data.get("warnings") else
            "available" if screening.data.get("coverage") is not None else "unknown"
        ),
        "candidates": decision_context["candidate_snapshot"],
        "l5": decision_context["l5_summary"],
    }
    return output


_MORNING_PLAN_TOOL_WHITELIST = {
    "analyze_portfolio",
    "batch_get_bars",
    "batch_get_fundamentals",
    "batch_search_news",
    "chart_pattern",
    "check_exit_signals",
    "compute_bollinger",
    "compute_ma",
    "compute_macd",
    "compute_rsi",
    "compute_volume_ratio",
    "dispatch_specialists",
    "eastmoney_news",
    "emit_signal",
    "fetch_url",
    "get_bars",
    "get_block_trades",
    "get_chip_distribution",
    "get_events",
    "get_fund_flow",
    "get_fundamentals",
    "get_institutional_holdings",
    "get_margin_data",
    "get_market_constraints",
    "get_market_pulse",
    "get_shareholder_structure",
    "load_skill",
    "search_announcements",
    "search_concept_boards",
    "search_hot_stocks",
    "search_industry_boards",
    "search_institute_recommend",
    "search_lhb",
    "search_market_activity",
    "search_market_flash",
    "search_memory",
    "search_research_reports",
    "search_stock_news",
    "search_x",
    "search_x_kol",
    "search_xueqiu_hot",
    "sina_realtime_quote",
    "web_search",
    "write_memory",
}


def _build_morning_decision_context(
    *,
    candidates: list,
    l5_data: dict,
    positions_data: dict,
    sector_data: dict,
    ideas_data: dict,
    risk_data: dict,
) -> dict:
    l5_signals = l5_data.get("signals") if isinstance(l5_data, dict) else []
    l5_summary = l5_data.get("summary") if isinstance(l5_data, dict) else {}
    return {
        "candidate_snapshot": [
            {
                "symbol": str(item.get("symbol") or ""),
                "score": item.get("score"),
            }
            for item in candidates[:10]
            if isinstance(item, dict)
        ],
        "l5_summary": l5_summary if isinstance(l5_summary, dict) else {},
        "l5_top_signals": _compact_l5_signals(l5_signals),
        "positions": _compact_positions(positions_data.get("positions") if isinstance(positions_data, dict) else []),
        "sector_context": {
            "message": _truncate_text(sector_data.get("message") if isinstance(sector_data, dict) else "", 300),
            "analysis_excerpt": _truncate_text(sector_data.get("analysis") if isinstance(sector_data, dict) else "", 1200),
        },
        "ideas": _compact_ideas(ideas_data),
        "risk_review": _compact_risk_review(risk_data),
    }


def _compact_l5_signals(raw: object, limit: int = 10) -> list[dict]:
    if not isinstance(raw, list):
        return []
    signals: list[dict] = []
    for item in raw[:limit]:
        if not isinstance(item, dict):
            continue
        signals.append(
            {
                "symbol": item.get("symbol"),
                "rating": item.get("rating"),
                "confidence": item.get("confidence"),
                "screening_score": item.get("screening_score"),
                "entry_price": item.get("entry_price"),
                "stop_loss": item.get("stop_loss"),
                "target_price": item.get("target_price"),
                "risk_reward_ratio": item.get("risk_reward_ratio"),
                "reasoning": _truncate_text(item.get("reasoning"), 220),
            }
        )
    return signals


def _compact_positions(raw: object, limit: int = 25) -> list[dict]:
    if not isinstance(raw, list):
        return []
    positions: list[dict] = []
    for item in raw[:limit]:
        if not isinstance(item, dict):
            continue
        positions.append(
            {
                "symbol": item.get("symbol"),
                "quantity": item.get("quantity"),
                "avg_cost": item.get("avg_cost"),
                "last_price": item.get("last_price"),
                "price_source": item.get("price_source"),
                "price_is_fresh": item.get("price_is_fresh"),
                "pnl_pct": item.get("pnl_pct"),
                **({"planning_reference": item["planning_reference"]} if item.get("planning_reference") else {}),
            }
        )
    return positions


def _compact_ideas(raw: dict) -> dict:
    if not isinstance(raw, dict):
        return {"ideas": [], "warnings": []}
    ideas = raw.get("ideas")
    compact: list[dict] = []
    if isinstance(ideas, list):
        for item in ideas[:10]:
            if not isinstance(item, dict):
                continue
            compact.append(
                {
                    "symbol": item.get("symbol"),
                    "direction": item.get("direction"),
                    "score": item.get("score"),
                    "drivers": item.get("drivers") or [],
                    "risks": item.get("risks") or [],
                    "next_step": item.get("next_step"),
                }
            )
    return {
        "ideas": compact,
        "warnings": raw.get("warnings") if isinstance(raw.get("warnings"), list) else [],
    }


def _compact_risk_review(raw: dict) -> dict:
    if not isinstance(raw, dict):
        return {"warnings": []}
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    return {
        "metadata": metadata,
        "report_excerpt": _truncate_text(raw.get("report_markdown"), 1400),
        "warnings": raw.get("warnings") if isinstance(raw.get("warnings"), list) else [],
    }


# ═══════════════════════════════════════════════════════════════════════════
# close steps
# ═══════════════════════════════════════════════════════════════════════════

async def refresh_market_prices(ctx: StepContext) -> StepOutput:
    """Mark-to-market: refresh position prices."""
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack

    portfolio = JsonPaperPortfolio(
        ctx.config.data_dir / "paper_trades.jsonl",
        costs=ctx.config.trading_costs,
    )
    stack = MarketStack.from_config(ctx.config)
    positions = portfolio.positions_with_market_prices(stack.provider)

    total_value = sum(p.market_value for p in positions)
    total_unrealized = sum(p.unrealized_pnl for p in positions)

    detail = []
    for p in positions:
        pnl_pct = (p.last_price / p.avg_cost - 1) * 100 if p.avg_cost > 0 else 0
        detail.append({
            "symbol": p.symbol,
            "account": p.account.value if hasattr(p.account, "value") else str(p.account),
            "quantity": p.quantity,
            "avg_cost": p.avg_cost, "last_price": p.last_price,
            "price_source": p.price_source, "price_is_fresh": p.price_is_fresh,
            "entry_trade_ids": list(getattr(p, "entry_trade_ids", ())),
            "market_value": round(p.market_value, 2),
            "unrealized_pnl": round(p.unrealized_pnl, 2),
            "pnl_pct": round(pnl_pct, 2),
        })

    return StepOutput(
        message=f"{len(positions)}个持仓, 总市值{total_value:.0f}, P&L {total_unrealized:.0f}",
        data={"positions": detail, "total_value": total_value, "total_unrealized": total_unrealized},
    )


async def check_exit_signals(ctx: StepContext) -> StepOutput:
    """Check exit signals against refreshed prices."""
    from trade_compass_agent.portfolio.lot_sizing import format_pnl_alert

    mtm = ctx.upstream.get("mark_to_market", StepOutput.empty())
    signal_map = _load_signal_map(ctx.config)
    positions = mtm.data.get("positions", [])

    alert_records = []
    alerts: list[str] = []
    for p in positions:
        before = len(alerts)
        symbol = p["symbol"]
        pnl_pct = p.get("pnl_pct", 0)
        quantity = p.get("quantity", 0)
        sig = signal_map.get(symbol)
        if sig and sig.get("stop_loss") and p.get("market_value", 0) > 0:
            last_price = p.get("market_value", 0) / max(p.get("quantity", 1), 1)
            if last_price <= sig["stop_loss"]:
                alerts.append(f"{symbol} 触发止损(当前价≤{sig['stop_loss']})")
        lot_alert = format_pnl_alert(symbol, quantity, pnl_pct)
        if lot_alert:
            alerts.append(lot_alert)
        alert_records.extend({"symbol": symbol, "message": msg} for msg in alerts[before:])

    return StepOutput(
        message=f"{len(alerts)}条出场预警" if alerts else "无出场预警",
        data={"alerts": alerts, "alert_records": alert_records},
    )


_REVIEW_TOOL_WHITELIST = {
    "analyze_portfolio", "get_market_constraints", "get_risk_status", "check_exit_signals", "search_decisions",
    "get_bars", "get_events", "sina_realtime_quote", "compute_ma", "compute_rsi", "compute_macd",
    "compute_bollinger", "compute_volume_ratio", "get_market_pulse", "get_fundamentals",
    "get_chip_distribution", "get_fund_flow", "search_stock_news", "search_announcements",
    "fetch_url", "load_skill", "search_memory", "session_search", "recall_instrument", "recall_timeline",
}


async def agent_close_analysis(ctx: StepContext) -> StepOutput:
    """Agent operation: analyze today's price action for held positions."""
    mtm = ctx.upstream.get("mark_to_market", StepOutput.empty())
    exits = ctx.upstream.get("exit_check", StepOutput.empty())

    prompt = (
        f"收盘分析 {ctx.date.isoformat()}。请判断持仓逻辑是否仍成立：\n\n"
        f"{_reflection_section(ctx)}"
        f"## 持仓估值\n{json.dumps(mtm.data.get('positions', []), ensure_ascii=False, indent=2)}\n\n"
        f"## 出场信号\n{json.dumps(exits.data.get('alerts', []), ensure_ascii=False)}\n\n"
        "先用本轮工具核对持仓与走势，成本以持仓 avg_cost 为准，不能用全市场筹码平均成本替代。"
        "请分析：1) 每个持仓今日走势要点 2) 持仓逻辑是否有变化 3) 明日关注点"
    )
    return await run_agent_step(ctx, prompt, "close", step_id=f"agent_close_analysis-{ctx.run_id or uuid4().hex}",
                                tool_whitelist=_REVIEW_TOOL_WHITELIST)


# ═══════════════════════════════════════════════════════════════════════════
# eod_review steps
# ═══════════════════════════════════════════════════════════════════════════

async def review_pnl(ctx: StepContext) -> StepOutput:
    """Review P&L for all positions."""
    from trade_compass_agent.portfolio.lot_sizing import format_pnl_alert

    _, positions = _load_portfolio_mtm(ctx.config)
    total_unrealized = sum(p.unrealized_pnl for p in positions)
    total_value = sum(p.market_value for p in positions)

    alert_records = []
    alerts: list[str] = []
    detail = []
    for p in positions:
        pnl_pct = _position_pnl_pct(p)
        detail.append({
            "symbol": p.symbol,
            "account": p.account.value if hasattr(p.account, "value") else str(p.account),
            "quantity": p.quantity,
            "avg_cost": p.avg_cost,
            "last_price": p.last_price,
            "price_is_fresh": p.price_is_fresh,
            "entry_trade_ids": list(getattr(p, "entry_trade_ids", ())),
            "pnl_pct": round(pnl_pct, 2),
            "unrealized": round(p.unrealized_pnl, 2),
        })
        lot_alert = format_pnl_alert(p.symbol, p.quantity, pnl_pct)
        if lot_alert:
            alerts.append(lot_alert)
            alert_records.append({"symbol": p.symbol, "message": lot_alert})

    return StepOutput(
        message=f"持仓{len(positions)}个, 总市值{total_value:.0f}, P&L {total_unrealized:.0f}",
        data={"positions": detail, "alerts": alerts, "alert_records": alert_records, "total_value": total_value, "total_unrealized": total_unrealized},
    )


async def update_signal_tracker(ctx: StepContext) -> StepOutput:
    """Update signal tracker with current position data."""
    from trade_compass_agent.evaluation.signal_tracker import SignalTracker

    portfolio, positions = _load_portfolio_mtm(ctx.config)
    tracker = SignalTracker(ctx.config.data_dir)
    from trade_compass_agent.evaluation.signal_execution import reconcile_signal_executions
    reconcile_signal_executions(ctx.config.data_dir, portfolio)
    expired = tracker.expire_pending(as_of=ctx.date)
    position_map = {(p.symbol, p.account.value): p for p in positions}
    updated = 0
    from trade_compass_agent.concurrency import file_transaction
    with file_transaction(tracker.path.with_suffix(".lock")), tracker._lock:
        records = tracker._load_all()
        active = [signal for signal in records if signal.status == "active"]
        for signal in active:
            p = position_map.get((signal.symbol, signal.account))
            if p and signal.actual_entry and signal.actual_entry > 0 and p.price_is_fresh:
                current_pnl = (p.last_price / signal.actual_entry - 1) * 100
                signal.max_favorable = max(signal.max_favorable, current_pnl)
                signal.max_adverse = min(signal.max_adverse, current_pnl)
                updated += 1
        if updated:
            tracker._save_all(records)

    return StepOutput(
        message=f"信号追踪: {len(active)}条活跃, {updated}条已更新, {expired}条过期收敛",
        data={"active_count": len(active), "updated": updated, "expired": expired},
    )


async def sync_instrument_pages(ctx: StepContext) -> StepOutput:
    """Ensure markdown instrument pages exist and reflect the OMS trade ledger."""
    from collections import defaultdict

    from trade_compass_agent.memory.instrument_store import InstrumentStore
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    portfolio = JsonPaperPortfolio(
        ctx.config.data_dir / "paper_trades.jsonl",
        costs=ctx.config.trading_costs,
    )
    trades_by_symbol = defaultdict(list)
    for trade in sorted(portfolio.trades, key=lambda item: item.timestamp):
        trades_by_symbol[trade.symbol].append(trade)

    if not trades_by_symbol:
        return StepOutput(message="无交易流水，无需同步个股档案", data={"created": 0, "updated": 0})

    store = InstrumentStore(ctx.config.memory_dir)
    created = 0
    updated = 0

    for symbol, trades in sorted(trades_by_symbol.items()):
        existed = store.exists(symbol)
        result = store.replace_trade_history(symbol, [_instrument_trade_entry(trade) for trade in trades])
        if not result.get("ok"):
            logger.warning("Instrument page sync failed for %s: %s", symbol, result.get("error"))
            continue
        if existed:
            updated += 1
        else:
            created += 1

    return StepOutput(
        message=f"个股档案同步完成: 新建{created}个, 更新{updated}个",
        data={"created": created, "updated": updated, "symbols": sorted(trades_by_symbol)},
    )


def _instrument_trade_entry(trade) -> str:
    account = trade.account.value if hasattr(trade.account, "value") else str(trade.account)
    entry = f"- {trade.timestamp:%Y-%m-%d} {trade.side} {trade.quantity}股 @{trade.price:g} [{account}]"
    if trade.reason:
        entry += f" ({trade.reason})"
    return entry


async def update_stock_profiles(ctx: StepContext) -> StepOutput:
    """Update stock profiles from recently closed trades."""
    from trade_compass_agent.config import settings_from_config
    from trade_compass_agent.memory.enhanced import EnhancedMemory
    from trade_compass_agent.portfolio import JsonPaperPortfolio

    settings = settings_from_config(ctx.config)
    portfolio = JsonPaperPortfolio(
        ctx.config.data_dir / "paper_trades.jsonl",
        costs=ctx.config.trading_costs,
    )
    realized = portfolio.realized_trades()
    if not realized:
        return StepOutput(message="无已平仓交易", data={"updated": 0})

    memory = EnhancedMemory(settings.memory_dir)
    today = ctx.date
    recent_trades = [r for r in realized if (today - r.closed_at.date()).days <= 1]
    updated = 0

    for trade in recent_trades:
        pnl_pct = 0.0
        holding_days = 0
        if trade.entry_price > 0:
            pnl_pct = (trade.exit_price - trade.entry_price) / trade.entry_price * 100
        if hasattr(trade, "opened_at") and trade.opened_at:
            holding_days = (trade.closed_at - trade.opened_at).days

        outcome = "win" if pnl_pct > 1.0 else ("loss" if pnl_pct < -1.0 else "breakeven")
        memory.record_trade_to_profile(
            symbol=trade.symbol, outcome=outcome,
            pnl_pct=pnl_pct, holding_days=holding_days,
        )
        updated += 1

    return StepOutput(message=f"更新 {updated} 个股票画像", data={"updated": updated})


async def reflect_decisions(ctx: StepContext) -> StepOutput:
    """Generate reflections for settled trade decisions (resolved → reflected)."""
    from trade_compass_agent.llm.providers import ChatMessage, create_chat_client
    from trade_compass_agent.ops import curate_decisions
    from trade_compass_agent.runtime.exceptions import AgentUnavailableError

    llm_call = None
    if ctx.config.agent.require_llm:
        try:
            client = create_chat_client(ctx.config)

            def _llm_call(system_prompt: str, user_content: str) -> str:
                msgs = [
                    ChatMessage(role="system", content=system_prompt),
                    ChatMessage(role="user", content=user_content),
                ]
                return client.complete(msgs).content or ""

            llm_call = _llm_call
        except AgentUnavailableError:
            llm_call = None

    reflected_ids = await asyncio.to_thread(
        curate_decisions,
        ctx.config.data_dir,
        max_reflect=10,
        llm_call=llm_call,
        trading_costs=ctx.config.trading_costs,
    )
    if reflected_ids:
        return StepOutput(
            message=f"决策复盘: 完成 {len(reflected_ids)} 条",
            data={"reflected_count": len(reflected_ids), "reflected_ids": reflected_ids},
        )
    return StepOutput(message="决策复盘: 暂无待复盘决策", data={"reflected_count": 0, "reflected_ids": []})


async def agent_eod_reflection(ctx: StepContext) -> StepOutput:
    """Agent operation: compare signals vs actual performance."""
    pnl = ctx.upstream.get("pnl_review", StepOutput.empty())
    signals = ctx.upstream.get("signal_tracking", StepOutput.empty())
    artifacts = ctx.upstream.get("research_artifacts", StepOutput.empty())

    from trade_compass_agent.ops.run_content import read_short_stock_reviews
    from trade_compass_agent.runtime.review_period import TOOL, ReviewPeriod
    from trade_compass_agent.runtime.tools.short_stock_review import daily_stock_review_text

    replay = ctx.review_replay
    candidate_reviews = replay.candidates if replay else read_short_stock_reviews(ctx.config.data_dir, ctx.date)
    ctx.report_appendix = daily_stock_review_text(candidate_reviews)
    period = replay.period if replay else ReviewPeriod.read(ctx.config, ctx.date)
    ctx.review_period = period
    ctx.report_evidence.append((TOOL, json.dumps(period.evidence, ensure_ascii=False)))
    today = datetime.now(ZoneInfo(ctx.config.scheduler.timezone)).date()
    valuation = pnl.data if replay or ctx.date == today else {"status": "未取得报告当日持仓估值"}
    prompt = (
        f"今日盘后反思 {ctx.date.isoformat()}。对比信号预测与实际表现：\n\n"
        f"{_reflection_section(ctx)}"
        f"{period.prompt()}"
        f"{_review_execution_section(ctx, days=1)}"
        "短线候选覆盖由当日逐轮记录汇总。没有对应报价和后续走势证据时，"
        "零成交、观望或缺少判断都不能证明避开亏损，也不能据此推导板块退潮。\n\n"
        f"## 今日 P&L\n{json.dumps(valuation, ensure_ascii=False, indent=2)}\n\n"
        f"## 信号追踪\n活跃信号 {signals.data.get('active_count', '未知')} 条，"
        f"已更新 {signals.data.get('updated', '未知')} 条\n\n"
        f"## 研究资产追踪\n{json.dumps(artifacts.data, ensure_ascii=False, indent=2)}\n\n"
        "请分析：1) 哪些决策做对了？为什么？ 2) 哪些决策有问题？如何改进？ 3) 需要调整的交易规则？"
        "根据证据总结今日持仓状态和核心教训。\n\n"
        "以期内账本统计当日成交及扣费后已实现损益。归因限于当日的执行、计划、信号或持仓管理，"
        "历史建仓可为当日卖出或期末持仓提供背景，已经结束的往期交易不列为当日案例。"
        "跨日价格比较注明日期，零成交日仍照常分析当日有记录的观察与执行。"
    )
    output = await run_agent_step(ctx, prompt + (replay.writer_context() if replay else ""), "eod_review",
                                  step_id=f"agent_eod_reflection-{ctx.run_id or uuid4().hex}",
                                  tool_whitelist=set() if replay else _REVIEW_TOOL_WHITELIST)
    output.data["short_stock_daily_review"] = candidate_reviews
    return output


# ═══════════════════════════════════════════════════════════════════════════
# postmarket steps
# ═══════════════════════════════════════════════════════════════════════════

async def write_audit_summary(ctx: StepContext) -> StepOutput:
    """Write daily audit summary to vault."""
    from trade_compass_agent.config import settings_from_config
    from trade_compass_agent.memory import MemoryVault
    from trade_compass_agent.ops.audit import JsonAuditLog

    settings = settings_from_config(ctx.config)
    vault = MemoryVault(settings.memory_dir)
    audit = JsonAuditLog(ctx.config.data_dir / "audit.jsonl")
    today = ctx.date

    today_turns = [e for e in audit.events if e.event_type == "agent_turn" and e.timestamp.date() == today]

    lines = [f"# Post-market Summary {today.isoformat()}", "", f"- audit_events: {len(audit.events)}", "", "## Agent Turns Today"]
    if today_turns:
        for event in today_turns[-10:]:
            symbols = ", ".join(event.payload.get("symbols", []))
            lines.append(f"- {event.timestamp:%H:%M} {event.summary[:80]} [{symbols}]")
    else:
        lines.append("- (no agent turns today)")

    from trade_compass_agent.evaluation.follow_through import select_signal_audit_events

    lines.extend(["", "## Recommendations"])
    all_signals = select_signal_audit_events(audit.events, limit=500)
    today_signals = [e for e in all_signals if e.timestamp.date() == today]
    for event in today_signals[-15:]:
        lines.append(f"- {event.timestamp.date()} {event.summary}")
    if not today_signals:
        if all_signals:
            lines.append(f"- (no signals emitted on {today.isoformat()}; {len(all_signals)} historical signals in audit)")
        else:
            lines.append("- (none)")

    path = vault.root / "daily_reviews" / f"{today.isoformat()}-audit.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return StepOutput(
        message=f"审计摘要: {len(today_turns)} 次 Agent 对话, {len(today_signals)} 条今日信号",
        data={"agent_turns": len(today_turns), "signals_today": len(today_signals), "artifact": str(path)},
    )


async def curate_knowledge(ctx: StepContext) -> StepOutput:
    """Curator: archive stale/inactive entries, scan conflicts, semantic merge."""
    curator_cfg = ctx.config.memory.curator
    if not curator_cfg.enabled:
        return StepOutput(message="Curator 已禁用", data={})

    from trade_compass_agent.memory.contradiction import apply_conflict_reports, scan_active_conflicts
    from trade_compass_agent.memory.memory_store import MemoryStore
    from trade_compass_agent.memory.semantic_merge import maintain_memory
    from trade_compass_agent.memory.skill_store import SkillStore
    from trade_compass_agent.memory.write_gate import SemanticWriteGate
    from trade_compass_agent.runtime.bootstrap import GROUNDING_RULES

    skill_store = SkillStore(ctx.config.memory_dir / "skills")
    gate = SemanticWriteGate(skill_store=skill_store)
    gov = ctx.config.memory.governance
    mem_store = MemoryStore(
        ctx.config.memory_dir,
        write_gate=gate,
        min_inject_confidence=gov.min_inject_confidence,
    )

    def _llm_call(system_prompt: str, user_content: str) -> str:
        return _memory_llm_call(ctx.config, system_prompt, user_content)

    archived_confidence = mem_store.archive_stale("memory")
    archived_inactive = mem_store.archive_inactive("memory", curator_cfg.stale_days)

    conflicts_applied: list[dict[str, str]] = []
    conflict_scan_pending = False
    conflict_scan_status = "skipped"
    if curator_cfg.scan_conflicts and mem_store.list_active("memory", min_confidence=gov.min_inject_confidence):
        skills = skill_store.list_skills(include_stale=False)
        skills_summary = "\n".join(f"- {s.name}: {s.description or ''}" for s in skills[:20]) if skills else ""
        active = mem_store.list_active("memory", min_confidence=gov.min_inject_confidence)
        from trade_compass_agent.memory.rules_store import RulesStore
        try:
            reports = scan_active_conflicts(active, GROUNDING_RULES, skills_summary, _llm_call,
                                           user_rules=RulesStore(ctx.config.memory_dir).read_for_prompt())
        except Exception as exc:
            conflict_scan_pending = True
            conflict_scan_status = "pending"
            logger.warning("Knowledge conflict review pending: %s", exc)
        else:
            conflict_scan_status = "completed"
            conflicts_applied = apply_conflict_reports(reports, mem_store)

    merged_clusters = 0
    maintenance_pending = False
    try:
        from trade_compass_agent.memory.observation_store import ObservationStore
        maintenance = maintain_memory(mem_store, _llm_call,
                                      observations=ObservationStore(ctx.config.data_dir / "observations.db"))
        merged_clusters = maintenance.get("merged_clusters", 0)
        if not maintenance.get("ok"):
            maintenance_pending = True
            logger.warning("Memory maintenance pending: %s", maintenance)
    except Exception as exc:
        maintenance_pending = True
        logger.warning("Semantic merge in curator failed: %s", exc)

    warnings = []
    if conflict_scan_pending:
        warnings.append("知识冲突审查未完成，需后续重试。")
    if maintenance_pending:
        warnings.append("部分记忆候选尚未完成复评，保留待后续重试。")
    return StepOutput(
        message=(
            f"Curator: {len(conflicts_applied)} conflict fix(es), "
            f"{len(archived_confidence)} low-confidence, "
            f"{len(archived_inactive)} inactive, {merged_clusters} merged"
            + ("；知识冲突审查未完成" if conflict_scan_pending else "")
        ),
        data={
            "conflicts_applied": len(conflicts_applied),
            "archived_confidence": len(archived_confidence),
            "archived_inactive": len(archived_inactive),
            "merged_clusters": merged_clusters,
            "actions": conflicts_applied,
            "conflict_scan_status": conflict_scan_status,
            "maintenance_status": "pending" if maintenance_pending else "completed",
            "degraded": maintenance_pending or conflict_scan_pending,
            "warnings": warnings,
        },
    )


async def resolve_reflections(ctx: StepContext) -> StepOutput:
    """Resolve pending reflections from all built-in jobs."""
    from trade_compass_agent.ops.reflection import JobReflection
    from trade_compass_agent.ops.reflection_resolver import BUILTIN_JOB_IDS, resolve_all_job_reflections

    results = resolve_all_job_reflections(ctx.config.memory_dir, ctx.config, as_of=ctx.date)
    total = sum(len(v) for v in results.values())
    reflection = JobReflection(ctx.config.memory_dir)
    pending_by_reason: dict[str, int] = {}
    for job_id in BUILTIN_JOB_IDS:
        for reason, count in reflection.pending_reasons(job_id).items():
            pending_by_reason[reason] = pending_by_reason.get(reason, 0) + count
    pending = sum(pending_by_reason.values())
    waiting = pending_by_reason.get("stale_quote", 0)
    message = f"已完成 {total} 条反思，待处理 {pending} 条"
    if waiting:
        message += f"，其中 {waiting} 条等待有效行情"
    return StepOutput(message=message, data={
        "resolved_count": total,
        "by_job": {job_id: len(resolved) for job_id, resolved in results.items()},
        "lessons": [r.lesson for resolved in results.values() for r in resolved],
        "pending_count": pending,
        "pending_by_reason": pending_by_reason,
    })


async def update_research_artifacts(ctx: StepContext) -> StepOutput:
    """Summarize durable catalyst and idea workflow artifacts."""
    return await update_artifact_tracking(ctx)


def _review_execution_context(ctx: StepContext, *, days: int) -> dict:
    """Read the same job ledger as the workbench, using the review's local days."""
    import sqlite3

    path = ctx.config.data_dir / "scheduler.db"
    if not path.exists():
        return {"available": False, "reason": "尚无任务运行记录库"}
    start = ctx.date - timedelta(days=days - 1)
    zone = ZoneInfo(ctx.config.scheduler.timezone)
    try:
        with sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=5) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT id,job_id,trigger,status,error,started_at,finished_at,created_at FROM job_runs "
                "WHERE coalesce(started_at,created_at)>=? AND coalesce(started_at,created_at)<? "
                "ORDER BY coalesce(started_at,created_at)",
                ((start - timedelta(days=1)).isoformat(), (ctx.date + timedelta(days=2)).isoformat()),
            ).fetchall()
    except sqlite3.Error:
        logger.warning("Review could not read task outcomes", exc_info=True)
        return {"available": False, "reason": "任务状态未取得，不能据此判断运行正常"}
    counts: dict[str, dict[str, int]] = {}
    by_trigger: dict[str, dict[str, int]] = {}
    status_counts: dict[str, int] = {}
    receipts_by_job: dict[str, int] = {}
    traced_runs = 0
    observed_receipts = 0
    recent = []
    for row in rows:
        if row["id"] == ctx.run_id:
            continue
        stamp = datetime.fromisoformat(row["started_at"] or row["created_at"])
        local_day = (stamp.astimezone(zone) if stamp.tzinfo else stamp).date()
        if not start <= local_day <= ctx.date:
            continue
        statuses = counts.setdefault(row["job_id"], {})
        statuses[row["status"]] = statuses.get(row["status"], 0) + 1
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1
        triggered = by_trigger.setdefault(row["trigger"], {})
        triggered[row["status"]] = triggered.get(row["status"], 0) + 1
        # Only run-owned sessions are attributable. Shared legacy sessions stay
        # unknown rather than borrowing another run's tool activity.
        session_files = list((ctx.config.data_dir / "agent_sessions").glob(f"*-{row['id']}-*.jsonl"))
        receipt_count = None
        if session_files:
            try:
                receipt_count = sum(json.loads(line).get("role") == "tool"
                                    for file in session_files for line in file.read_text().splitlines() if line.strip())
            except (OSError, ValueError, AttributeError):
                receipt_count = None
        if receipt_count is not None:
            traced_runs += 1
            observed_receipts += receipt_count
            receipts_by_job[row["job_id"]] = receipts_by_job.get(row["job_id"], 0) + receipt_count
        recent.append({"run_id": row["id"], "job_id": row["job_id"], "status": row["status"],
                       "trigger": row["trigger"], "error": row["error"],
                       "observed_tool_receipts": receipt_count,
                       "started_at": row["started_at"], "finished_at": row["finished_at"]})
    return {"available": True, "from_date": start.isoformat(), "through_date": ctx.date.isoformat(),
            "timezone": ctx.config.scheduler.timezone, "total_runs": len(recent), "status_counts": status_counts,
            "by_job": counts, "by_trigger": by_trigger,
            "observed_tool_receipts": observed_receipts, "tool_receipts_by_job": receipts_by_job,
            "runs_with_receipt_trace": traced_runs, "runs_without_receipt_trace": len(recent) - traced_runs,
            "recent_runs": recent[-12:], "recent_runs_limit": 12, "recent_runs_truncated": len(recent) > 12}


def _review_execution_section(ctx: StepContext, *, days: int) -> str:
    source = ctx.review_replay.execution if ctx.review_replay else _review_execution_context(ctx, days=days)
    ledger = json.dumps(source, ensure_ascii=False)
    ctx.report_evidence.append(("task_run_ledger", ledger))
    return ("## 任务执行记录\n" + ledger + "\n"
            "任务总数及状态计数以 total_runs、status_counts、by_job 为准；recent_runs 仅是截取的最近明细，不是全部运行。"
            "按 by_trigger 区分定时调度 scheduler 与 cli/api 等手动重跑，不得把所有运行称为定时任务。"
            "具体失败原因以 error 为准，未取得的原因不能自行推定为超时。"
            "observed_tool_receipts 是按本次运行ID关联的已保存工具回执记录数，不是成交数或完整检查数。"
            "存在回执说明至少已有部分工具活动，不能称这些运行从未进入执行逻辑；回执未知或为零也不能反推完全未执行。"
            "上下文预算的输入、输出预留和窗口按 token 计数，判断超限时须将输入与输出预留相加，不能写成字符数。"
            "超时和上下文错误不证明并发冲突、调度重入或互斥缺失；没有诊断证据的根因只能列为待验证假设。"
            "须结合任务状态与本轮核对的成交流水区分正常观望、检查未完成及成交后报告失败。"
            "零成交不能证明风控有效或执行纪律；任务失败也不能证明没有成交。"
            "缺少完整决策轨迹时明确不能评价执行质量；单次反思仅作待验证假设，不直接定为根因或通用规则。"
            "预设止损价只是计划阈值，不等于已提交、已接受的止损委托；没有实际委托及执行机制证据，"
            "不得称其为任务失败时仍有效的自动保护。"
            "连涨、连跌及连续天数须逐日核对带日期的行情，不能由区间首尾价格推断。\n\n")


async def agent_daily_journal(ctx: StepContext) -> StepOutput:
    """Agent operation: write a reflective daily trading journal."""
    audit = ctx.upstream.get("audit_summary", StepOutput.empty())
    reflection = ctx.upstream.get("reflection", StepOutput.empty())

    today_lessons = reflection.data.get("lessons") or []
    prompt = (
        f"今日交易日记 {ctx.date.isoformat()}。请撰写一份有逻辑、有反思的交易日记：\n\n"
        f"## 今日数据\n"
        f"- Agent 对话次数: {audit.data.get('agent_turns', 0)}\n"
        f"- 反思决议: {reflection.message}\n\n"
        f"{_review_execution_section(ctx, days=1)}"
        f"{_reflection_section(ctx)}"
        + (
            f"## 今日新决议\n{json.dumps(today_lessons, ensure_ascii=False)}\n\n"
            if today_lessons
            else ""
        )
        + "请写一份简洁的交易日记（200-400字），重点反思今日的决策质量和学到的教训。"
    )
    return await run_agent_step(ctx, prompt, "postmarket", step_id=f"agent_daily_journal-{ctx.run_id or uuid4().hex}",
                                tool_whitelist=_REVIEW_TOOL_WHITELIST)


# ═══════════════════════════════════════════════════════════════════════════
# weekly steps
# ═══════════════════════════════════════════════════════════════════════════

async def write_weekly_summary(ctx: StepContext) -> StepOutput:
    """Write weekly summary to vault."""
    from trade_compass_agent.config import settings_from_config
    from trade_compass_agent.memory import MemoryVault
    from trade_compass_agent.ops.audit import JsonAuditLog

    settings = settings_from_config(ctx.config)
    vault = MemoryVault(settings.memory_dir)
    audit = JsonAuditLog(ctx.config.data_dir / "audit.jsonl")
    zone = ZoneInfo(ctx.config.scheduler.timezone)

    def report_day(stamp: datetime):
        return (stamp.astimezone(zone) if stamp.tzinfo else stamp).date()

    week_turns = [e for e in audit.events if e.event_type == "agent_turn"
                  and 0 <= (ctx.date - report_day(e.timestamp)).days < 7]
    symbols: set[str] = set()
    for event in week_turns:
        for sym in event.payload.get("symbols", []):
            symbols.add(sym)

    from trade_compass_agent.evaluation.follow_through import select_signal_audit_events

    all_signals = select_signal_audit_events(audit.events, limit=500)
    week_signals = [e for e in all_signals if 0 <= (ctx.date - report_day(e.timestamp)).days < 7]

    lines = [
        f"# Weekly Summary {ctx.date.isoformat()}", "",
        f"- audit_events: {len(audit.events)}",
        f"- daily_reviews: {len(list((vault.root / 'daily_reviews').glob('*.md')))}",
        "", "## Agent Activity This Week",
    ]
    if week_turns:
        lines.append(f"- {len(week_turns)} turns, symbols: {', '.join(sorted(symbols)[:10])}")
    else:
        lines.append("- (no agent turns this week)")
    lines.extend(["", "## Recommendations"])
    for event in week_signals[-20:]:
        lines.append(f"- {report_day(event.timestamp)} {event.summary}")
    if not week_signals:
        if all_signals:
            lines.append(f"- (no signals emitted this week; {len(all_signals)} historical signals in audit)")
        else:
            lines.append("- (none)")

    path = vault.root / "weekly_summaries" / f"{ctx.date.isoformat()}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return StepOutput(
        message=f"周度摘要: {len(week_turns)} 次对话, {len(symbols)} 只标的",
        data={"turns": len(week_turns), "symbols": sorted(symbols), "artifact": str(path)},
    )


async def agent_strategy_review(ctx: StepContext) -> StepOutput:
    """Agent operation: weekly strategy review."""
    from trade_compass_agent.runtime.review_period import TOOL, ReviewPeriod

    summary = ctx.upstream.get("weekly_summary", StepOutput.empty())
    artifacts = ctx.upstream.get("weekly_research_artifacts", StepOutput.empty())
    replay = ctx.review_replay
    period = replay.period if replay else await asyncio.to_thread(
        ReviewPeriod.read, ctx.config, ctx.date, weekly=True, include_exposure=True,
    )
    ctx.review_period = period
    ctx.report_evidence.append((TOOL, json.dumps(period.evidence, ensure_ascii=False)))
    prompt = (
        f"本周策略回顾 {ctx.date.isoformat()}：\n\n"
        f"{_reflection_section(ctx)}"
        f"{period.prompt()}"
        f"## 本周摘要\n{json.dumps(summary.data, ensure_ascii=False, indent=2)}\n\n"
        f"## 研究资产追踪\n{json.dumps(artifacts.data, ensure_ascii=False, indent=2)}\n\n"
        f"{_review_execution_section(ctx, days=7)}"
        "请深度分析：1) 本周胜率/盈亏比趋势 2) 行业暴露分析 3) 当前策略的主要风险 4) 下周策略调整建议。\n\n"
        "本期和前一期均为账本中的七个本地自然日。成交按成交日期，结算绩效按 FIFO 批次卖出日期，"
        "胜率与盈亏比以扣费后结算为准。账户累计或近期样本的绩效不可作本周绩效。"
        "本期归因对应本期活动，历史建仓可用于解释期末持仓或本期卖出。样本不足时说明结论的局限。"
    )
    return await run_agent_step(ctx, prompt + (replay.writer_context() if replay else ""), "weekly",
                                step_id=f"agent_strategy_review-{ctx.run_id or uuid4().hex}",
                                tool_whitelist=set() if replay else _REVIEW_TOOL_WHITELIST)


# ═══════════════════════════════════════════════════════════════════════════
# dreaming steps (postmarket + weekly)
# ═══════════════════════════════════════════════════════════════════════════

async def run_dreaming(ctx: StepContext) -> StepOutput:
    """Post-market Dreaming: full memory consolidation pipeline."""
    from trade_compass_agent.memory.decision_store import DecisionStore
    from trade_compass_agent.memory.dream_diary import (
        append_dream_diary,
        build_dreaming_summary,
        run_dream_diary,
        run_procedure_extraction,
    )
    from trade_compass_agent.memory.insights import generate_insights, persist_insights
    from trade_compass_agent.memory.memory_store import MemoryStore
    from trade_compass_agent.memory.observation_store import ObservationStore, validated_concepts
    from trade_compass_agent.memory.patterns import discover_patterns, persist_patterns
    from trade_compass_agent.memory.promotion import apply_promotions, count_promoted_memories, rank_promotion_candidates
    from trade_compass_agent.memory.session_summary_store import SessionSummaryStore
    from trade_compass_agent.memory.time_tree import TimeTree
    from trade_compass_agent.memory.write_gate import SemanticWriteGate
    from trade_compass_agent.memory.skill_store import SkillStore

    obs_store = ObservationStore(ctx.config.data_dir / "observations.db")
    dec_store = DecisionStore(ctx.config.data_dir)
    session_store = SessionSummaryStore(ctx.config.data_dir / "sessions.db")
    skill_store = SkillStore(ctx.config.memory_dir / "skills")
    gate = SemanticWriteGate(skill_store=skill_store)
    mem_store = MemoryStore(
        ctx.config.memory_dir,
        write_gate=gate,
        min_inject_confidence=ctx.config.memory.governance.min_inject_confidence,
    )
    time_tree = TimeTree(ctx.config.data_dir / "time_tree.db")
    today = ctx.date.isoformat()

    local_zone = ZoneInfo(ctx.config.scheduler.timezone)

    def belongs_to_today(timestamp: str) -> bool:
        if not timestamp:
            return False
        stamp = datetime.fromisoformat(timestamp)
        # Preserve legacy naive calendar dates; aware records use the job's day.
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(local_zone)
        return stamp.date().isoformat() == today

    def _llm_call(system_prompt: str, user_content: str) -> str:
        return _memory_llm_call(ctx.config, system_prompt, user_content)

    # Phase 6: seal today's time node
    obs_recent = obs_store.recent(limit=100, session_id=None)
    today_obs = [o for o in obs_recent if belongs_to_today(o.created_at)]
    sessions = session_store.recent(limit=20)
    today_sessions = [s for s in sessions if belongs_to_today(s.started_at or "")]

    day_node = time_tree.seal_day(
        date=today,
        obs_summaries=[o.summary for o in today_obs],
        session_summaries=[s.summary for s in today_sessions],
        concepts=[c for o in today_obs for c in validated_concepts(o)],
        symbols=[c for o in today_obs for c in validated_concepts(o) if len(c) == 6 and c[0] in "036"],
        obs_ids=[o.id for o in today_obs],
        session_ids=[s.session_id for s in today_sessions],
        llm_call=lambda system, content: _summary_llm_call(ctx.config, system, content),
    )
    time_tree.maybe_cascade(
        today, llm_call=lambda system, content: _summary_llm_call(ctx.config, system, content),
    )

    # Phase 2: pattern discovery
    patterns = discover_patterns(obs_store, dec_store, _llm_call, lookback_days=3,
                                memory_dir=ctx.config.memory_dir, timezone_name=ctx.config.scheduler.timezone, as_of=ctx.date)
    if patterns:
        persist_patterns(ctx.config.memory_dir, patterns, as_of=ctx.date)
        daily_ids = {oid for p in patterns for oid in p.evidence}
        if daily_ids:
            obs_store.bump_daily(list(daily_ids))

    # Phase 3: insights
    insights = generate_insights(obs_store, dec_store, patterns, memory_dir=ctx.config.memory_dir,
                                 as_of=ctx.date, timezone_name=ctx.config.scheduler.timezone)
    if insights:
        persist_insights(ctx.config.memory_dir, insights, as_of=ctx.date)
        grounded_ids = {eid for i in insights for eid in i.evidence}
        if grounded_ids:
            obs_store.bump_grounded(list(grounded_ids))

    # Phase 1: promotion scoring (after signal bumping) — four-gate pipeline
    candidates = rank_promotion_candidates(obs_store, skill_store=skill_store)
    promoted = apply_promotions(
        candidates, mem_store, obs_store,
        max_promote=5, llm_call=_llm_call, skill_store=skill_store,
        governance=ctx.config.memory.governance,
        promotion_config=ctx.config.memory.promotion,
        promoted_by_run_id=ctx.run_id or f"dreaming-{today}",
        promoted_by_job_id=ctx.job_id,
    )

    # Self-heal: if injectable KNOWLEDGE is empty and we have enough observations, bootstrap.
    # Low-trust drafts and archived rows remain on disk but should not block bootstrap.
    active_knowledge = mem_store.list_active("memory", min_confidence=ctx.config.memory.governance.min_inject_confidence)
    if not promoted and not active_knowledge and obs_store.count() >= 20:
        from trade_compass_agent.memory.promotion import BOOTSTRAP_THRESHOLD
        logger.info("[SELF-HEAL] KNOWLEDGE.md empty with %d observations — bootstrapping", obs_store.count())
        boot_candidates = rank_promotion_candidates(obs_store, bootstrap=True, limit=50, skill_store=skill_store)
        promoted = apply_promotions(
            boot_candidates, mem_store, obs_store,
            max_promote=3, threshold=BOOTSTRAP_THRESHOLD, llm_call=_llm_call, skill_store=skill_store,
            governance=ctx.config.memory.governance,
            promotion_config=ctx.config.memory.promotion,
            promoted_by_run_id=ctx.run_id or f"dreaming-bootstrap-{today}",
            promoted_by_job_id=ctx.job_id,
        )
        if promoted:
            logger.info("[SELF-HEAL] Bootstrap promoted %d entries", count_promoted_memories(promoted))

    # Phase 4: procedural extraction (Agent session)
    errors: list[str] = []
    procedures_text = ""
    strong_patterns = [p for p in patterns if p.strength >= 0.7]
    if strong_patterns:
        try:
            procedures_text = run_procedure_extraction(ctx.config, strong_patterns, run_id=ctx.run_id, run_date=ctx.date)
        except Exception as exc:
            logger.warning("Procedural extraction failed: %s", exc)
            errors.append(f"操作流程提炼未完成：{exc}")

    # Phase 5: dream diary (Agent session)
    dreaming_summary = build_dreaming_summary(day_node, patterns, promoted, insights, procedures_text, memory_dir=ctx.config.memory_dir)
    try:
        diary_entry = run_dream_diary(ctx.config, dreaming_summary, run_id=ctx.run_id, run_date=ctx.date)
        append_dream_diary(ctx.config.memory_dir, diary_entry, run_date=ctx.date)
    except Exception as exc:
        logger.warning("Dream diary generation failed: %s", exc)
        diary_entry = ""
        errors.append(f"学习日记未完成：{exc}")

    # Phase 7: semantic merge handled by curate_knowledge step (postmarket job)

    return StepOutput(
        message=f"Dreaming: {len(patterns)} patterns, {count_promoted_memories(promoted)} promoted, "
                f"{len(insights)} insights" + ("；" + "；".join(errors) if errors else ""),
        data={
            "patterns": len(patterns),
            "promoted": count_promoted_memories(promoted),
            "insights": len(insights),
            "procedures": bool(procedures_text),
            "diary": bool(diary_entry),
            **({"degraded": True, "error": "；".join(errors)} if errors else {}),
        },
    )


async def run_weekly_dreaming(ctx: StepContext) -> StepOutput:
    """Weekly deep dreaming: week seal + longer lookback + deep diary."""
    from trade_compass_agent.memory.decision_store import DecisionStore
    from trade_compass_agent.memory.dream_diary import (
        append_dream_diary,
        build_dreaming_summary,
        run_dream_diary,
        run_procedure_extraction,
    )
    from trade_compass_agent.memory.insights import generate_insights, persist_insights
    from trade_compass_agent.memory.memory_store import MemoryStore
    from trade_compass_agent.memory.observation_store import ObservationStore
    from trade_compass_agent.memory.patterns import discover_patterns, persist_patterns
    from trade_compass_agent.memory.promotion import apply_promotions, count_promoted_memories, rank_promotion_candidates
    from trade_compass_agent.memory.time_tree import TimeTree
    from trade_compass_agent.memory.write_gate import SemanticWriteGate
    from trade_compass_agent.memory.skill_store import SkillStore

    obs_store = ObservationStore(ctx.config.data_dir / "observations.db")
    dec_store = DecisionStore(ctx.config.data_dir)
    skill_store = SkillStore(ctx.config.memory_dir / "skills")
    gate = SemanticWriteGate(skill_store=skill_store)
    mem_store = MemoryStore(
        ctx.config.memory_dir,
        write_gate=gate,
        min_inject_confidence=ctx.config.memory.governance.min_inject_confidence,
    )
    time_tree = TimeTree(ctx.config.data_dir / "time_tree.db")
    today = ctx.date.isoformat()

    def _llm_call(system_prompt: str, user_content: str) -> str:
        return _memory_llm_call(ctx.config, system_prompt, user_content)

    # Seal week if not already done
    week_id = ctx.date.strftime("%G-W%V")
    existing = time_tree.get_node(week_id)
    if not existing or not existing.sealed_at:
        day_nodes = time_tree.nodes_by_level("day", sealed_only=True)
        cutoff = (ctx.date - timedelta(days=7)).isoformat()
        this_week_days = [n for n in day_nodes if cutoff < n.id <= today]
        if this_week_days:
            time_tree.seal_week(
                week_id, this_week_days,
                lambda system, content: _summary_llm_call(ctx.config, system, content),
            )

    # 7-day lookback patterns
    patterns = discover_patterns(obs_store, dec_store, _llm_call, lookback_days=7,
                                memory_dir=ctx.config.memory_dir, timezone_name=ctx.config.scheduler.timezone, as_of=ctx.date)
    if patterns:
        persist_patterns(ctx.config.memory_dir, patterns, as_of=ctx.date)
        daily_ids = {oid for p in patterns for oid in p.evidence}
        if daily_ids:
            obs_store.bump_daily(list(daily_ids))

    # Insights
    insights = generate_insights(obs_store, dec_store, patterns, memory_dir=ctx.config.memory_dir,
                                 as_of=ctx.date, timezone_name=ctx.config.scheduler.timezone)
    if insights:
        persist_insights(ctx.config.memory_dir, insights, as_of=ctx.date)
        grounded_ids = {eid for i in insights for eid in i.evidence}
        if grounded_ids:
            obs_store.bump_grounded(list(grounded_ids))

    # Promotion (after signal bumping) — four-gate pipeline
    candidates = rank_promotion_candidates(obs_store, skill_store=skill_store)
    promoted = apply_promotions(
        candidates, mem_store, obs_store,
        max_promote=5, llm_call=_llm_call, skill_store=skill_store,
        governance=ctx.config.memory.governance,
        promotion_config=ctx.config.memory.promotion,
        promoted_by_run_id=ctx.run_id or f"dreaming-{today}",
        promoted_by_job_id=ctx.job_id,
    )

    # Self-heal: bootstrap if injectable KNOWLEDGE is empty.
    active_knowledge = mem_store.list_active("memory", min_confidence=ctx.config.memory.governance.min_inject_confidence)
    if not promoted and not active_knowledge and obs_store.count() >= 20:
        from trade_compass_agent.memory.promotion import BOOTSTRAP_THRESHOLD
        logger.info("[SELF-HEAL] Weekly: KNOWLEDGE.md empty — bootstrapping")
        boot_candidates = rank_promotion_candidates(obs_store, bootstrap=True, limit=50, skill_store=skill_store)
        promoted = apply_promotions(
            boot_candidates, mem_store, obs_store,
            max_promote=3, threshold=BOOTSTRAP_THRESHOLD, llm_call=_llm_call, skill_store=skill_store,
            governance=ctx.config.memory.governance,
            promotion_config=ctx.config.memory.promotion,
            promoted_by_run_id=ctx.run_id or f"dreaming-bootstrap-{today}",
            promoted_by_job_id=ctx.job_id,
        )
        if promoted:
            logger.info("[SELF-HEAL] Bootstrap promoted %d entries", count_promoted_memories(promoted))

    # Procedural extraction
    errors: list[str] = []
    procedures_text = ""
    strong_patterns = [p for p in patterns if p.strength >= 0.7]
    if strong_patterns:
        try:
            procedures_text = run_procedure_extraction(ctx.config, strong_patterns, weekly=True, run_id=ctx.run_id, run_date=ctx.date)
        except Exception as exc:
            logger.warning("Weekly procedural extraction failed: %s", exc)
            errors.append(f"操作流程提炼未完成：{exc}")

    # Weekly dream diary
    week_node = time_tree.get_node(week_id)
    dreaming_summary = build_dreaming_summary(week_node, patterns, promoted, insights, procedures_text, memory_dir=ctx.config.memory_dir)
    diary_entry = ""
    try:
        diary_entry = run_dream_diary(ctx.config, dreaming_summary, weekly=True, run_id=ctx.run_id, run_date=ctx.date)
        append_dream_diary(ctx.config.memory_dir, diary_entry, run_date=ctx.date)
    except Exception as exc:
        logger.warning("Weekly dream diary failed: %s", exc)
        errors.append(f"学习日记未完成：{exc}")

    return StepOutput(
        message=f"Weekly Dreaming: {len(patterns)} patterns, {count_promoted_memories(promoted)} promoted, {len(insights)} insights"
                + ("；" + "；".join(errors) if errors else ""),
        data={
            "patterns": len(patterns),
            "promoted": count_promoted_memories(promoted),
            "insights": len(insights),
            "procedures": bool(procedures_text),
            "diary": bool(diary_entry),
            **({"degraded": True, "error": "；".join(errors)} if errors else {}),
        },
    )


# ═══════════════════════════════════════════════════════════════════════════
# Shared helpers
# ═══════════════════════════════════════════════════════════════════════════

def _load_portfolio_mtm(config):
    """Load paper portfolio with fresh market prices."""
    from trade_compass_agent.portfolio import JsonPaperPortfolio
    from trade_compass_agent.runtime.market_stack import MarketStack

    portfolio = JsonPaperPortfolio(
        config.data_dir / "paper_trades.jsonl",
        costs=config.trading_costs,
    )
    stack = MarketStack.from_config(config)
    return portfolio, portfolio.positions_with_market_prices(stack.provider)


def _position_pnl_pct(position) -> float:
    if position.avg_cost > 0:
        return (position.last_price / position.avg_cost - 1) * 100
    return 0.0


def _reflection_section(ctx: StepContext) -> str:
    """Format resolved reflection context for Agent prompts."""
    if not ctx.reflection_context:
        return ""
    return f"## 历史反思\n{ctx.reflection_context}\n\n"


def _load_signal_map(config) -> dict:
    return latest_signals_by_symbol(config.data_dir)


def _exit_alerts_for_position(position, signal_map: dict) -> list[str]:
    from trade_compass_agent.portfolio.lot_sizing import format_pnl_alert

    alerts: list[str] = []
    sig = signal_map.get(position.symbol)
    if sig and sig.get("stop_loss") and position.last_price <= sig["stop_loss"]:
        alerts.append(f"{position.symbol} 触发止损(当前{position.last_price}, 止损{sig['stop_loss']})")
    if position.avg_cost > 0:
        pnl_pct = (position.last_price / position.avg_cost - 1) * 100
        lot_alert = format_pnl_alert(position.symbol, position.quantity, pnl_pct)
        if lot_alert:
            alerts.append(lot_alert)
    return alerts
