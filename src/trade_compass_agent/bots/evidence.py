"""Typed evidence adapter for immutable Bot experiment and lab receipts."""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation

from trade_compass_agent.portfolio.market_rules import security_quantity_unit


def portfolio_position_count(snapshot, receipt_id):
    """Bind the cardinality to the producer's complete list for the same account scope."""
    from trade_compass_agent.domain import AccountKind
    from trade_compass_agent.runtime.bot_report_contract import Fact, observation_time

    positions = snapshot.get("positions")
    observed_at = observation_time(snapshot.get("as_of"))
    accounts = {kind.value for kind in AccountKind}
    if "filtered_account" not in snapshot or not isinstance(positions, list) or not observed_at:
        return None
    account = snapshot["filtered_account"]
    if account is not None and (not isinstance(account, str) or account not in accounts):
        return None
    scope = accounts if account is None else {account}
    identities = set()
    for row in positions:
        if not isinstance(row, dict):
            return None
        symbol, owner, quantity = row.get("symbol"), row.get("account"), row.get("quantity")
        if (not isinstance(symbol, str) or not symbol.strip() or not isinstance(owner, str) or owner not in scope
                or type(quantity) is not int or quantity <= 0):
            return None
        identities.add((owner, symbol))
    count = len(positions)
    declared = snapshot.get("position_count", count)
    if len(identities) != count or type(declared) is not int or declared != count:
        return None
    pointer = "/positions"
    fid = hashlib.sha256((receipt_id + pointer).encode()).hexdigest()[:24]
    return Fact(fid, receipt_id, pointer, "", account or "全部模拟账户", "position_count", "持仓记录数",
                str(count), "条", observed_at, "count", "本机模拟账本")


def concentration_findings(receipts):
    """Keep an account's observed valuation gap until a newer read resolves it."""
    from trade_compass_agent.runtime.bot_report_contract import Finding

    missing = {}
    for receipt in receipts:
        if receipt["tool"] != "bot_read_portfolio_snapshot":
            continue
        snapshot = json.loads(receipt["result"])
        rows = snapshot.get("concentration")
        if snapshot.get("concentration_basis") != "account_capital" or not isinstance(rows, list):
            continue
        account = snapshot.get("filtered_account")
        missing = {key: finding for key, finding in missing.items() if account and key[0] != account}
        for row in rows:
            if not isinstance(row, dict) or row.get("unavailable") is not True:
                continue
            scope = row.get("account"), row.get("symbol")
            reason = row.get("reason")
            if all(isinstance(part, str) and part for part in (*scope, reason)):
                missing[scope] = Finding("data", "valuation_unavailable", f"{scope[0]} {scope[1]}：{reason}",
                                         sources=(receipt["id"],))
    return list(missing.values())


def receipt_context(tool, data, receipt_id):
    """Typed runtime metadata, never the receipt's business-value payload."""
    from trade_compass_agent.runtime.bot_report_contract import Fact

    if tool == "bot_tool_info":
        function = data.get("function")
        if not isinstance(function, dict) or not isinstance(function.get("name"), str) or not isinstance(function.get("description"), str):
            return None
        value = {"name": function["name"], "description": function["description"]}
    elif tool == "bot_run_experiment" and data.get("experiment_id"):
        metadata = data.get("metadata", {})
        if not isinstance(metadata, dict):
            return None
        keys = {
            "source",
            "sources",
            "freshness",
            "is_sample",
            "adjusted",
            "adjustment",
            "volume_unit",
            "timeframe",
            "data_as_of",
            "retrieved_at",
            "origin_fetched_at",
            "timestamp",
            "timezone",
            "is_cached",
        }
        value = {
            "method": data.get("method"),
            "status": data.get("status"),
            "is_sample": data.get("is_sample"),
            "metadata": {k: v for k, v in metadata.items() if k in keys},
            "limitations": data.get("limitations", []),
        }
    elif tool in {"bot_read_watchlists_and_catalysts", "bot_read_signal_evaluations"}:
        value = {
            k: data.get(k)
            for k in ("as_of", "catalyst_calendar_available", "catalyst_source_as_of", "coverage_note", "evaluation_note")
            if data.get(k) is not None
        }
    else:
        return None
    fid = hashlib.sha256((receipt_id + ":runtime-metadata").encode()).hexdigest()[:24]
    return Fact(
        fid,
        receipt_id,
        "/runtime_metadata",
        "本次运行",
        "",
        "runtime_metadata",
        "运行元数据",
        json.dumps(value, ensure_ascii=False, sort_keys=True),
        "",
        None,
        "runtime_metadata",
        "本次运行记录",
    )


def lab_facts(tool: str, data: dict, receipt_id: str):
    """Extract typed facts from isolated bot_lab sandbox receipts."""
    from trade_compass_agent.runtime.bot_report_contract import Fact

    result = []
    labs = data.get("labs") if isinstance(data.get("labs"), list) else ([data] if data.get("lab_id") else [])
    for idx, lab in enumerate(labs):
        if not isinstance(lab, dict) or not lab.get("lab_id"):
            continue
        lab_id = str(lab["lab_id"])
        lab_name = str(lab.get("name") or lab.get("lab_name") or f"实验仓-{lab_id[:8]}")
        account_tag = f"bot_lab:{lab_name}"
        prefix = f"/labs/{idx}" if "labs" in data else ""
        stamp = lab.get("as_of") or lab.get("timestamp") or lab.get("created_at")

        def add_lab_fact(pointer, subject, metric, label, value, unit, kind, entity="", decimals=None, trade=None):
            if value is None:
                return
            if kind == "identity":
                val_str = str(value)
            else:
                try:
                    num = Decimal(str(value))
                    if not num.is_finite():
                        return
                    val_str = str(num)
                except (InvalidOperation, TypeError, ValueError):
                    return
            fid = hashlib.sha256(f"{receipt_id}:{prefix}{pointer}".encode()).hexdigest()[:24]
            scope = {"lab_id": lab_id, "isolated_experimental_lab": True}
            if trade is not None:
                scope["trade_id"] = trade["trade_id"]
            result.append(
                Fact(
                    fid,
                    receipt_id,
                    f"{prefix}{pointer}",
                    subject,
                    account_tag,
                    metric,
                    label,
                    val_str,
                    unit,
                    trade["timestamp"] if trade is not None else stamp,
                    kind,
                    "Bot独立实验模拟仓",
                    entity,
                    "",
                    json.dumps(scope, ensure_ascii=False),
                    display_decimals=decimals,
                )
            )

        def add_execution(pointer, fill, *, historical=False):
            sym = str(fill.get("symbol") or "")
            unit = security_quantity_unit(sym)
            side = {"buy": "买入", "sell": "卖出"}.get(str(fill.get("side")))
            fields = (
                ("trade_id", "实验仓成交编号", fill.get("trade_id"), "", "identity"),
                ("side", "实验仓成交方向", side, "", "identity"),
                ("quantity", "实验仓成交数量", fill.get("quantity"), unit, "shares"),
                ("price", "实验仓成交价", fill.get("price"), f"元/{unit}", "price"),
            )
            for metric, label, value, quantity_unit, kind in fields:
                add_lab_fact(f"{pointer}/{metric}", sym, metric, label, value, quantity_unit, kind,
                             entity=sym, trade=fill if historical else None)

        if tool in {"bot_create_lab", "bot_read_lab"}:
            if tool == "bot_read_lab" or lab.get("status") == "created":
                add_lab_fact("/lab_id", lab_name, "lab_id", "实验仓编号", lab_id, "", "identity")
            add_lab_fact("/initial_capital", lab_name, "initial_capital", "实验仓初始资金", lab.get("initial_capital"), "元", "amount")
            add_lab_fact("/available_cash", lab_name, "available_cash", "实验仓可用现金", lab.get("available_cash"), "元", "amount")
            if lab.get("valuation_is_fresh") is True:
                add_lab_fact("/market_value", lab_name, "market_value", "实验仓持仓市值", lab.get("market_value"), "元", "amount")
                add_lab_fact("/total_equity", lab_name, "total_equity", "实验仓总资产", lab.get("total_equity"), "元", "amount")
                add_lab_fact("/total_return_pct", lab_name, "total_return_pct", "实验仓累计收益率", lab.get("total_return_pct"), "%", "percentage", decimals=2)
            add_lab_fact("/trade_count", lab_name, "trade_count", "实验仓成交笔数", lab.get("trade_count"), "笔", "count")
            for p_idx, pos in enumerate(lab.get("positions") or []):
                if not isinstance(pos, dict) or not pos.get("symbol"):
                    continue
                sym = str(pos["symbol"])
                unit = security_quantity_unit(sym)
                price_unit = f"元/{unit}"
                quantity_label = "实验仓持仓份额" if unit == "份" else "实验仓持仓股数"
                add_lab_fact(f"/positions/{p_idx}/quantity", sym, "quantity", quantity_label, pos.get("quantity"), unit, "shares", entity=sym)
                add_lab_fact(f"/positions/{p_idx}/avg_cost", sym, "avg_cost", "实验仓持仓均价", pos.get("avg_cost"), price_unit, "cost", entity=sym)
                if pos.get("price_is_fresh") is True:
                    add_lab_fact(f"/positions/{p_idx}/last_price", sym, "last_price", "实验仓最新价", pos.get("last_price"), price_unit, "price", entity=sym)
                    add_lab_fact(f"/positions/{p_idx}/market_value", sym, "market_value", "实验仓标的市值", pos.get("market_value"), "元", "amount", entity=sym)
            if tool == "bot_read_lab":
                for trade_idx, trade in enumerate(lab.get("recent_trades") or []):
                    if isinstance(trade, dict) and all(trade.get(field) for field in ("trade_id", "symbol", "timestamp")):
                        add_execution(f"/recent_trades/{trade_idx}", trade, historical=True)
                for index, trade_id in enumerate(lab.get("unconfirmed_trade_ids") or []):
                    if isinstance(trade_id, str) and trade_id:
                        add_lab_fact(f"/unconfirmed_trade_ids/{index}", lab_name, "lab_trade_unconfirmed",
                                     "未能从原实验仓流水核实的成交编号", trade_id, "", "identity")
        elif tool == "bot_trade_lab" and lab.get("status") == "executed":
            sym = str(lab.get("symbol") or "")
            add_lab_fact("/lab_id", lab_name, "lab_id", "实验仓编号", lab_id, "", "identity")
            add_execution("", lab)
            add_lab_fact("/fee", sym, "fee", "实验仓交易费用", lab.get("fee"), "元", "amount", entity=sym)
            add_lab_fact("/available_cash_after", lab_name, "available_cash", "实验仓成交后可用现金", lab.get("available_cash_after"), "元", "amount")
    return result


def work_event_facts(data: dict, receipt_id: str):
    from trade_compass_agent.data.providers import infer_instrument_kind, is_index_symbol, is_lof_symbol
    from trade_compass_agent.domain import InstrumentKind
    from trade_compass_agent.runtime.bot_report_contract import Fact, observation_time

    facts = []
    for index, event in enumerate(data.get("events") or ()):
        if not isinstance(event, dict) or not isinstance(event.get("symbol"), str):
            continue
        symbol = event["symbol"]
        if len(symbol) != 6 or not symbol.isascii() or not symbol.isdigit():
            continue
        if event.get("kind") == "price_observation":
            value = str(event.get("price"))
            stamp = observation_time(event.get("price_as_of"))
            try:
                price = Decimal(value)
            except InvalidOperation:
                continue
            if not stamp or not price.is_finite() or price <= 0:
                continue
            fund = infer_instrument_kind(symbol) == InstrumentKind.ETF or is_lof_symbol(symbol)
            unit = "点" if is_index_symbol(symbol) else "元/份" if fund else "元/股"
            metric, label, kind = "observed_price", "价格命中时的分钟行情", "price"
        elif event.get("kind") == "announcement":
            stamp = observation_time(event.get("published_on"))
            value = stamp
            if not stamp or not event.get("source_id"):
                continue
            metric, label, unit, kind = "disclosure_date", "公告披露日期", "", "identity"
        else:
            continue
        pointer = f"/events/{index}"
        fid = hashlib.sha256((receipt_id + pointer).encode()).hexdigest()[:24]
        scope = json.dumps({key: event[key] for key in ("event_id", "source_id") if key in event})
        facts.append(Fact(fid, receipt_id, pointer, symbol, "", metric, label, value,
                          unit, stamp, kind, event.get("source") or "公告观察", symbol, scope=scope))
    return facts


def announcement_listing_origins(fact, catalog) -> set[str]:
    """Relate an opened announcement to the work receipt that listed it."""
    if fact.kind != "quotation":
        return set()
    receipt = next((row for row in catalog.receipts if row["id"] == fact.receipt_id), None)
    if receipt is None or receipt["tool"] != "bot_read_source":
        return set()
    source = json.loads(receipt["result"])
    source_id = json.loads(fact.scope or "{}").get("bot_source_id")
    if not source_id or source.get("authority") != "evidence" or source.get("collection") != "announcements":
        return set()
    try:
        notice = json.loads(fact.value)
    except ValueError:
        return set()
    if not isinstance(notice, dict) or not source.get("logical_id") or notice.get("article_id") != source["logical_id"]:
        return set()
    listing_receipts = {row["id"] for row in catalog.receipts if row["tool"] == "bot_read_work_events"}
    return {
        listing.receipt_id for listing in catalog.facts.values()
        if listing.receipt_id in listing_receipts and listing.metric == "disclosure_date"
        and listing.entity == notice.get("symbol") and listing.value == notice.get("published_on")
        and json.loads(listing.scope or "{}").get("source_id") == source_id
    }


def scoped_signal_and_watchlist_facts(tool: str, data: dict, receipt_id: str):
    """Extract typed counts and watchlist identities from scoped read-only tools."""
    from trade_compass_agent.runtime.bot_report_contract import Fact, observation_time

    result = []
    as_of = data.get("as_of")

    def add_fact(pointer, subject, metric, label, value, unit, kind, entity="", *,
                 observed_at=as_of, source=tool, scope="", decimals=None):
        if value is None:
            return
        fid = hashlib.sha256(f"{receipt_id}:{pointer}".encode()).hexdigest()[:24]
        result.append(Fact(fid, receipt_id, pointer, subject, "", metric, label, str(value), unit, observed_at, kind,
                           source, entity, scope=scope, display_decimals=decimals))

    if tool == "bot_read_signal_evaluations":
        add_fact("/total_tracked", "信号跟踪台账", "total_tracked", "跟踪信号总数", data.get("total_tracked"), "条", "count")
        add_fact("/matured_closed_count", "信号跟踪台账", "matured_closed_count", "已结算信号数", data.get("matured_closed_count"), "条", "count")
        add_fact("/pending_unmatured_count", "信号跟踪台账", "pending_unmatured_count", "未到期或未平仓信号数", data.get("pending_unmatured_count"), "条", "count")
        add_fact("/matured_wins", "信号跟踪台账", "matured_wins", "已结算盈利信号数", data.get("matured_wins"), "条", "count")
        add_fact("/matured_losses", "信号跟踪台账", "matured_losses", "已结算亏损信号数", data.get("matured_losses"), "条", "count")
        for idx, row in enumerate(data.get("follow_through") or []):
            if not isinstance(row, dict) or not all(row.get(k) for k in ("audit_id", "symbol", "entry_date")):
                continue
            horizons = row.get("horizons")
            if not isinstance(horizons, dict):
                continue
            symbol = row["symbol"]
            prefix = f"/follow_through/{idx}"
            scope = {k: row[k] for k in ("audit_id", "event_type", "signal_date", "entry_date", "adjusted") if k in row}
            if row.get("source"):
                add_fact(f"{prefix}/entry_close", symbol, "signal_entry_close", "信号基准日收盘价",
                         row.get("entry_close"), "元", "price", symbol, observed_at=row["entry_date"],
                         source=row["source"], scope=json.dumps(scope))
            for days, horizon in horizons.items():
                if days not in ("1", "3", "5") or not isinstance(horizon, dict):
                    continue
                due, change = horizon.get("due_date"), horizon.get("price_return")
                if not due:
                    continue
                label = f"第 {days} 个交易日"
                path = f"{prefix}/horizons/{days}"
                span = json.dumps({**scope, "horizon": int(days)})
                state = horizon.get("state")
                if status := {"awaiting_close": "尚未到期核对", "missing_close": "缺少可比较的有效收盘价"}.get(state):
                    add_fact(f"{path}/state", symbol, "signal_price_coverage", f"{label}核对状态", status, "", "status",
                             symbol, observed_at=due, source="本机信号复盘", scope=span)
                    continue
                if state != "available" or not row.get("source") or type(change) not in (int, float):
                    continue
                metadata = dict(observed_at=due, source=row["source"], scope=span)
                add_fact(f"{path}/price_return", symbol, "signal_price_return", f"{label}标的涨跌幅",
                         Decimal(str(change)) * 100, "%", "percentage", symbol, decimals=2, **metadata)
                add_fact(f"{path}/measured_close", symbol, "signal_measured_close", f"{label}收盘价",
                         horizon.get("measured_close"), "元", "price", symbol, **metadata)
                direction = row.get(f"return_{days}d")
                if type(direction) in (int, float) and direction != change:
                    add_fact(f"{prefix}/return_{days}d", symbol, "signal_directional_return", f"{label}按信号方向计分的收益",
                             Decimal(str(direction)) * 100, "%", "percentage", symbol, decimals=2, **metadata)
    elif tool == "bot_read_watchlists_and_catalysts":
        wl = data.get("watchlists") or {}
        for group_key, group_label in (("stocks", "自选股票"), ("etfs", "自选ETF"), ("mid_term", "中长线观察")):
            items = wl.get(group_key) or []
            add_fact(f"/watchlists/{group_key}/count", group_label, f"{group_key}_count", f"{group_label}数量",
                     len(items), "只", "count", source="自选设置")
            for idx, sym in enumerate(items):
                add_fact(f"/watchlists/{group_key}/{idx}", sym, "symbol", f"{group_label}代码", sym, "", "identity",
                         entity=str(sym), source="自选设置")
        if data.get("catalyst_calendar_available") is False:
            add_fact("/catalyst_calendar_available", "本地催化日历", "catalyst_calendar_coverage", "查询状态",
                     "暂无可查的催化日历", "", "status", source="本地催化日历")
        for idx, cat in enumerate(data.get("catalysts") or []):
            if isinstance(cat, dict) and cat.get("summary"):
                sym = str(cat.get("symbol") or "市场催化")
                scope = {
                    "calendar_as_of": data.get("catalyst_source_as_of"),
                    "event_id": cat.get("event_id"),
                    "source_refs": cat.get("source_refs") or [],
                }
                add_fact(f"/catalysts/{idx}/summary", sym, "summary", "催化日历事项", cat["summary"], "", "quotation",
                         entity=sym, observed_at=observation_time(cat.get("event_date")),
                         source="本地催化日历", scope=json.dumps(scope, ensure_ascii=False))
    return result


def experiment_facts(data, receipt_id):
    from trade_compass_agent.runtime.bot_report_contract import Fact

    parameters = data.get("parameters", {})
    symbol = parameters.get("symbol")
    if not symbol or not data.get("experiment_id"):
        return []
    method = data.get("method")
    sample = data.get("is_sample") is True
    subject = f"{symbol} · {'示例数据' if sample else '历史数据'} · {'事件统计' if method == 'event_statistics' else '策略回放'}"
    coverage = data.get("coverage", {})
    if method == "trend_breakout":
        result_data = data.get("result", {}).get("result", {})
        coverage = {"first_bar": result_data.get("start_date"), "last_bar": result_data.get("end_date")}
    period = f"{coverage['first_bar']} 至 {coverage['last_bar']}" if coverage.get("first_bar") and coverage.get("last_bar") else None
    result = []

    def add(pointer, label, value, unit="", kind="quotation", multiplier=1):
        if value is None:
            return
        if kind not in {"quotation", "identity"}:
            try:
                number = Decimal(str(value)) * multiplier
                if not number.is_finite():
                    return
                value = str(number)
            except (InvalidOperation, TypeError, ValueError):
                return
        fact_id = hashlib.sha256(f"{receipt_id}:{pointer}".encode()).hexdigest()[:24]
        scope = json.dumps(
            {
                "experiment_id": data["experiment_id"],
                "claim_id": data.get("claim_id"),
                "source_id": data.get("source_id"),
                "is_sample": sample,
                "dataset_sha256": data.get("dataset_sha256"),
                "scale": multiplier,
            },
            ensure_ascii=False,
        )
        result.append(
            Fact(
                fact_id,
                receipt_id,
                pointer,
                subject,
                "",
                pointer,
                label,
                str(value),
                unit,
                period,
                kind,
                "受控历史验证" + ("（示例数据，不能支持投资结论）" if sample else ""),
                symbol,
                "1d",
                scope,
                display_decimals=2 if kind == "percentage" else None,
            )
        )

    add("/method", "验证方法", method)
    for key, label in [
        ("symbol", "计算标的"),
        ("condition", "计算触发条件"),
        ("start_date", "请求起始日期"),
        ("end_date", "请求结束日期"),
    ]:
        if parameters.get(key) is not None:
            add("/parameters/" + key, label, parameters[key], kind="identity")
    keys = ("window", "ratio", "horizon", "limit") if method == "event_statistics" else ("limit",)
    for key in keys:
        if parameters.get(key) is not None:
            unit = {"window": "个交易日", "horizon": "个交易日", "ratio": "倍", "limit": "根"}[key]
            add("/parameters/" + key, "计算参数 " + key, parameters[key], unit, "parameter")
    add("/is_sample", "数据性质", "示例数据，不能支持投资结论" if sample else "历史数据，仍需检查研究局限")
    if data.get("coverage"):
        add("/coverage/bar_count", "实际日线数量", coverage.get("bar_count"), "根", "count")
    if method == "event_statistics":
        for group, prefix in [("events", "事件"), ("baseline", "同区间基准")]:
            values = data.get(group, {})
            add(f"/{group}/count", prefix + "样本数", values.get("count"), "个", "count")
            for key, label in [
                ("mean_return", "平均毛收益"),
                ("median_return", "中位毛收益"),
                ("positive_fraction", "上涨比例"),
                ("p10", "毛收益第10百分位"),
                ("p90", "毛收益第90百分位"),
            ]:
                add(f"/{group}/{key}", prefix + label, values.get(key), "%", "percentage", 100)
    elif method == "trend_breakout":
        values = data.get("result", {}).get("result", {})
        for key, label in [("total_return_pct", "含费用回放收益率"), ("max_drawdown_pct", "最大回撤")]:
            add(f"/result/result/{key}", label, values.get(key), "%", "percentage")
        add("/result/result/win_rate", "已平仓胜率", values.get("win_rate"), "%", "percentage", 100)
        add("/result/result/total_trades", "已平仓交易数", values.get("total_trades"), "笔", "count")
    for index, limitation in enumerate(data.get("limitations", [])):
        add(f"/limitations/{index}", "验证局限", limitation)
    return result
