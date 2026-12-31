"""Private, read-only comparisons. Input is the already frozen public universe."""
from collections import Counter
from dataclasses import replace
from datetime import date
from hashlib import file_digest
from statistics import median
from math import isfinite

from trade_compass_agent.evaluation.discovery_outlook import Panel
from trade_compass_agent.evaluation.discovery_ranking import earnings_hurdles
from trade_compass_agent.evaluation.discovery_shadow import ZONE, _numeric


def account_version(root):
    hashes = []
    for name in ("accounts.json", "paper_trades.jsonl"):
        with (root/name).open("rb") as f:
            hashes.append(file_digest(f, "sha256").digest())
    return hashes


def account_positions(root, account_id, day):
    """Scope before sorting. Normalize timestamps only on the private in-memory view."""
    from trade_compass_agent.portfolio.accounts import AccountStore
    from trade_compass_agent.portfolio.simulator import JsonPaperPortfolio, PaperPortfolio

    try:
        accounts = AccountStore(root/"accounts.json", initialize=False).list()
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise ValueError("无法核对账户记录。") from None
    match = [a for a in accounts if a.id == account_id]
    if len(match) != 1 or sum(a.kind == match[0].kind for a in accounts) != 1:
        raise ValueError("账户归属不明确。")
    try:
        source = JsonPaperPortfolio(root/"paper_trades.jsonl")
        scoped = PaperPortfolio(source.costs)
        for trade in source.trades:
            if trade.account != match[0].kind:
                continue
            stamp = trade.timestamp
            local = stamp.astimezone(ZONE) if stamp.tzinfo else stamp.replace(tzinfo=ZONE)
            scoped.trades.append(replace(trade, timestamp=local))
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise ValueError("无法核对模拟成交账本。") from None
    if any(t.timestamp.date() > day for t in scoped.trades):
        raise ValueError("持仓晚于行情截面，不可用于回放。")
    # A truncated sell history would otherwise be silently reported as an empty account.
    remaining = Counter()
    for trade in sorted(scoped.trades, key=lambda t: t.timestamp):
        if (trade.side not in ("buy", "sell") or trade.quantity <= 0
                or not _numeric(trade.price) or trade.price <= 0):
            raise ValueError("模拟成交账本存在无效记录。")
        remaining[trade.symbol] += trade.quantity if trade.side == "buy" else -trade.quantity
        if remaining[trade.symbol] < 0:
            raise ValueError("模拟成交账本无法还原持仓。")
    return scoped.positions()


def _pricing(held, other, pool, market, positions):
    pe, alternative = pool[held][2], pool[other][2]
    peers = [values[2] for code, values in pool.items() if code not in (held, other)
             and _numeric(values[2]) and values[2] > 0]
    row = dict(other_peers=len(peers), peer_already_held=other in positions)
    if not all(_numeric(x) and x > 0 for x in (pe, alternative)):
        return dict(row, gap="nonpositive_or_missing_pe")
    if len(peers) < 5:
        return dict(row, gap="thin_peer_sample")
    common = median(peers)

    def required(code, multiple):
        case = earnings_hurdles(multiple, common)["peer"]
        return dict(close=market[code]["CLOSE_PRICE"], pe=multiple,
                    flat_pct=case["flat_pct"], plus_ten_pct=case["plus_ten_pct"])

    a, b = required(held, pe), required(other, alternative)
    return dict(row, exit_pe=common, held=a, peer=b,
                flat_diff_pp=round(b["flat_pct"]-a["flat_pct"], 4),
                plus_ten_diff_pp=round(b["plus_ten_pct"]-a["plus_ten_pct"], 4))


def _outlooks(current, covered):
    raw = current.get("release_survey", {}).get("pending")
    if raw is None:
        return dict(status="not_captured", rows={})
    panel = Panel.model_validate(raw)
    if panel.day != date.fromisoformat(current["day"]) or str(panel.period) != current["period"]:
        raise ValueError("持仓比较的预告与行情日期不一致。")
    rows = {}
    for code in sorted(covered.keys() & panel.rows.keys()):
        signal = panel.rows[code]
        if signal.board != covered[code]:
            raise ValueError("持仓比较的预告与行业不一致。")
        rows[code] = signal.model_dump(mode="json")
    return dict(status=panel.status, cause=panel.cause, rows=rows)


def project(before, current, positions, universe):
    """Give both issuers the same exit assumption. It does not establish a shared economic driver."""
    covered = {k: row["board"] for held, row in positions.items() for k in (held, *row["peers"])}
    for code in covered:
        for data in (before, current):
            q = data["market"][code]
            if q.get("SECUCODE") != code or (q.get("TRADE_DATE") or "")[:10] != data["day"]:
                raise ValueError("持仓比较的报价与证券或日期不一致。")
        report = current["finance"].get(code)
        if report and (report.get("SECUCODE") != code or (report.get("REPORTDATE") or "")[:10] != current["period"]):
            raise ValueError("持仓比较的财报与证券或日期不一致。")
    for held, row in positions.items():
        pool = universe[row["board"]]
        row["hurdles"] = {k: _pricing(held, k, pool, current["market"], positions) for k in row["peers"]}
    return dict(outlooks=_outlooks(current, covered), pricing_basis=dict(
        horizon_months=12, exit_pe="other_positive_pe_median", minimum_other_peers=5,
        assumptions="假设股本不变，双方期末市盈率均为剔除双方后同行正市盈率的中位数，不计分红和费用。",
        meaning="股价持平或上涨 10% 所需的每股盈利增速，差额为同行减持仓，单位为百分点。仅作情景比较。"))


def _parity(hurdle):
    """At a common positive exit multiple, compare EPS growth factors, never forecast them."""
    if gap := hurdle.get("gap"):
        return dict(status="unavailable", gap=gap)
    held, peer = hurdle["held"]["pe"], hurdle["peer"]["pe"]
    ratio = peer / held
    if not _numeric(ratio) or ratio <= 0:
        return dict(status="unavailable", gap="invalid_ratio")
    return dict(status="conditional", required_factor_ratio=ratio,
                equal_growth_edge="peer" if peer < held else "held" if held < peer else "equal")


def _industry_scenarios(pool, code):
    if code not in pool:
        return dict(status="unavailable", gap="missing_quote_pair")
    pe = pool[code][2]
    if not _numeric(pe) or pe <= 0:
        return dict(status="unavailable", gap="nonpositive_or_missing_pe")
    others = [v[2] for k, v in pool.items() if k != code and _numeric(v[2]) and v[2] > 0]
    scenarios = earnings_hurdles(pe, median(others) if len(others) >= 5 else pe)
    if len(others) < 5:
        scenarios.pop("peer")
    return dict(status="conditional", pe=pe, other_peers=len(others), scenarios=scenarios,
                industry_gap="thin_peer_sample" if len(others) < 5 else None)


def _relative_hurdles(held, peer):
    """Break-even EPS factor ratio for each pair of independent exit multiples."""
    if any(side["status"] != "conditional" for side in (held, peer)):
        return dict(status="unavailable", scenarios=[])
    rows = []
    for left, a in held["scenarios"].items():
        for right, b in peer["scenarios"].items():
            ratio = (a["exit_pe"] / held["pe"]) * (peer["pe"] / b["exit_pe"])
            if not isfinite(ratio) or ratio <= 0:
                return dict(status="unavailable", scenarios=[])
            spread = 100 * (b["exit_pe"] / peer["pe"] - a["exit_pe"] / held["pe"])
            if not isfinite(spread):
                return dict(status="unavailable", scenarios=[])
            rows.append(dict(held_exit=left, peer_exit=right, required_factor_ratio=ratio,
                             flat_eps_spread_pp=spread))
    return dict(status="conditional", scenarios=rows)


def _net_hurdle(pricing, cost_bps):
    """Cost is a one-off reduction in the principal reinvested, not a return forecast."""
    if cost_bps is None:
        return dict(status="unknown_cost")
    if pricing["status"] != "conditional":
        return dict(status="unavailable", cost_bps=cost_bps)
    retained = (10000 - cost_bps) / 10000
    rows = []
    for case in pricing.get("scenarios", [pricing]):
        ratio = case["required_factor_ratio"] / retained
        if not _numeric(ratio) or ratio <= 0:
            return dict(status="unavailable", cost_bps=cost_bps)
        rows.append(dict(held_exit=case.get("held_exit", "common"), peer_exit=case.get("peer_exit", "common"),
                         required_factor_ratio=ratio,
                         equal_growth_edge="peer" if ratio < 1 else "held" if ratio > 1 else "equal"))
    return dict(status="conditional", cost_bps=cost_bps, scenarios=rows)


def _stress(net, bounds):
    if net["status"] != "conditional":
        return dict(status=net["status"])
    ratios = [r["required_factor_ratio"] for r in net["scenarios"]]
    low, high = min(ratios), max(ratios)
    result = dict(min_hurdle=low, max_hurdle=high, status="unknown_growth")
    if bounds is not None:
        floor, ceiling = bounds
        edge = "peer" if floor > high else "held" if ceiling < low else "sensitive"
        result.update(status="conditional", growth_range=list(bounds), scenario_edge=edge)
    return result


def _research_stress(held, peer, cost_bps, gaps):
    """Independent 12-month EPS assumptions, with each exit multiple stressed separately."""
    inputs = []
    for side in (held, peer):
        growth = side.get("growth_assumption_pct")
        if not _numeric(growth) or not -100 < growth <= 1000:
            return dict(status="missing_assumption")
        inputs.append(1 + growth / 100)
    left, right = inputs
    rows = []
    for h in (1, .8):
        for p in (1, .8):
            a, b = left * h, right * p
            row = dict(held_multiple=h, peer_multiple=p, gross_spread_pp=100 * (b - a),
                       break_even_cost_bps=10000 * (1 - a / b))
            if cost_bps is not None:
                row["net_spread_pp"] = 100 * (b * ((10000 - cost_bps) / 10000) - a)
            rows.append(row)
    result = dict(status="unknown_cost", horizon_months=12, scenarios=rows,
                  held_growth_pct=held["growth_assumption_pct"], peer_growth_pct=peer["growth_assumption_pct"])
    if cost_bps is not None:
        spreads = [row["net_spread_pp"] for row in rows]
        result.update(status="conditional", cost_bps=cost_bps, worst_net_pp=min(spreads), best_net_pp=max(spreads))
        result["decision"] = ("blocked" if gaps else "review_peer" if min(spreads) > 1e-10
                              else "held_in_scenarios" if max(spreads) < -1e-10 else "sensitive")
    return result


def compare_drivers(context, matches, notes, universe, *, cost_bps=None, growth_range=None):
    """Only join independently researched, same-day public evidence after the account is scoped."""
    if notes is None:
        return dict(status="unverified", hypotheses={}, comparisons={})
    positions = context["positions"]
    hypotheses = {ref: dict(row, study_id=matches[row["subject"]]["study_id"]) for ref, row in notes.items()
                  if row["subject"] in matches}
    comparisons = {}
    for ref, note in hypotheses.items():
        for link in note["links"]:
            if link["ref"] in notes and notes[link["ref"]]["subject"] not in positions and note["subject"] not in positions:
                continue
            other = hypotheses.get(link["ref"])
            if other is None:
                raise ValueError("同行依据与当日公开研究不一致。")
            for left, right in [(ref, link["ref"]), (link["ref"], ref)]:
                held, peer = hypotheses[left]["subject"], hypotheses[right]["subject"]
                if held not in positions:
                    continue
                position = positions[held]
                board = hypotheses[right]["board"]
                cross = position["board"] != board
                if position["board"] != hypotheses[left]["board"] or (not cross and peer not in position["hurdles"]):
                    raise ValueError("经营假设与持仓的行业范围不一致。")
                pair = comparisons.setdefault(held, {}).setdefault(peer, dict(hypotheses=[]))
                pair["hypotheses"].append(dict(held=left, peer=right, relation=link["relation"],
                                                common=link["common"], difference=link["difference"]))
                if link.get("variable_unverified"):
                    pair["hypotheses"][-1]["variable_unverified"] = True
                if cross:
                    pair["parity"] = dict(status="unavailable", gap="different_industries")
                    pair["independent"] = dict(
                        held=_industry_scenarios(universe.get(position["board"], {}), held),
                        peer=_industry_scenarios(universe.get(board, {}), peer),
                        peer_already_held=peer in positions, advantage="unverified")
                    sides = pair["independent"]
                    sides["break_even"] = _relative_hurdles(sides["held"], sides["peer"])
                else:
                    pair["parity"] = _parity(position["hurdles"][peer])
    for held, peers in comparisons.items():
        for peer, pair in peers.items():
            directions = set()
            for edge in pair["hypotheses"]:
                relation = edge["relation"]
                if relation == "aligned":
                    relation = "joint_" + hypotheses[edge["held"]]["effect"]
                directions.add(relation)
            if matches[held]["conflict"] or matches[peer]["conflict"] or "uncertain" in directions:
                pair["transmission"] = "unverified"
            else:
                pair["transmission"] = next(iter(directions)) if len(directions) == 1 else "mixed"
            pricing = pair["independent"]["break_even"] if "independent" in pair else pair["parity"]
            gaps = []
            if pair["transmission"] != "joint_benefit":
                gaps.append("joint_benefit")
            if pricing["status"] != "conditional":
                gaps.append("valuation")
            if peer in positions:
                gaps.append("already_held")
            if any(matches[code]["verdict"] == "risk" for code in (held, peer)):
                gaps.append("risk_review")
            net = _net_hurdle(pricing, cost_bps)
            if net["status"] == "unavailable" and not gaps:
                gaps.append("net_valuation")
            stress = _stress(net, growth_range)
            edge = stress.get("scenario_edge")
            decision = "blocked" if gaps else {
                "peer": "review_peer", "held": "held_in_scenarios", "sensitive": "sensitive"
            }.get(edge, "insufficient")
            research = _research_stress(matches[held], matches[peer], cost_bps, gaps)
            pair["relative_review"] = dict(net_hurdle=net, stress=stress, scenario_decision=decision,
                research_stress=research,
                status="blocked" if gaps else "conditional", blockers=gaps,
                unresolved=["comparable_growth", "downside", "liquidity"] + (
                    ["switching_cost"] if cost_bps is None else []),
                advantage="unverified", invalidate={code: matches[code]["invalidate"] for code in (held, peer)})
    result = dict(status="observed" if comparisons else "no_link", hypotheses=hypotheses, comparisons=comparisons)
    if comparisons:
        result["basis"] = ("经营方向为公告支持的待验证假设。研究压力测试使用两端未来12个月每股盈利增长假设，分别按各自倍数不变或收缩两成计算候选减持仓的价格回报差。负持平成本表示零费用下仍落后。跨行业分别按各自倍数不变、收缩两成及各自同行中位数测算，不能直接推断优劣。"
                           "跨行业情景中的比值为价格回报持平所需的候选与持仓盈利增长因子之比。"
                           "跨行业回报差假定双方每股盈利不变，以候选减持仓计算百分点，未扣费用。"
                           "仅同行按共同退出市盈率，双方期末每股盈利均为正时，"
                           "同行与持仓的每股盈利增长因子之比达到两者当前市盈率之比，价格回报才相同。"
                           "增长因子为期末每股盈利除以当前滚动每股盈利。等增速情景只比较价格回报，"
                           "不代表实际上涨空间、风险或账户适合度。")
    return result


def public_scope(root, account, bot, state, packet):
    """An explicit process-local grant may expose industry names, never position membership."""
    from trade_compass_agent.bots.discovery import portfolio_context
    from trade_compass_agent.evaluation.discovery_market import frozen_closes

    if not bot["spec"]["capabilities"]["portfolio_readonly"]:
        raise PermissionError("未授权读取模拟账户。")
    before, current = frozen_closes(root / "discovery" / bot["id"], packet["market"], packet["day"], state)
    view = portfolio_context(root, account, before, current, state)
    return sorted({row["board"] for row in view["positions"].values() if row["peers"]})


def coverage(local):
    """Local research coverage only. No account identifiers or inference of relative returns."""
    if "native_comparisons" in local:
        pairs = local["native_comparisons"]
        return dict(day=local["day"], unmatched=len(local["unmatched"]), positions=len(local["positions"]),
                    researched=len({p["benchmark"] for p in pairs}), linked=len(pairs), advantage="unverified")
    evidence = local.get("operating_comparison", {})
    pairs = evidence.get("comparisons", {})
    studies = local["public_studies"]
    return dict(day=local["day"], unmatched=len(local["unmatched"]),
                evidence=evidence.get("status", "unverified"),
                positions=len(local["positions"]),
                researched=sum(code in studies for code in local["positions"]),
                linked=sum(len(peers) for peers in pairs.values()),
                joint_benefit=sum(pair["transmission"] == "joint_benefit"
                                  for peers in pairs.values() for pair in peers.values()),
                advantage="unverified")


def _leads(notes, wanted, pools, current, reviewed):
    """Only pre-cutoff disclosures from the frozen universe. A title is a lead, never proof."""
    from trade_compass_agent.evaluation.discovery_shadow import _visible

    _, titles = _visible(current)
    leads = {}
    for ref, note in notes.items():
        if note["subject"] not in wanted:
            continue
        aliases = note.get("search_aliases", [])
        terms = (note.get("search_terms") or [note["factor"]]) + aliases
        hits = {}
        for board, pool in pools.items():
            for code in pool:
                if code in reviewed or code in wanted:
                    continue
                for article, title, _ in titles.get(code[:6], ()):
                    if matched := [term for term in terms if term in "".join(title.split())]:
                        row = hits.setdefault(code, dict(board=board, notices={}))
                        row["notices"][article] = matched
        leads[ref] = dict(terms=terms, aliases=aliases, measure=note.get("measure"),
                          factor=note["factor"], move=note["move"], effect=note["effect"],
                          channel=note["channel"], falsifier=note["falsifier"], candidates=hits)
    return leads


def _body_leads(state, day, leads, pools, excluded):
    """Search only previously sealed public PDFs from this book. Never grant an old citation."""
    import json
    import re
    from trade_compass_agent.evaluation import discovery_sections as sections
    from trade_compass_agent.evaluation.agent_research import _hash
    from trade_compass_agent.llm.providers import check_execution_active

    boards = {code: board for board, codes in pools.items() for code in codes if code not in excluded}
    seen = set()
    for event in reversed(state["events"]):
        if (event["action"] != "reviewed" or not event.get("evidence_hash")
                or event["index"] >= state["index"]):
            continue
        code = state["topics"][event["topic"]]["subject"]
        if code not in boards:
            continue
        check_execution_active()
        keys = event["result"]["evidence"]
        observed = max(state["docs"][key]["available"] for key in keys)
        if date.fromisoformat(observed) >= date.fromisoformat(day):
            continue
        base = f"{observed}/{code}"
        roots = {"/".join(k.split("/")[:5]) for k in keys
                 if k.startswith(base+"/online/pdf/") and re.fullmatch("AN[0-9]{18}(/[0-9]+)?", k.split("/pdf/")[1])}
        if not roots:
            continue
        if _hash([state["docs"][k] for k in dict.fromkeys([base, *keys])]) != event["evidence_hash"]:
            raise ValueError("历史公告证据已改变。")
        for key in sorted(roots):
            doc = state["docs"][key]
            receipt = json.loads(doc["text"])
            if receipt["status"] != "observed":
                continue
            parts = sections.added_sections(state, base, doc)
            first = receipt["result"]
            article = key.split("/")[-1]
            identity = (code, article, first.get("sha256"))
            if (identity in seen or not re.fullmatch("[0-9a-f]{64}", first.get("sha256") or "")
                    or not sections.issuer(first["excerpt"], code)):
                continue
            seen.add(identity)
            for section, block in enumerate([first, *parts.values()], 1):
                if key not in keys:
                    # A sealed continuation authenticates its own text, not sibling pages.
                    child = f"{key}/{section}"
                    if child not in keys:
                        continue
                    raw = json.loads(state["docs"][child]["text"])
                    if raw["status"] != "observed" or raw["result"] != block or raw["digest"] != _hash(block):
                        raise ValueError("历史公告分段不一致。")
                check_execution_active()
                for page, body in re.findall(r"(?ms)^\[第([0-9]+)页\] (.*?)(?=^\[第[0-9]+页\] |\Z)", block["excerpt"]):
                    text = "".join(body.split())
                    for lead in leads.values():
                        matched = [term for term in lead["terms"] if "".join(term.split()) in text]
                        if matched:
                            candidate = lead["candidates"].setdefault(code, dict(board=boards[code], notices={}))
                            candidate.setdefault("historical_pages", []).append(dict(
                                observed=observed, article=article, section=section, page=int(page), terms=matched))
    return len(seen)


def _offer_rechecks(state, packet, leads, before, current, benchmarks):
    """Offer a separate recheck without changing the composition of a fresh screen."""
    from trade_compass_agent.evaluation.discovery_shadow import observation

    if not packet.get("summaries") or not packet.get("direction") or "online" in packet:
        return
    screen = state["topics"][state["lease"]["key"]]
    if screen.get("reopened", {}).get("subject"):
        return
    board = packet["direction"]["board"]
    reasons = {code: ["benchmark"] for code, sector in benchmarks.items() if sector == board}
    for ref, lead in leads.items():
        for code, hit in lead["candidates"].items():
            if (hit.get("historical_pages") or hit.get("guidance")) and hit["board"] == board:
                reasons.setdefault(code, []).append(ref)
    for code in list(reasons):
        topic = state["topics"].get("new/" + code)
        if (not topic or topic["status"] != "closed" or topic["pending"] or topic.get("taken_over")
                or (topic.get("previous") or {}).get("action") != "close"
                or topic["previous"].get("proposal") or topic.get("report_period") or topic["window"]
                or (topic.get("watch") or {}).get("state") not in (None, "settled")
                or code in current.get("tracking", {}) or f"{current['day']}/{code}" in state["docs"]):
            del reasons[code]
    if reasons:
        docs = observation(before, current, state, online=True, adaptive=True, focus=reasons, comparisons=reasons)
        state["lease"]["mechanism_docs"] = docs
        packet["mechanism_rechecks"] = reasons


def changes_since(code, observed, day, source, visible):
    from trade_compass_agent.evaluation.discovery_lessons import disclosure_changes

    reports, titles = visible
    current = {"财务": reports.get(code), "公告ID标题入库时间节选": titles.get(code[:6], [])}
    return disclosure_changes(code, observed, day, source, current)


def study_match(identity, result, source, current, board, code):
    if source["本日"] != current["market"][code] or source["本日"]["BOARD_NAME"] != board:
        raise ValueError("研究结论与持仓比较的行情版本不一致。")
    return dict(study_id=identity, growth_assumption_pct=result["assessment"].get("growth_assumption_pct"),
                verdict=result["expectation"]["verdict"],
                implied=result["expectation"]["implied"], variant=result["expectation"]["variant"],
                catalyst=result["expectation"]["catalyst"], alternative=result["alternative"],
                conflict=bool(result.get("screen", {}).get("conflicts")),
                attention=result["assessment"]["attention"], invalidate=result["expectation"]["invalidate"])


def _decision_check(scope, current, pools, matches, notes, taken, active):
    """Mirror local economics using only public inputs. Never project account membership."""
    factors = {}
    for ref, row in (notes or {}).items():
        factors.setdefault(row["subject"], []).append(ref)

    def side(code):
        if code in taken:
            return dict(status="taken_over")
        if code not in matches:
            return dict(status="in_progress" if code == active else "unreviewed")
        item = matches[code]
        return dict(status="reviewed", drivers=factors.get(code, []), conflict=item["conflict"],
                    risk=item["verdict"] == "risk", eps_growth_12m_pct=item["growth_assumption_pct"])

    checks = {}
    for code, board in sorted(scope.items()):
        pool = pools[board]
        # A single public reference per comparison. Even two authorized benchmarks
        # must not reveal whether the alternative is also held.
        hurdles = {k: _pricing(code, k, pool, current["market"], {}) for k in factors if k in pool and k != code}
        position = dict(board=board, hurdles=hurdles)
        pairs = compare_drivers(dict(positions={code: position}), matches, notes, pools)["comparisons"].get(code, {})
        linked = {}
        for peer, pair in pairs.items():
            review = pair["relative_review"]
            if code in taken or peer in taken:
                linked[peer] = dict(blockers=["taken_over"])
                continue
            stress = review["research_stress"]
            spreads = [s["gross_spread_pp"] for s in stress.get("scenarios", [])]
            linked[peer] = dict(transmission=pair["transmission"], blockers=review["blockers"],
                                unresolved=review["unresolved"], growth_test=stress["status"],
                                gross_range_pp=[min(spreads), max(spreads)] if spreads else None)
        check = checks[code] = dict(reference=side(code), linked=linked,
                                    unlinked=sorted(factors.keys() - {code} - linked.keys() - taken))
        if active and active != code and code not in taken and active not in taken:
            if active in pool:
                price = _parity(_pricing(code, active, pool, current["market"], {}))
                ratios = [price["required_factor_ratio"]] if price["status"] == "conditional" else []
            else:
                other = current["market"][active]["BOARD_NAME"]
                price = _relative_hurdles(_industry_scenarios(pool, code), _industry_scenarios(pools.get(other, {}), active))
                ratios = [s["required_factor_ratio"] for s in price["scenarios"]]
            check["pending"] = dict(candidate=active, basis="common_pe" if active in pool else "independent",
                                    gross_factor_ratio_range=[min(ratios), max(ratios)] if ratios else None)
    return dict(evidence="unverified" if notes is None else "checked", benchmarks=checks)


def benchmark_scope(root, bot_id, state, packet, symbols, *, grant=None, account=None, bot=None):
    """Explicit benchmarks or an opt-in, process-local grant bound to one unchanged ledger."""
    from trade_compass_agent.evaluation.discovery_market import frozen_closes, groups

    day = packet["day"]
    market = state["scan"]["market"]
    before, current = frozen_closes(root / "discovery" / bot_id, market, day, state)
    if current["day"] != day or state["frontier"]["day"] != day:
        raise ValueError("比较基准与研究日期不符。")
    wanted = set(symbols)
    if grant is not None:
        from trade_compass_agent.bots.discovery import portfolio_context

        if (not account or bot["id"] != bot_id or not bot["spec"]["capabilities"]["portfolio_readonly"]
                or grant != (account, account_version(root))):
            raise PermissionError("账户授权或账本已改变，请重新确认共享范围。")
        view = portfolio_context(root, account, before, current, state)
        if account_version(root) != grant[1]:
            raise PermissionError("读取期间账本改变，请重新确认共享范围。")
        wanted.update(view["positions"])
    pools = groups(before, current)
    scope = {code: board for board, pool in pools.items() for code in pool
             if code in wanted}
    if wanted != scope.keys():
        raise ValueError("比较基准缺少同期可核验行情，请检查代码和交易日。")
    return before, current, pools, scope


def benchmark_context(root, bot_id, state, packet, symbols, *, grant=None, account=None, bot=None):
    from trade_compass_agent.bots.discovery_review import _studies
    from trade_compass_agent.evaluation.discovery_drivers import checked

    before, current, pools, scope = benchmark_scope(root, bot_id, state, packet, symbols,
                                                   grant=grant, account=account, bot=bot)
    day = packet["day"]
    wanted = set(scope)
    reviewed = set()
    history = {}
    prior_factors = {}
    questions = {}
    cached = {}
    from trade_compass_agent.evaluation.discovery_shadow import _visible

    visible = _visible(current)
    matches, taken = {}, set()
    for identity, observed, topic, result, source, _, index, *_ in _studies(bot_id, state):
        code = topic["subject"]
        if observed == day:
            if code not in reviewed:
                matches[code] = study_match(identity, result, source, current, current["market"][code]["BOARD_NAME"], code)
                if topic.get("taken_over"):
                    taken.add(code)
            if code in wanted and code not in reviewed and not topic.get("taken_over"):
                questions[code] = {k: result["expectation"][k] for k in ("variant", "invalidate")}
            reviewed.add(code)
        elif (observed < day and code in wanted and code not in history and code not in reviewed
              and index < state["index"] and not topic.get("taken_over")):
            if (index, observed) not in cached:
                cached[index, observed] = checked(state, index, observed)
            previous = cached[index, observed]
            for ref, note in (previous or {}).items():
                if note["subject"] == code:
                    prior_factors[f"prior/{observed}/{ref}"] = note
            factors = [{k: n[k] for k in ("factor", "move", "effect", "channel", "falsifier")}
                       for n in (previous or {}).values() if n["subject"] == code]
            history[code] = dict(observed=observed, status="unverified" if previous is None else "historical",
                                 changes=changes_since(code, observed, day, source, visible),
                                 factors=factors, invalidate=result["expectation"]["invalidate"])
    if history:
        packet["benchmark_history"] = {k: v for k, v in history.items() if k not in reviewed}
    leads = {}
    notes = checked(state, state["index"], day)
    if scope:
        active = packet["subject"] if "online" in packet else None
        packet["comparison_check"] = _decision_check(scope, current, pools, matches, notes, taken, active)
    if wanted & reviewed or prior_factors:
        if notes is None:
            packet["mechanism_search"] = dict(status="unverified")
        else:
            from trade_compass_agent.evaluation.discovery_exposure import attach, unmatched_context
            leads = _leads({**prior_factors, **notes}, wanted, pools, current, reviewed)
            coverage = attach(current, pools, leads, wanted | reviewed,
                              {topic["subject"] for topic in state["topics"].values()},
                              focus=packet.get("direction", {}).get("board"))
            scanned = _body_leads(state, day, leads, pools, reviewed | wanted) if leads else 0
            packet["mechanism_search"] = dict(status="available" if leads else "no_factor", leads=leads,
                                              historical_pdfs=scanned, public_explanations=coverage)
            if leads or questions:
                examples = unmatched_context(current, pools, leads, wanted | reviewed, packet)
                if examples:
                    packet["mechanism_search"]["unmatched_context"] = examples
                    if questions and not leads:
                        packet["mechanism_search"]["open_questions"] = questions
    _offer_rechecks(state, packet, leads, before, current, {k: scope[k] for k in wanted - reviewed})
    return {code: dict(board=scope[code], studied=code in reviewed) for code in sorted(scope)}


def benchmark_fingerprint(bot_id, symbols, grant):
    from trade_compass_agent.evaluation.agent_research import _hash

    if not grant and not symbols:
        return None
    return _hash([bot_id, sorted(symbols), [grant[0], [part.hex() for part in grant[1]]] if grant else None])


def native_projection(context, state, current, bot_id, grant, cost_bps, growth_range, universe, *, criteria=None):
    from trade_compass_agent.bots.discovery_criteria import fit
    from trade_compass_agent.bots.discovery_forecasts import fiscal_parity

    pairs = []
    report = next((e["result"] for e in reversed(state["events"]) if e["action"] == "native_report"), None)
    scope = "not_researched"
    if (report and not report["failure"] and report["day"] == context["day"] and report["inputs"] == state["receipts"]
            and report.get("benchmark_scope") == benchmark_fingerprint(bot_id, report.get("public_symbols", []), grant)):
        scope = "matched"
        from trade_compass_agent.evaluation.discovery_native_comparison import review_pairs

        for note, view in zip(report.get("comparisons", []), review_pairs(report), strict=True):
            a, b = note["benchmark"], note["candidate"]
            if a not in context["positions"]:
                continue
            quotes = [current["market"][code] for code in (a, b)]
            pe = [row.get("PE_TTM") for row in quotes]
            stress = dict(status="unavailable_pe")
            if gap := next((q["price_gap"] for q in quotes if q.get("price_gap")), None):
                stress = dict(status="unavailable_quote", reason=gap)
            elif all(_numeric(v) and v > 0 for v in pe):
                stress = _research_stress(dict(growth_assumption_pct=note["benchmark_eps_pct"]),
                                          dict(growth_assumption_pct=note["candidate_eps_pct"]), cost_bps, [])
            if ((view["evidence_status"] != "observed" or view["unavailable"])
                    and stress["status"] in ("conditional", "unknown_cost")):
                stress = dict(status="unavailable_evidence")
            board = context["positions"][a]["board"]
            other = current["market"][b]["BOARD_NAME"]
            pricing = _relative_hurdles(_industry_scenarios(universe[board], a),
                                        _industry_scenarios(universe.get(other, {}), b))
            net = dict(status="unavailable") if gap else _net_hurdle(pricing, cost_bps)
            result = dict(note, **view, research_stress=stress, independent=net, sensitivity=_stress(net, growth_range),
                          peer_already_held=b in context["positions"])
            if not gap and view["evidence_status"] == "observed" and not view["unavailable"]:
                if fiscal := fiscal_parity(report, (a, b), quotes, cost_bps):
                    result["fiscal_parity"] = fiscal
            if criteria is not None:
                result["fit"] = fit(report, result, quotes, cost_bps, criteria,
                                    range_requested=growth_range is not None)
            if not gap and board == other and b in context["positions"][a]["hurdles"]:
                common = _parity(context["positions"][a]["hurdles"][b])
                result["common_exit"] = _net_hurdle(common, cost_bps)
                if common["status"] == "conditional":
                    result["equal_growth_common_exit_break_even_bps"] = 10000 * (1 - common["required_factor_ratio"])
            pairs.append(result)
    return dict(context, native_comparisons=pairs, comparison_scope=scope, advantage="unverified")
