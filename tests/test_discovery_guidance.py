"""As-filed comparison, strictly before the decision. Forecast ranges are not actuals."""
from datetime import date
import json
import pytest

from test_discovery_baseline import CODE, DAY, financials, history
from trade_compass_agent.bots.discovery_review import _market_reading
from trade_compass_agent.evaluation import discovery_expectations as ex
from trade_compass_agent.evaluation import discovery_online as online
from trade_compass_agent.evaluation import discovery_sections as sections
from trade_compass_agent.evaluation import discovery_tracking as tracking
from trade_compass_agent.evaluation.agent_research import _hash

ARTICLE = 'AN202508151234567890'


def filing(*, year=2025, title="半年度报告摘要", current="本报告期", other="上年同期", reverse=False,
           field="归属于上市公司股东的净利润（元）", amount="1,120.00", unit=""):
    rows = [["", None, current, other], ["", field, amount, "-25.00"]]
    if reverse:
        for row in rows:
            row[2:] = reversed(row[2:])
    spans = [[[10, 10, 32, 15], None, [32, 10, 54, 15], [54, 10, 76, 15]],
             [None, [10, 15, 32, 20], [32, 15, 54, 20], [54, 15, 76, 20]]]
    table = dict(index=3, context_before=unit, rows=rows, row_cells=spans)
    header = f"证券代码：{CODE[:6]}  {year} 年{title}"
    text = unit + "\n" + "\n".join(" ".join(c or "" for c in row) for row in rows)
    return dict(sha256="1"*64, limitations=[], page_count=2, pages=[
        dict(page=1, text=header, tables=[]), dict(page=2, text=text, tables=[table])])


def test_as_filed_exact_period_and_cell_not_first_number_or_quarter_only():
    for reverse in (True, False):
        reported = sections.index(filing(reverse=reverse))["filed_profit"]
        assert reported == dict(period="2025-06-30", amount_yuan=1120, page=2, table=3, row=2, column=4 if reverse else 3)
    q = dict(title="第三季度报告", current="年初至报告期末", other="本报告期", amount="-80.39")
    assert sections.index(filing(**q))["filed_profit"]["amount_yuan"] == -80.39
    p = filing(year=2024, title="年度报告摘要", current="2024年", other="2023年",
               field="归属于上市公司股东的净利润", unit="单位：元 币种：人民币")
    assert sections.index(p)["filed_profit"]["period"] == "2024-12-31"


@pytest.mark.parametrize("kw", [
    dict(field="归属于上市公司股东的扣除非经常性损益的净利润（元）"),
    dict(field="归属于上市公司股东的净利润"), dict(unit="单位：万元"),
    dict(title="第三季度报告"), dict(title="年度报告摘要"), dict(title="半年度业绩预告"),
    dict(other="本报告期"), dict(amount="1,00.92"), dict(amount="1.2万元"), dict(amount="--"),
])
def test_different_meaning_cannot_fill_a_hole(kw):
    assert "filed_profit" not in sections.index(filing(**kw))


def test_missing_or_ambiguous_table_never_inferred_from_plain_text():
    p = filing()
    table = p["pages"][1]["tables"][0]
    for tables in ([], [table, table]):
        p["pages"][1]["tables"] = tables
        assert "filed_profit" not in sections.index(p)
    p["pages"][1]["tables"] = [table]
    table["row_cells"][1][2][0] = 42
    assert "filed_profit" not in sections.index(p)
    p = filing()
    p["limitations"] = ["table_limit"]
    assert "filed_profit" not in sections.index(p)


def guide(period, lo=111, hi=132, notice="2026-01-07"):
    return dict(SECUCODE=CODE, NOTICE_DATE=notice, REPORT_DATE=period, PREDICT_FINANCE_CODE="004",
                PREDICT_AMT_LOWER=lo, PREDICT_AMT_UPPER=hi)


def packet_for(monkeypatch, rows=None, guides=None, tape=None, day=DAY):
    packet = dict(subject=CODE, day=str(day), disclosures={})
    tape = tape if tape is not None else history()
    view = {"本日": tape[0], "公告ID标题入库时间节选": [], "expectations_enabled": True,
            "price_report_scenarios": True}
    def load(c, d, tool):
        assert (c, d) == (CODE, day)
        return dict(issued_reports=rows or financials(), priced_path=tape,
                    profit_guidance=(guides or [guide("2025-12-31")], False))[tool]
    monkeypatch.setattr(online, "_load", load)
    for tool in ("profit_guidance", "financials", "price_path"):
        add(packet, view, day, tool)
    ex.configure(packet)
    return packet, view


def add(packet, view, day, tool):
    data = online.fetch(CODE, day, tool, view, adaptive=True, comparisons=True)
    assert data["status"] == "observed", data
    key = f"{day}/{CODE}/online/{tool}"
    packet["disclosures"][key] = dict(available=str(day), id=key, subject=CODE, text=json.dumps(data))
    return key


def test_annual_pre_release_scenario_requires_citations_and_survives_reordering(monkeypatch):
    p, view = packet_for(monkeypatch)
    evidence = p["expectations"]
    result = evidence["guidance_sensitivity"]
    assert result["period"] == "2025-12-31" and result["before"] == "2026-01-06"
    assert result["prior_close"] == dict(pe=10, required_trailing_yuan=110, required_cumulative_yuan=110,
                                         required_vs_guidance="below")
    assert result["prior_median"]["required_cumulative_yuan"] == 137.5
    assert result["prior_median"]["required_vs_guidance"] == "above" and result["position_changes"]
    assert result["observations"] == 2 and "reported_yuan" not in result
    docs = p["disclosures"]
    record = dict(expectations=evidence, evidence=list(reversed(docs)))
    assert _market_reading(view, record, docs)["forecast"] == result
    bad = dict(record, evidence=list(docs)[1:])
    with pytest.raises(ValueError):
        _market_reading(view, bad, docs)
    result["prior_close"]["required_vs_guidance"] = "above"
    with pytest.raises(ValueError):
        _market_reading(view, record, docs)
    docs.pop(next(k for k in docs if k.endswith("price_path")))
    ex.configure(p)
    assert "guidance_sensitivity" not in p["expectations"]


def test_no_promotion_through_loss_later_gap_or_already_reported_version(monkeypatch):
    def derive(**kw):
        return packet_for(monkeypatch, **kw)[0]["expectations"].get("guidance_sensitivity")
    q = "2025-12-31"
    assert derive(guides=[guide(q, 110, 130)])["prior_close"]["required_vs_guidance"] == "inside"
    assert derive(guides=[guide(q, -3, 120)])["gap"] == "nonpositive_trailing_range"
    assert derive(guides=[guide(q, 10, 5), guide(q, notice="2026-01-06")])["gap"] == "ambiguous_later_guidance"
    revision = derive(guides=[guide(q, notice="2026-01-06"), guide(q, 100, 109)])
    assert revision["issued"] == "2026-01-07" and revision["before"] == "2026-01-05"
    assert revision["observations"] == 1 and "prior_median" not in revision
    assert revision["prior_close"]["required_vs_guidance"] == "above"
    taped = history()
    taped[1]["TOTAL_SHARES"] *= 2
    assert derive(tape=taped)["gap"] == "share_base_changed"
    amended = dict(financials()[0], REPORTDATE=q, UPDATE_DATE="2026-02-01")
    assert not derive(rows=[amended, *financials()])
    assert not derive(guides=[guide("2026-03-31")])
    assert not derive(guides=[guide("2025-09-30")])


def interim(monkeypatch, *, older=False, annual=True):
    day = date(2026, 7, 9)
    terms = [("2026-03-31", 90, "2026-04-25"), ("2025-12-31", 350, "2026-03-11"),
             ("2025-06-30", 315, "2025-08-16")]
    rows = [dict(SECUCODE=CODE, REPORTDATE=p, PARENT_NETPROFIT=amount, EITIME=d,
                 UPDATE_DATE=d, NOTICE_DATE=d) for p, amount, d in terms]
    # This changed version may exist today but not during the run.
    if not older:
        rows[-1].update(UPDATE_DATE="2026-08-10", PARENT_NETPROFIT=123456)
    if not annual:
        rows[1].update(EITIME="2026-07-09")
    quotes = [dict(r, TRADE_DATE=f"2026-07-0{d}") for r, d in zip(history(), (9, 8, 7, 6), strict=True)]
    guides = [guide("2026-06-30", 80, 90, notice="2026-07-08")]
    return (*packet_for(monkeypatch, rows=rows, guides=guides, tape=quotes, day=day), day)


def menu(p, view):
    docs = p["disclosures"]
    state = dict(docs=docs, tracking=True, expectations=True, filing_sections={})
    copy = dict(view, 公告ID标题入库时间节选=[])
    tracking.menu(state, dict(documents=list(docs)), p["day"]+"/"+p["subject"], copy)
    return copy


def page(code=CODE, *, day="2025-08-15", seen="2025-08-15", title="2025年半年度报告摘要"):
    return dict(art_code=ARTICLE, title="公司:"+title, columns=[dict(column_code="001001001003")],
                codes=[dict(stock_code=code[:6])], notice_date=day, eiTime=seen+" 20:00:00")


def test_paid_comparison_does_not_need_another_search_and_old_receipt_does_not_gain_new_numbers(monkeypatch):
    p, view, _ = interim(monkeypatch, older=True)
    assert menu(p, view)["prior_reports"] == {}
    case = p["expectations"]["guidance_sensitivity"]
    assert case["carry_yuan"] == 35 and case["prior_close"]["required_cumulative_yuan"] == 75
    assert case["prior_median"]["required_cumulative_yuan"] == 102.5
    assert case["position_changes"] and case["prior_median"]["required_vs_guidance"] == "above"
    doc = next(v for k, v in p["disclosures"].items() if k.endswith("financials"))
    r = json.loads(doc["text"])
    del r["result"]["issued_through"]
    r["digest"] = _hash(r["result"])
    doc["text"] = json.dumps(r)
    ex.configure(p)
    assert "guidance_sensitivity" not in p["expectations"] and menu(p, view)["prior_reports"] == {}


def test_as_filed_alternative_requires_real_links_even_if_quoted_numbers_match(monkeypatch):
    p, view, day = interim(monkeypatch)
    assert p["expectations"]["guidance_sensitivity"]["missing"] == ["2025-06-30"]
    assert menu(p, view)["prior_reports"] == dict(prior_period_index="2025-06-30")
    q, qview, _ = interim(monkeypatch, annual=False)
    assert menu(q, qview)["prior_reports"] == dict(prior_period_index="2025-06-30", prior_year_index="2025-12-31")
    docs = p["disclosures"]
    def search(stock, *, first, last, **kw):
        assert stock == CODE[:6] and first == date(2025, 7, 1) and last == date(2025, 9, 30)
        return dict(list=[page()], total_hits=1)
    monkeypatch.setattr(ex, "announcement_page", search)
    monkeypatch.setattr(online, "_excerpt", lambda *a, **kw: sections.index(filing(amount="310.00")))
    catalogue = add(p, menu(p, view), day, "prior_period_index")
    pdf = add(p, menu(p, view), day, "pdf/"+ARTICLE)
    ex.configure(p)
    case = p["expectations"]["guidance_sensitivity"]
    assert case["carry_yuan"] == 40 and case["components"][1]["article"] == ARTICLE
    assert case["prior_close"]["required_cumulative_yuan"] == 70
    finance = json.loads(docs[f"{day}/{CODE}/online/financials"]["text"])["result"]
    assert finance["missing"] == ["2025-06-30"]
    assert [row["PARENT_NETPROFIT"] for row in finance["rows"]] == [90, 350]
    for missing in [catalogue, pdf]:
        source = docs.pop(missing)
        ex.configure(p)
        assert p["expectations"]["guidance_sensitivity"]["gap"] == "missing_guidance_components"
        docs[missing] = source
    for k in [catalogue, *[k for k in docs if k.endswith("financials")]]:
        doc = docs[k]
        original = doc["text"]
        bad = json.loads(original)
        bad["result"]["extra"] = 9
        doc["text"] = json.dumps(bad)
        with pytest.raises(ValueError):
            menu(p, view)
        doc["text"] = original
    raw = json.loads(docs[catalogue]["text"])
    raw["result"]["partial"] = True
    raw["digest"] = _hash(raw["result"])
    docs[catalogue]["text"] = json.dumps(raw)
    ex.configure(p)
    assert p["expectations"]["guidance_sensitivity"]["gap"] == "missing_guidance_components"


@pytest.mark.parametrize("kw,expected", [
    (dict(code="999999.SZ"), "execution_failed"), (dict(day="2025-10-01"), "execution_failed"),
    (dict(seen="2026-07-09"), "unavailable")])
def test_directory_issuer_and_window_are_enforced_by_provider_boundary(monkeypatch, kw, expected):
    p, view, day = interim(monkeypatch)
    monkeypatch.setattr(ex, "announcement_page", lambda *a, **k: dict(list=[page(**kw)], total_hits=1))
    with pytest.raises(ValueError):
        online.fetch(CODE, day, "prior_period_index", view, adaptive=True, comparisons=True)
    r = online.fetch(CODE, day, "prior_period_index", menu(p, view), adaptive=True, comparisons=True)
    assert r["status"] == expected and not r["result"].get("articles")


@pytest.mark.parametrize("size", [None, 2, 40, "omitted_citation"])
@pytest.mark.parametrize("pressure", [False, True])
def test_resume_discovery_real_ledger_preserves_forecast_support_and_keeps_review_silent(tmp_path, monkeypatch, size,
                                                                                     pressure):
    import test_discovery_frontier as fx
    from trade_compass_agent.bots.discovery import PublicPressurePlan
    from trade_compass_agent.bots.discovery_review import inbox
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.evaluation.discovery_bot import BotDiscovery
    dates = [date(2026, 7, d) for d in (8, 9, 10, 13)]
    monkeypatch.setattr(fx, "DAYS", dates)
    subject = fx.CODE
    lane = (fx.lane_at(tmp_path, PublicPressurePlan, period=date(2025, 9, 30)) if pressure
            else fx.lane_at(tmp_path, fx.sc.PagedPlan))
    fx.advance(lane, 1)
    fx.step(lane, fx.pick("A"))
    fx.step(lane, fx.sc.MemberStudy(selection=dict(subject=subject, question="当期经营能否解释定价"), reason="待验证"))
    d = dates[1]
    def load(code, day, req):
        assert code == subject and day == d
        if req == 'issued_reports':
            return [dict(SECUCODE=subject, REPORTDATE=p, PARENT_NETPROFIT=v, EITIME=n, NOTICE_DATE=n, UPDATE_DATE=n)
                    for p, v, n in [('2026-03-31', 50, '2026-04-30'), ('2025-12-31', 200, '2026-03-12')]]
        if req == 'priced_path':
            return [dict(SECUCODE=subject, TRADE_DATE=f'2026-07-0{i}', CLOSE_PRICE=10 if i == 9 else 10/1.02,
                         PE_TTM=8, TOTAL_SHARES=100,
                         CHANGE_RATE=2 if i == 9 else 0) for i in (9, 8, 7, 6, 3, 2)]
        assert req == 'profit_guidance'
        return [dict(guide('2026-06-30', 80, 95, '2026-07-08'), SECUCODE=subject)], False
    monkeypatch.setattr(online, "_load", load)
    monkeypatch.setattr(ex, "announcement_page", lambda *a, **k: dict(list=[page(subject)], total_hits=1))
    monkeypatch.setattr(online, "_excerpt", lambda *a, **k: sections.index(filing(amount="150.00")))
    start = f"{d}/{subject}"
    ids = []
    for tool, field in [("financials", "PARENT_NETPROFIT"), ("profit_guidance", "parent_range"),
                        ("price_path", "price_response"), ("prior_period_index", "articles"), ("pdf/"+ARTICLE, "excerpt")]:
        answer = fx.marginal_study(action="fetch", tool=tool, evidence=[start, *ids],
                                    needs={tool: dict(field=field, decision="核实是否有证据排除替代解释")})
        p = fx.step(lane, fx.sc.GapStudy(**answer.model_dump()))
        assert tool in p["online"]["tools"]
        assert online.fulfill(lane)
        ids.append(start+"/online/"+tool)
        lane = BotDiscovery(BotService(lane.service.data_dir, lane.service.memory_dir), lane.bot_id, lane.plan)
    decision = fx.sc.GapStudy(**dict(fx.peer_final(subject).model_dump(), evidence=ids))
    if size:
        attrs = decision.model_dump()
        if size == "omitted_citation":
            attrs["evidence"].remove(ids[2])
        decision = fx.sc.ValuationStudy(**attrs, valuation_window=dict(
            sessions=2 if size == "omitted_citation" else size, reason="变化后剩余可比日"))
    valid = size in (2, None)
    final = fx.step(lane, decision, success=valid)
    assert [row[0] for row in final["valuation_windows"]] == [2, 3]
    if not valid:
        assert lane.snapshot()["events"][-1]["action"] == "invalid_valuation_window"
        assert not inbox(lane.service, lane.bot_id)["items"]
        return
    item, = inbox(lane.service, lane.bot_id)["items"]
    expected = dict(final["expectations"]["guidance_sensitivity"])
    if size:
        expected["selected"] = dict(sessions=2, first='2026-07-06', pe=8, required_trailing_yuan=125,
                                    required_cumulative_yuan=75, required_vs_guidance="below", reason="变化后剩余可比日")
    assert item["market"]["forecast"] == expected
    assert item["market"]["forecast"]["carry_yuan"] == 50
    assert not item["review"] and any(x["kind"] == "上年同期披露目录" for x in item["evidence"])
    if not pressure:
        assert "pricing_tests" not in item["market"] and "pricing_tests" not in final["expectations"]
        return
    test, = item["market"]["pricing_tests"]
    bounds = test["break_even"]
    assert bounds["low_pe"] == pytest.approx(1000/145)
    assert bounds["high_pe"] == pytest.approx(1000/130)
    assert ("selected" in bounds["changes"]) is bool(size)
    lane = BotDiscovery(BotService(lane.service.data_dir, lane.service.memory_dir), lane.bot_id, lane.plan)
    assert inbox(lane.service, lane.bot_id)["items"] == [item]
    next_pick = fx.sc.PriorityChoice(selection=None, preference="switch", outside_board="B", reason="基准未改变",
                                     alternative_question="现金能否兑现", decision_test="核对回款与存货")
    p = fx.step(lane, next_pick)
    gate = fx.step(lane, fx.sc.marginal.Reopen(decision="stop", reason="目前缺少可比较的新披露"))
    for packet in (p, gate):
        decision, = packet["value_review"]["previous_decisions"]
        assert decision["investigation"]["pricing_tests"] == [test]


def forecast_notice(*, previous="31,115.43", unit="万元", current=("48,000", "～", "53,000"), end="6月30日",
                    field="归属于上市公司股东的净利润", prior_title="上年同期"):
    p = filing(title="半年度业绩预告", year=2026)
    table = p["pages"][1]["tables"][0]
    table["context_before"] = f"业绩预告期间：2026年1月1日至2026年{end}。" + ("单位："+unit if unit else "")
    table["rows"] = [["项目", "本报告期", None, None, prior_title], [field, *current, previous]]
    table["row_cells"] = [[[0, 0, 20, 10], [20, 0, 50, 10], None, None, [50, 0, 90, 10]],
                          [[0, 10, 20, 20], [20, 10, 30, 20], [30, 10, 40, 20], [40, 10, 50, 20], [50, 10, 90, 20]]]
    p["pages"][1]["text"] = table["context_before"] + "\n" + "\n".join(" ".join(c or "" for c in row) for row in table["rows"])
    return p


def test_current_filing_supplies_signed_comparative_and_rounding_without_forecasting_actuals():
    result = sections.index(forecast_notice())["guidance_comparison"]
    assert result == dict(period="2026-06-30", low=480000000, high=530000000, previous_yuan=311154300,
                          step_yuan=100, page=2, table=3, row=2, column=5)
    original = forecast_notice(unit="", current=("盈利：1,000万元-2,000万元", "", ""), previous="亏损：25.0万元")
    assert sections.index(original)["guidance_comparison"]["previous_yuan"] == -250000
    assert sections.index(original)["guidance_comparison"]["step_yuan"] == 1000


@pytest.mark.parametrize("kw", [
    dict(unit=""), dict(previous="盈利：300元"), dict(end="9月30日"), dict(prior_title="上年全年"),
    dict(field="扣除非经常性损益后的净利润"), dict(previous="约31,115.43"),
    dict(current=("48,000", "～", "40,000")), dict(previous="亏损：-15"),
    dict(previous="1.20%"), dict(previous="52/股"),
])
def test_rejects_incompatible_current_disclosure(kw):
    assert "guidance_comparison" not in sections.index(forecast_notice(**kw))


def test_comparative_anchored_to_same_notice_receipts_and_precision(monkeypatch):
    p, view, day = interim(monkeypatch)
    def catalogue(*a, **k):
        r = page(day="2026-07-08", seen="2026-07-07", title="2026年半年度业绩预告")
        r["columns"][0]["column_code"] = "001002004001"
        return dict(total_hits=1, list=[r])
    monkeypatch.setattr(ex, "announcement_page", catalogue)
    monkeypatch.setattr(online, "_excerpt", lambda *a, **k: sections.index(
        forecast_notice(unit="元", current=("80", "～", "90"), previous="320")))
    docs = p["disclosures"]
    k = add(p, menu(p, view), day, "report_index")
    a = add(p, menu(p, view), day, "pdf/"+ARTICLE)
    ex.configure(p)
    calc = p["expectations"]["guidance_sensitivity"]
    assert calc["carry_yuan"] == 30 and calc["components"][1]["step_yuan"] == 1
    assert calc["prior_close"]["required_cumulative_yuan"] == 80
    assert calc["prior_close"]["required_vs_guidance"] == "rounding"
    assert calc["prior_median"]["required_vs_guidance"] == "above"
    assert set(p["expectations"]["sources"]) == set(docs)
    for key in (k, a):
        doc = docs.pop(key)
        ex.configure(p)
        assert p["expectations"]["guidance_sensitivity"]["missing"] == ["2025-06-30"]
        docs[key] = doc
    for key in ("period", "low", "high", "issued"):
        target = k if key == "issued" else a
        original = docs[target]["text"]
        data = json.loads(original)
        if key == "issued":
            data["result"]["guidance_dates"][ARTICLE] = "2026-07-06"
        else:
            data["result"]["guidance_comparison"][key] = "2026-03-31" if key == "period" else 85
        data["digest"] = _hash(data["result"])
        docs[target]["text"] = json.dumps(data)
        ex.configure(p)
        assert "prior_close" not in p["expectations"]["guidance_sensitivity"]
        docs[target]["text"] = original
