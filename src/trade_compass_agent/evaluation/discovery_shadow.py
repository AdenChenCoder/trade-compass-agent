"""Bounded, public, post-close Eastmoney observations for an isolated Bot."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from math import isfinite
from statistics import median
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from trade_compass_agent.data.announcements import announcement_page, document_url, equity_issuers
from trade_compass_agent.data.network import rate_limit_domain
from trade_compass_agent.evaluation.agent_research import _hash

ZONE = ZoneInfo("Asia/Shanghai")
DATA = "https://datacenter-web.eastmoney.com/api/data/v1/get"
MARKET = "RPT_VALUEANALYSIS_DET"
FINANCE = "RPT_LICO_FN_CPD"
STATEMENT_FIELDS = "EITIME,NOTICE_DATE,UPDATE_DATE,TOTAL_OPERATE_INCOME,PARENT_NETPROFIT,BASIC_EPS,MGJYXJJE,YSTZ,SJLTZ"


class ObservationUnavailable(ValueError):
    """A remote page cannot yet form a complete observation. Never a saved frame error."""


class EmptyReport(ValueError):
    """The provider confirmed an empty reporting period."""


def _pages(fetch, key, size):
    from trade_compass_agent.llm.providers import check_execution_active

    if type(size) is not int or size <= 0:
        raise ValueError("invalid page size")
    rows = {}
    total = None
    # The frozen provider count and exact page lengths bound this scan. Some
    # reporting days have more than 10,000 notices at 100 records per page.
    page = 1
    while total is None or len(rows) < total:
        check_execution_active()
        try:
            count, batch = fetch(page)
        except EmptyReport:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise ObservationUnavailable("invalid provider page") from exc
        if type(count) is not int or count < 0 or not isinstance(batch, (list, tuple)):
            raise ObservationUnavailable("invalid page count")
        if total is None:
            total = count
        if count != total or len(batch) != min(size, count-len(rows)):
            raise ObservationUnavailable("inconsistent page count")
        for row in batch:
            identity = row.get(key) if isinstance(row, dict) else None
            parts = identity if isinstance(identity, tuple) else (identity,)
            if not parts or any(type(part) not in (int, str) or not part for part in parts) or identity in rows:
                raise ObservationUnavailable(f"duplicate or missing {key} on page {page}")
            rows[identity] = row
        page += 1
    return rows


def _report(report, day, *, split_quarters=False, statements=False):
    field, columns = (("TRADE_DATE", "SECURITY_NAME_ABBR,BOARD_NAME,CLOSE_PRICE,CHANGE_RATE,PE_TTM,PB_MRQ")
                      if report == MARKET else ("REPORTDATE", "NOTICE_DATE,UPDATE_DATE,YSTZ,SJLTZ"))
    if report == FINANCE and statements:
        columns = STATEMENT_FIELDS
    elif report == FINANCE and split_quarters:
        columns += ",EITIME,PARENT_NETPROFIT"

    def fetch(page):
        rate_limit_domain(DATA)
        response = requests.get(DATA, params=dict(
            reportName=report, columns=f"SECUCODE,{field},{columns}", pageNumber=page, pageSize=500,
            sortColumns="SECURITY_CODE", sortTypes=1, filter=f"({field}='{day}')"),
            timeout=12, allow_redirects=False)
        response.raise_for_status()
        result = response.json()["result"]
        if not result:
            raise ValueError(f"{report} unavailable for {day}")
        if report == FINANCE and result["count"] == 0 and result["data"] == []:
            raise EmptyReport("empty reporting period")
        return result["count"], result["data"]

    rows = _pages(fetch, "SECUCODE", 500)
    if not rows or any(not isinstance(r.get(field), str) or r[field][:10] != str(day) for r in rows.values()):
        raise ObservationUnavailable("empty or misdated report")
    return rows


def _notices(day, first=None):
    def fetch(page):
        data = announcement_page("", size=100, page=page, markets="A", first=first or day, last=day)
        return int(data["total_hits"]), data["list"]

    rows = _pages(fetch, "art_code", 100)
    if (not any(r["notice_date"][:10] == str(day) for r in rows.values())
            or any(not document_url(k) or not (first or day) <= date.fromisoformat(r["notice_date"][:10]) <= day
                   for k, r in rows.items())):
        raise ValueError("empty or misdated announcement feed")
    return rows


def observation_market(day, cache):
    """Use one dated market response for a daily period probe and its observation."""
    if cache is None:
        return _report(MARKET, day)
    key = (MARKET, day)
    if key not in cache:
        cache[key] = _report(MARKET, day)
    return cache[key]


def capture(day, period, *, survey_sessions=None, valuation_cache=None, scan_guidance=False,
            split_quarters=False, scan_recurring=False, notice_baseline=None, statement_cache=None, daily_baseline=False):
    now = datetime.now(ZONE)
    if day > now.date() or (day == now.date() and now.hour < 19) or period >= day:
        raise ValueError("not a completed observation")
    market = observation_market(day, statement_cache)
    data = dict(day=str(day), period=str(period), market=market)
    bases = None
    if notice_baseline is None:
        # The same request supplies the extra fields. Keep them out of the general
        # financial summary, which has a different visibility contract.
        bases = _report(FINANCE, period, split_quarters=True) if split_quarters else None
        data["finance"] = (_report(FINANCE, period) if bases is None else
                           {k: {f: v for f, v in row.items() if f not in {"EITIME", "PARENT_NETPROFIT"}}
                            for k, row in bases.items()})
        data["notices"] = _notices(day)
    else:
        from trade_compass_agent.data.providers import ProviderError
        from trade_compass_agent.evaluation.discovery_notice_window import NoticeWindowUnavailable, select
        first = date.fromisoformat(notice_baseline["day"])
        if first >= day:
            raise ValueError("invalid notice baseline")
        try:
            notices = _notices(day, first)
            data.update(select(day, notice_baseline, notices, datetime.now(ZONE)))
        except (KeyError, TypeError, ValueError, ProviderError) as exc:
            raise NoticeWindowUnavailable("inconsistent daily announcement feed") from exc
        from trade_compass_agent.evaluation import discovery_statements
        inventory = current_returns(data, require_date=True)
        data.update(discovery_statements.select(period, inventory, data["notice_window"],
                                                statement_cache if statement_cache is not None else {}))
    if daily_baseline or notice_baseline is not None:
        from trade_compass_agent.evaluation import discovery_suspensions
        data["suspension_check"] = discovery_suspensions.check(day, market)
    if survey_sessions:
        from trade_compass_agent.evaluation import discovery_repricing as repricing
        from trade_compass_agent.evaluation import discovery_survey as survey
        history = {} if scan_guidance else None
        data["repricing"] = repricing.capture(day, market, survey_sessions, valuation_cache,
                                              history=history).model_dump(mode="json")
        inputs = survey.outlook.Inputs(period, data["finance"], history, bases, scan_recurring) if scan_guidance else None
        data["release_survey"] = survey.capture(day, market, survey_sessions, inputs=inputs).model_dump(
            mode="json", exclude_none=True)
    data["captured"] = datetime.now(ZONE).isoformat()
    return data


class MarketQuotesUnavailable(requests.RequestException):
    """No usable current quotes. Do not seal an empty day as completed research."""


def _require_quotes(data):
    if not current_returns(data, require_date=True):
        raise MarketQuotesUnavailable("no current market quotes")


def freeze(root: Path, day: date, period: date, *, tracking=None, survey_sessions=None, scan_guidance=False,
           split_quarters=False, scan_recurring=False, scan_explanations=False, require_quotes=False,
           notice_baseline=None, statement_cache=None, daily_baseline=False):
    """One immutable receipt per observation. A failed fetch cannot advance the cursor."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{day}.json"
    if not path.exists():
        from tempfile import NamedTemporaryFile
        options = {"scan_guidance": True} if scan_guidance else {}
        if split_quarters:
            options["split_quarters"] = True
        if scan_recurring:
            options["scan_recurring"] = True
        if survey_sessions:
            data = capture(day, period, survey_sessions=survey_sessions, valuation_cache=root/"valuation-days", **options)
        elif notice_baseline is not None:
            data = capture(day, period, notice_baseline=notice_baseline, statement_cache=statement_cache)
        else:
            data = capture(day, period, daily_baseline=True) if daily_baseline else capture(day, period)
        if require_quotes:
            _require_quotes(data)
        if scan_explanations:
            from trade_compass_agent.evaluation import discovery_exposure
            data["public_explanations"] = discovery_exposure.capture(day, data["market"])
        if tracking:
            from trade_compass_agent.evaluation.discovery_tracking import supplement
            supplement(tracking, data)
            data["captured"] = datetime.now(ZONE).isoformat()
        with NamedTemporaryFile(dir=root, mode="w", encoding="utf8", delete=False) as f:
            json.dump(dict(data=data, digest=_hash(data)), f, ensure_ascii=False)
        try:
            path.hardlink_to(f.name)
        except FileExistsError:
            pass
        finally:
            Path(f.name).unlink()
    receipt = json.loads(path.read_text(encoding="utf8"))
    data = receipt["data"]
    if (receipt["digest"] != _hash(data) or data["day"] != str(day) or data["period"] != str(period)):
        raise ValueError("observation changed")
    if notice_baseline is not None and "notice_baseline" in data and data["notice_baseline"] != _hash(notice_baseline):
        raise ValueError("changed notice baseline")
    if require_quotes:
        _require_quotes(data)
    return data


def _visible(data, *, legacy_directory=False):
    day = data["day"]
    reports = {key: r for key, r in data["finance"].items()
               if all(r.get(k) and r[k][:10] <= day for k in ("NOTICE_DATE", "UPDATE_DATE"))}
    titles = defaultdict(list)
    for article, row in sorted(data["notices"].items()):
        if row["eiTime"] and row["eiTime"][:10] <= day:
            codes = ((entry["stock_code"] for entry in row["codes"]) if legacy_directory
                     else equity_issuers(row["codes"]))
            for code in codes:
                titles[code].append([article, row["title"][:160], row["eiTime"][:19]])
    return reports, titles


def _numeric(n):
    return type(n) in (int, float) and isfinite(n)


def _boards(data):
    changes = defaultdict(list)
    for row in data["market"].values():
        if row["BOARD_NAME"] and _numeric(row["CHANGE_RATE"]) and _numeric(row["CLOSE_PRICE"]) and row["CLOSE_PRICE"] > 0:
            changes[row["BOARD_NAME"]].append(row["CHANGE_RATE"])
    return {name: median(values) for name, values in changes.items() if len(values) >= 5}


def compatible_periods(before, current, state):
    if before["period"] == current["period"]:
        return True
    change = state.get("period_changes", {}).get(current["day"])
    return (before["period"] < current["period"] < current["day"]
            and change == dict(before=before["day"], digest=_hash(before),
                               prior=before["period"], current=current["period"]))


def observation(before, current, state, *, online=False, adaptive=False, wide=False, focus=None, continuous=False, comparisons=None):
    """Compare two frozen closes. No holdings or names are used as ranking inputs."""
    from trade_compass_agent.evaluation.discovery_schedule import AdaptiveScreen, Disclosure, OnlineScreen, ScreenFrame
    if adaptive and not online:
        raise ValueError("adaptive research requires online authorization")

    day = date.fromisoformat(current["day"])
    if before["day"] >= current["day"] or not compatible_periods(before, current, state):
        raise ValueError("incompatible observations")
    reports, titles = _visible(current)
    prior = _visible(before)[0] if before["period"] == current["period"] else {}
    boards, old_boards = _boards(current), _boards(before)
    existing = {t["subject"]: t["status"] for t in state["topics"].values()}
    pools = defaultdict(list)
    summaries, details, updates = {}, {}, []
    market = current["market"]

    comparisons = comparisons or {}
    maintenance = {}
    if continuous and wide:
        from trade_compass_agent.evaluation.discovery_tracking import maintenance_articles
        maintenance = maintenance_articles(state, before, current)

    def evidence(code):
        r = market[code]
        f = reports.get(code)
        anns = titles[code[:6]]
        data = {"来源": "东方财富，公告仅标题。按观察日收盘后归档，历史回填可能含修订，不能证明未定价。",
                "抓取时间": current["captured"], "本日": r, "前次": before["market"].get(code),
                "板块等权涨跌幅中位数%": boards.get(r["BOARD_NAME"]),
                "前次板块中位数%": old_boards.get(r["BOARD_NAME"]),
                "财务": f, "前次财务": prior.get(code),
                "口径": "CHANGE_RATE日涨跌幅%，YSTZ累计营收同比%，SJLTZ累计归母净利润同比%。未给出绝对利润或现金流。",
                "当日公告数量": len(anns), "公告ID标题入库时间节选": anns[:5]}
        if current.get("notice_window"):
            data["本轮公告数量"] = data.pop("当日公告数量")
        if before["period"] != current["period"]:
            data["财报期切换"] = {"上期": before["period"], "本期": current["period"],
                              "说明": "仅比较行情。累计财务口径不同，换期或尚未披露不能证伪旧判断。"}
        if state.get("expectations"):
            from trade_compass_agent.evaluation.discovery_competition import categories
            data["公告ID标题入库时间节选"].extend(
                a for a in anns[5:] if categories(current["notices"][a[0]]))
            if "survey" in state.get("frontier", {}):
                from trade_compass_agent.evaluation.discovery_survey import attach
                attach(data, current, code, day, compare=state.get("check_peer_returns", False))
        if code in maintenance:
            articles = maintenance[code]
            data["跟踪"] = dict(maintenance=True, articles=articles, partial=False,
                              dates={a[0]: str(day) for a in articles})
        if code in comparisons and code not in maintenance:
            data["跟踪"] = dict(maintenance=True, comparisons=comparisons[code], articles=[])
        if code in current.get("tracking", {}):
            extra = current["tracking"][code]
            data["跟踪"] = extra
            if extra.get("rows"):
                data["财务"] = extra["rows"][0]
                data["跟踪"] = dict(extra, rows=extra["rows"][:1])
        if online:
            from trade_compass_agent.evaluation.discovery_online import reverse
            data["pricing"] = reverse(code, market)
            if adaptive:
                from trade_compass_agent.evaluation.discovery_methods import industry
                data["pricing"]["industry"] = industry(code, market, reports)
        return Disclosure(id=f"{day}/{code}", subject=code, available=day,
                          text=json.dumps(data, ensure_ascii=False, allow_nan=False))

    if focus is not None:
        from trade_compass_agent.llm.providers import check_execution_active
        docs = {}
        for code in focus:
            check_execution_active()
            docs[code] = evidence(code).model_dump(mode="json")
        return docs
    if wide:
        from trade_compass_agent.evaluation.discovery_market import groups, overview
        from trade_compass_agent.evaluation.discovery_schedule import MarketScreen
        if not adaptive:
            raise ValueError("market exploration requires adaptive research")
        for code, status in existing.items():
            if (status == "open" or code in maintenance or code in comparisons) and code in market:
                price = market[code]["CLOSE_PRICE"]
                if _numeric(price) and price > 0:
                    updates.append(evidence(code))
        return MarketScreen(day=day, closes={}, filings=updates, summaries={}, details={},
                            receipts=[_hash(before), _hash(current)], before=before["day"],
                            period=current["period"], overview=overview(groups(before, current), set(existing)))

    for code, r in market.items():
        if code in existing:
            if existing[code] == "open" and _numeric(r["CLOSE_PRICE"]) and r["CLOSE_PRICE"] > 0:
                updates.append(evidence(code))
            continue
        old = before["market"].get(code)
        board = r["BOARD_NAME"]
        change = r["CHANGE_RATE"]
        if (not old or old["BOARD_NAME"] != board or board not in boards or board not in old_boards
                or not all(map(_numeric, (change, old["CHANGE_RATE"], r["CLOSE_PRICE"]))) or r["CLOSE_PRICE"] <= 0):
            continue
        relative = change-boards[board]
        swing = boards[board]-old_boards[board]
        if swing * change > 0:
            pools["板块变化"].append((abs(swing), -abs(relative), code))
        f = reports.get(code)
        if f and f != prior.get(code):
            pools["财务记录新增或修订"].append((-abs(relative), code))
        if f and _numeric(f["SJLTZ"]) and _numeric(f["YSTZ"]) and f["YSTZ"] > 0 and f["SJLTZ"] > 0:
            if relative < 0 and _numeric(r["PE_TTM"]) and r["PE_TTM"] > 0:
                pools["盈利与价格背离"].append((min(f["SJLTZ"], f["YSTZ"])/r["PE_TTM"], code))
        if titles[code[:6]]:
            pools["新增公告"].append((-abs(relative), code))
        if _numeric(old["PB_MRQ"]) and _numeric(r["PB_MRQ"]) and 0 < r["PB_MRQ"] < old["PB_MRQ"]:
            pools["估值回落"].append(((old["PB_MRQ"]-r["PB_MRQ"])/old["PB_MRQ"], code))

    occupied = set()
    for name, pool in sorted(pools.items()):
        count = 0
        for *_, code in sorted(pool, reverse=True):
            r = market[code]
            board = r["BOARD_NAME"]
            if board in occupied:
                continue
            occupied.add(board)
            f = reports.get(code) or {}
            anns = titles[code[:6]]
            summaries[code] = (
                f"{name} {board} 日涨跌{r['CHANGE_RATE']:.2f}% 板块中位数{old_boards[board]:.2f}%→{boards[board]:.2f}% "
                f"PE_TTM {r['PE_TTM']} PB {before['market'][code]['PB_MRQ']}→{r['PB_MRQ']} "
                f"{current['period']}累计营收/归母同比% {f.get('YSTZ')}/{f.get('SJLTZ')} "
                f"当日公告标题节选 {anns[:1]}")
            details[code] = evidence(code)
            if online:
                pricing = json.loads(details[code].text)["pricing"]
                peer = pricing.get("scenarios", {}).get("peer")
                if peer:
                    summaries[code] += f" 同行正PE中位{peer['exit_pe']:.2f}，若12个月后按此PE退出，保本所需EPS增长{peer['flat_pct']:.2f}%。"
            count += 1
            if count == 3:
                break
    frame = AdaptiveScreen if adaptive else OnlineScreen if online else ScreenFrame
    return frame(day=day, closes={}, filings=updates, summaries=summaries, details=details,
                       receipts=[_hash(before), _hash(current)])


def current_returns(current, *, require_date=False):
    """Identifiable current observations, independent of peer sample sizes."""
    returns = {}
    for code, row in current["market"].items():
        trade_date = row.get("TRADE_DATE", "" if require_date else current["day"])
        if row["SECUCODE"] != code or not isinstance(trade_date, str) or trade_date[:10] != current["day"]:
            raise ValueError("unbound market quote")
        if (row["BOARD_NAME"] and _numeric(row["CHANGE_RATE"]) and row["CHANGE_RATE"] >= -100
                and _numeric(row["CLOSE_PRICE"]) and row["CLOSE_PRICE"] > 0):
            returns[code] = (row["BOARD_NAME"], row["CHANGE_RATE"])
    return returns


def frontier_screen(frame, current, positions=None, *, before=None, existing=None, gap_mode=False,
                    expectations=False, survey_enabled=False):
    from trade_compass_agent.evaluation.discovery_schedule import FrontierScreen
    if frame.receipts[-1] != _hash(current):
        raise ValueError("different market snapshot")
    returns = current_returns(current)
    unpriced = {code: board for code, (board, _) in returns.items() if current["market"][code].get("price_gap")}
    for code in unpriced:
        del returns[code]
    if before is not None:
        from trade_compass_agent.evaluation.discovery_market import groups
        from trade_compass_agent.evaluation.discovery_schedule import CoverageScreen
        if frame.receipts[0] != _hash(before):
            raise ValueError("different previous snapshot")
        titles = _visible(current)[1]
        bulletins = {}
        grouped = groups(before, current)
        for board, members in grouped.items():
            if board in frame.overview:
                for code in sorted(members.keys() - existing):
                    if titles.get(code[:6]):
                        bulletins.setdefault(board, {})[code] = [row[1] for row in titles[code[:6]]]
        data = dict(**frame.model_dump(), returns=returns, unpriced=unpriced, positions=positions, bulletins=bulletins)
        if gap_mode:
            from trade_compass_agent.evaluation.discovery_gap import contrast
            from trade_compass_agent.evaluation.discovery_schedule import ExpectationScreen, GapScreen
            if expectations:
                from trade_compass_agent.evaluation.discovery_competition import filings
                data.update(pairs={b: contrast(grouped[b]) for b in frame.overview},
                            filing_types=filings(current, bulletins))
                if survey_enabled:
                    from trade_compass_agent.evaluation.discovery_schedule import SurveyScreen
                    from trade_compass_agent.evaluation.discovery_survey import Survey, by_board
                    releases = Survey.model_validate(current["release_survey"]) if "release_survey" in current else None
                    eligible = by_board(releases, grouped, frame.overview, existing)
                    from trade_compass_agent.evaluation.discovery_repricing import Window
                    panel = releases.pending if releases else None
                    if panel and str(panel.period) != current["period"]:
                        raise ValueError("mismatched guidance baseline")
                    prospects = ({b: sorted((grouped[b].keys() & panel.rows.keys()) - existing)
                                  for b in frame.overview} if panel else {})
                    window = Window.model_validate(current["repricing"]) if "repricing" in current else None
                    comparable = ({b: sorted((grouped[b].keys() & window.rows.keys()) - existing)
                                   for b in frame.overview} if window else {})
                    if window and window.status == "observed" and (
                            sum(window.gaps.values()) + len(window.rows) != len(current["market"])):
                        raise ValueError("incomplete movement coverage")
                    return SurveyScreen(**data, releases=releases, eligible=eligible, window=window,
                                        comparable=comparable, prospects=prospects)
                return ExpectationScreen(**data)
            return GapScreen(**data, pairs={b: contrast(grouped[b]) for b in frame.overview})
        return CoverageScreen(**data)
    return FrontierScreen(**frame.model_dump(), returns=returns, unpriced=unpriced, positions=positions)


def advance_shadow(lane, baseline: date, period: date, day: date, *, online=False, adaptive=False, positions=None,
                   statement_cache=None):
    """Advance a dedicated empty-plan binding, never silently skip or replay a close."""
    if lane.plan.topics or baseline >= lane.plan.sessions[0]:
        raise ValueError("requires a dedicated observation plan")
    index = lane.plan.sessions.index(day)
    previous = baseline if index == 0 else lane.plan.sessions[index-1]
    if getattr(lane, "settings_revision", None):
        # A calendar gap never turns a multi-day move into a one-day comparison.
        from trade_compass_agent.ops.trading_calendar import prev_trading_day
        previous = prev_trading_day(day)
    state = lane.snapshot()
    if state["revoked"] or state["paused"] or state.get("sealed"):
        raise PermissionError("inactive book")
    managed = bool(getattr(lane, "settings_revision", None))
    with lane.service.connect() as db:
        bot = lane.service._bot(db, lane.bot_id)
        if not lane.authorized(bot):
            raise PermissionError("inactive Bot")
        if managed:
            from trade_compass_agent.bots.discovery_settings import review_scope
            scope = review_scope(lane.service, db, bot)
            if not scope or not lane.settings_current(db):
                raise PermissionError("inactive daily research")
    if adaptive and not online:
        raise ValueError("adaptive research requires online authorization")
    if state["index"] >= 0 and (bool(state.get("online")) != online or bool(state.get("adaptive")) != adaptive):
        raise ValueError("different observation protocol")
    if state["index"] not in (index-1, index):
        raise ValueError("unexpected observation date")
    from trade_compass_agent.evaluation.discovery_schedule import (
        CoveragePlan, ExpectationPlan, FrontierPlan, GapPlan, MarketPlan, SurveyPlan,
    )
    if positions is not None and not isinstance(lane.plan, FrontierPlan):
        raise ValueError("holdings outside frontier")
    root = lane.service.data_dir / "discovery" / lane.bot_id
    change = state.get("period_changes", {}).get(str(day))
    if change and not (root / f"{previous}.json").is_file():
        raise ValueError("missing prior period receipt")
    before = freeze(root, previous, date.fromisoformat(change["prior"]) if change else period, daily_baseline=managed)
    if getattr(lane, "is_stopping", None) and lane.is_stopping():
        raise PermissionError("supervisor stopped")
    if change and change["digest"] != _hash(before):
        raise ValueError("changed prior period receipt")
    extra = {}
    # Daily native agents select their own additional sources. Preserve the
    # legacy shadow protocol and hashes for all existing independent books.
    if managed:
        extra.update(notice_baseline=before, statement_cache=statement_cache)
    if not managed and (getattr(lane, "position_grant", None) or getattr(lane, "comparison_symbols", ())):
        extra["scan_explanations"] = True
    if getattr(lane, "native_research", False) and state["index"] != index:
        extra["require_quotes"] = True
    current = freeze(root, day, period, tracking=state if not managed and state.get("tracking") else None, **extra,
                     scan_guidance=getattr(lane.plan, "scan_guidance", False),
                     split_quarters=getattr(lane.plan, "split_quarters", False),
                     scan_recurring=getattr(lane.plan, "scan_recurring", False),
                     survey_sessions=lane.plan.observation_sessions if not managed and isinstance(lane.plan, SurveyPlan) else None)
    if state["index"] == index:
        if isinstance(lane.plan, FrontierPlan) and state["frontier"]["positions_digest"] != _hash(
                positions.model_dump(mode="json") if positions else None):
            raise ValueError("changed holdings")
        if state.get("receipts") != [_hash(before), _hash(current)]:
            raise ValueError("changed observation")
        return False
    if state["lease"] or any(t["pending"] or t["status"] not in {"open", "closed"} for t in state["topics"].values()):
        raise ValueError("outstanding review")
    if managed:
        from trade_compass_agent.evaluation.discovery_native import observed_cases
        from trade_compass_agent.evaluation.discovery_schedule import MarketScreen

        if (not lane.native_research or not adaptive or positions is not None
                or not compatible_periods(before, current, state)):
            raise ValueError("invalid daily observation")
        # Daily agents need the current directory, not the replay's ranking
        # of industries, forecasts or candidate pairs.
        frame = MarketScreen(day=day, before=previous, period=period, closes={}, summaries={}, details={},
                             overview={}, receipts=[_hash(before), _hash(current)])
        cases = observed_cases(state, current, scope)
        lane.advance(frontier_screen(frame, current), cases=cases, scope=scope, epoch=state.get("followup_epoch", 0))
        return True
    comparisons = {}
    if getattr(lane, "continuous", False) and state.get("judgment_links"):
        from trade_compass_agent.evaluation.discovery_dependencies import due
        with lane.service.connect() as db:
            comparisons = due(lane.service._bot(db, lane.bot_id), state, str(day))
        for topic in state["topics"].values():
            if (topic["status"] != "closed" or topic.get("taken_over") or
                    (topic.get("watch") or {}).get("state") not in (None, "settled")):
                comparisons.pop(topic["subject"], None)
    frame = observation(before, current, state, online=online, adaptive=adaptive, comparisons=comparisons,
                        wide=isinstance(lane.plan, MarketPlan), continuous=getattr(lane, "continuous", False))
    if isinstance(lane.plan, CoveragePlan):
        frame = frontier_screen(frame, current, positions, before=before, gap_mode=isinstance(lane.plan, GapPlan),
                                expectations=isinstance(lane.plan, ExpectationPlan),
                                survey_enabled=isinstance(lane.plan, SurveyPlan),
                                existing={t["subject"] for t in state["topics"].values()})
    elif isinstance(lane.plan, FrontierPlan):
        frame = frontier_screen(frame, current, positions)
    lane.advance(frame)
    return True


def _excerpt(code, article, *, expanded=False, indexed=False, check_distributions=False, public_filing=False):
    import re
    from trade_compass_agent.data.announcements import AnnouncementGap, read_announcement_pdf
    from trade_compass_agent.runtime.pdf_evidence import extract_pdf

    if not document_url(article):
        return {"gap": "invalid_article"}
    try:
        options = {"public_filing": True} if indexed and public_filing is True else {}
        raw = read_announcement_pdf(article, for_bounded_parser=True, **options) if indexed else read_announcement_pdf(article)
        result = extract_pdf(raw, max_chars=30000 if expanded else 3500, **options)
    except (AnnouncementGap, TimeoutError) as exc:
        if indexed and isinstance(exc, TimeoutError):
            return {"cause": "document_timeout"}
        if indexed and exc.reason in {"document_request_failed", "document_cancelled"}:
            return {"cause": exc.reason}
        return {"gap": getattr(exc, "reason", "timeout")}
    record = dict(sha256=result["sha256"], limitations=result["limitations"])
    if indexed and result.get("status") == "unavailable":
        for reason in result["limitations"]:
            if reason in {"parser_timeout", "parser_failed", "parser_input_mismatch"}:
                return dict(record, cause=reason)
        return dict(record, gap=next(iter(result["limitations"]), "missing_first_page"))
    pages = result["pages"]
    if not pages or pages[0]["page"] != 1:
        return dict(record, gap="missing_first_page")
    text = pages[0]["text"]
    if indexed:
        from trade_compass_agent.evaluation.discovery_sections import index, issuer, issuer_profile
        confirmed = issuer(text, code)
        profile = issuer_profile(pages, code) if options and not confirmed else None
        if not confirmed and not profile:
            return dict(record, gap="unconfirmed_issuer")
        evidence = index(result, distribution_for=code if check_distributions else None)
        if options:
            evidence["indexed_through"] = pages[-1]["page"]
        if profile:
            evidence["issuer_profile"] = profile
        return evidence
    ids = re.findall(r"(?:证券|股票)代码[:：]?(\d{6})(?!\d)", "".join(text[:300].split()))
    if set(ids) != {code.split(".")[0]}:
        return dict(record, gap="unconfirmed_issuer")
    if expanded:
        body = "\n".join(f"[第{p['page']}页] {p['text']}" for p in pages)
        return dict(record, page=1, excerpt=body[:4200], page_count=result.get("page_count"),
                    truncated=bool(result["limitations"]) or len(body) > 4200 or len(pages) != result.get("page_count"))
    return dict(record, page=1, excerpt=text[:1200])


def supplement_pending(lane):
    """Owner-side step between ticks, with no network or PDF work inside a DB transaction."""
    from trade_compass_agent.evaluation.discovery_schedule import Disclosure

    def check(db):
        bot = lane.service._bot(db, lane.bot_id)
        if not lane.authorized(bot):
            raise PermissionError("inactive Bot")
        book = lane._book(db)
        state = book.snapshot()
        if state["revoked"] or state["paused"] or state.get("sealed") or state["lease"]:
            raise ValueError("book unavailable")
        return bot["revision"], book, state

    with lane.service.connect(write=True) as db:
        revision, _, state = check(db)
    for topic in state["topics"].values():
        if not topic.get("shadow") or not topic["pending"]:
            continue
        code = topic["subject"]
        day = lane.plan.sessions[state["index"]]
        key = f"{day}/{code}"
        if topic["documents"][-1] != key:
            continue
        data = json.loads(state["docs"][key]["text"])
        articles = data["公告ID标题入库时间节选"][:3]
        if not articles:
            continue
        excerpts = {a: _excerpt(code, a) for a, _, _ in articles}
        text = json.dumps({"来源": "东方财富公告PDF，仅首页节选。gap 表示不可用，不能推断其他内容。",
                           "关联快照": key, "公告": excerpts}, ensure_ascii=False)
        supplement = Disclosure(id=key+"/pdf", subject=code, available=day, text=text)
        with lane.service.connect(write=True) as db:
            current_revision, book, current = check(db)
            if (revision != current_revision or state["index"] != current["index"]
                    or current["topics"]["new/"+code] != topic):
                raise ValueError("stale evidence")
            book.publish(supplement)
