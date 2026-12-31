"""Large backlogs stay inspectable without repeatedly sending dormant conclusions."""
from collections import Counter
from copy import deepcopy
from types import SimpleNamespace
import json

import pytest

from test_discovery_outcomes import DAYS, A, B, C, snapshots
from trade_compass_agent.evaluation import discovery_followup as review, discovery_native as native, discovery_sources
from trade_compass_agent.llm.providers import ChatCompletion


def note(subject, label, day, *, action="watch", revisit=DAYS[4]):
    return dict(subject=subject, hypothesis=label, day=day, action=action,
                method="复核经营变化", finding="按合并范围核对" + label,
                invalidate="合并口径变化", above=None, below=None, revisit=revisit, parent=None)


def run(root, reports, check, controls=None, checkpoint=None):
    today = reports[DAYS[4]]
    previous = [dict(action="native_report", result=r) for r in reports.values() if r["day"] < today["day"]]
    state = dict(events=previous, receipts=today["inputs"], followup_controls=dict(controls or {}), lease={"followup_epoch": 2})
    if checkpoint:
        state["native_checkpoint"] = checkpoint
    snapshot = json.loads((root / (today["day"] + ".json")).read_text())
    boards = Counter(item["BOARD_NAME"] for item in snapshot["data"]["market"].values())
    packet = dict(day=today["day"], sources_enabled=True,
                  market=dict(before=today["before"], current_inventory=True, receipts=today["inputs"]),
                  summaries={board: [n] for board, n in boards.items()})

    def model(messages, *, tools, execute_tool, max_calls, timeout):
        assert max_calls is None and timeout is None

        def tool(name="check_followups", **args):
            return json.loads(execute_tool(SimpleNamespace(name=name, arguments=json.dumps(args))))
        check(messages[0].content, tool, tools)
        tool("read_snapshot", key=A)
        return ChatCompletion(provider="codex", model="test", content="已检查复查清单。")

    prior = deepcopy(state)
    result = native.investigate(root, packet, state, SimpleNamespace(run_agent=model), "test",
                                controls=lambda: controls or {})
    assert state == prior and not result["failure"]
    return result


def test_only_current_triggers_inline_and_rest_still_available_with_original_day(tmp_path):
    reports = snapshots(tmp_path)
    reports[DAYS[1]].update(report="旧报告", decisions=[
        note(A, "最早一项", DAYS[1]), note(A, "远期待核", DAYS[1], revisit="2027-01-01"),
        note(B, "旧题已停", DAYS[1], action="close", revisit=None)])
    for report in reports.values():
        report.setdefault("report", "独立研究")
    reports[DAYS[3]]["decisions"] = [note(B, "未到期"+str(i), DAYS[3], revisit="2027-01-01") for i in range(1000)]

    def inspect(message, tool, tools):
        assert "最早一项" in message and '"price_response":' in message
        assert not any(s in message for s in ("旧题已停", "未到期999", "远期待核"))
        assert len(message.encode()) < len(json.dumps(reports[DAYS[3]]["decisions"], ensure_ascii=False).encode()) / 4
        props = next(t["function"]["parameters"]["properties"] for t in tools if t["function"]["name"] == "check_followups")
        assert set(props) >= {"view", "day", "subject", "hypothesis"}
        assert len(tool(subject="*")["plan"]) == 1002
        assert tool(subject="*", view="staged") == {"plan": []}
        assert len(tool(subject="*", view="waiting")["prior"]) == 1001
        assert len(tool(subject="*", view="waiting", day=DAYS[3])["prior"]) == 1000
        assert tool(subject=A, view="waiting", day=DAYS[3]) == {"prior": []}
        assert tool(subject=A, view="prior", hypothesis="远期待核")["prior"][0]["finding"] == "按合并范围核对远期待核"
        assert tool(subject=B, view="closed")["prior"][0]["day"] == DAYS[1]
        first, = tool(subject="*", view="due")["prior"]
        assert first["price_response"]["sessions"] == 3 and first["hypothesis"] == "最早一项"
        assert first["due"] == ["date"]
        for args in [dict(view="wrong"), dict(view=[]), dict(day=DAYS[1]), dict(view="due", day="bad"),
                     dict(view="prior", hypothesis=[]), dict(view="prior", day=None), dict(mode="closed")]:
            assert tool(subject=A, **args)["status"] == "invalid_request"

    report = run(tmp_path, reports, inspect)
    assert report["triggered"] == [A] and len(report["due_reviews"]) == 1


def test_many_due_can_all_be_reviewed_and_do_not_override_live_control(tmp_path):
    reports = snapshots(tmp_path)
    for r in reports.values():
        r["report"] = "公开资料"
    due = [note(A, "变化"+str(i), DAYS[1]) for i in range(700)]
    reports[DAYS[1]]["decisions"] = due
    reports[DAYS[2]]["decisions"] = [note(B, "合同", DAYS[2]), note(C, "订单", DAYS[2])]
    controls = {review.owner_key(due[5]): dict(state="paused", revision=1)}

    def inspect(message, tool, tools):
        assert message.count('"due_by_day":') == 1 and not message.count("变化699")
        assert '"date": 699' in message and '"date": 2' in message
        assert len(tool(subject="*", view="due", day=DAYS[1])["prior"]) == 699
        assert len(tool(subject="*", view="due")["prior"]) == 701
        assert tool(subject=A, view="prior", hypothesis="变化5")["prior"] == []
        controls[review.owner_key(due[-1])] = dict(state="taken_over", revision=3)
        assert tool(subject=A, view="prior", hypothesis="变化699")["prior"] == []
        assert len(tool(subject="*", view="due")["prior"]) == 700
        assert len(tool(subject="*")["plan"]) == 700
        assert {row["subject"] for row in tool(subject="*", view="due", day=DAYS[2])["prior"]} == {B, C}

    result = run(tmp_path, reports, inspect, controls)
    review.settle(dict(followup_controls=controls), {"followup_epoch": 2}, result)
    assert len(result["due_reviews"]) == 700


def test_prior_view_and_current_plan_diverge_safely_after_a_staged_close(tmp_path):
    reports = snapshots(tmp_path)
    for r in reports.values():
        r["report"] = "覆盖复查"
    reports[DAYS[1]]["decisions"] = [note(C, "合同", DAYS[1])]

    def inspect(message, tool, tools):
        assert tool(subject=C, view="due")["prior"][0]["day"] == DAYS[1]
        action = dict(subject=C, hypothesis="合同", action="close", parent=DAYS[1],
                      invalidate="续约", method="核对公告", finding="不再跟踪")
        assert tool("record_review", note=json.dumps(action))["status"] == "staged"
        assert tool(subject=C, view="due")["prior"][0]["action"] == "watch"
        assert tool(subject=C)["plan"][0]["action"] == "close"
        assert tool(subject="*", view="staged") == tool(subject=C)

    result = run(tmp_path, reports, inspect)
    assert result["decisions"][0]["action"] == "close"


def test_resuming_after_owner_intervention_rechecks_view_without_rewriting_receipt(tmp_path):
    reports = snapshots(tmp_path)
    for r in reports.values():
        r["report"] = "公开资料"
    target = note(A, "续约", DAYS[1])
    reports[DAYS[1]]["decisions"] = [target, note(A, "到账", DAYS[1])]
    controls = {}

    def stage(message, tool, tools):
        for name in ("续约", "到账"):
            action = dict(subject=A, hypothesis=name, action="watch", revisit="2026-04-24", parent=DAYS[1],
                          invalidate="终止订单", method="核查合同", finding="核查期内变化")
            assert tool("record_review", note=json.dumps(action))["status"] == "staged"
        assert tool("recall_action", index="0")["status"] == "staged"
        controls[review.owner_key(target)] = dict(state="paused", revision=3)
        inactive = tool("recall_action", index="0")
        assert inactive["status"] == "inactive" and "decision" not in inactive
        assert [x["hypothesis"] for x in tool(subject=A, view="staged")["plan"]] == ["到账"]

    first = run(tmp_path, reports, stage, controls)
    checkpoint = {k: first[k] for k in ("inputs", "snapshot_hash", "actions")}
    controls[review.owner_key(target)] = dict(state="active", revision=4)

    def resume(message, tool, tools):
        assert '"record_review", null, "inactive"' in message and "续约" not in message
        assert tool("recall_action", index="0")["status"] == "inactive"
        assert tool("recall_action", index="1")["decision"]["hypothesis"] == "到账"
        assert [n["hypothesis"] for n in tool(subject=A, view="prior")["prior"]] == ["到账"]
        assert [n["hypothesis"] for n in tool(subject=A, view="staged")["plan"]] == ["到账"]

    result = run(tmp_path, reports, resume, controls, checkpoint)
    review.settle(dict(followup_controls=controls), {"followup_epoch": 2}, result)
    assert result["actions"] == first["actions"] and result["actions"][0]["status"] == "staged"
    assert [n["hypothesis"] for n in result["decisions"]] == ["到账"]


def test_old_announcement_reopens_original_hypothesis_only_within_authorized_scope(tmp_path):
    reports = snapshots(tmp_path)
    for r in reports.values():
        r["report"] = "已核对"
    reports[DAYS[1]].update(decisions=[note(A, "签收", DAYS[1], revisit="2028-01-01")],
                            review_inputs={A: dict(notices=[])})
    reports[DAYS[2]].update(decisions=[note(B, "已撤销范围", DAYS[2])], benchmark_scope="old")
    reports[DAYS[3]].update(decisions=[note(C, "旧网络研究", DAYS[3])], live_web=True)
    article = "AN202601080000000011"
    add_notice(tmp_path, reports, article)

    def read(message, tool, tools):
        assert article in message
        prior, = tool(subject="*", view="prior")["prior"]
        assert prior["hypothesis"] == "签收" and prior["due"] == ["announcement"]
        assert prior["changes"][A]["notices"] == [article]
        assert prior["price_response"]["reason"] == "missing_session"
        assert all(tool(subject=code, view="due") == {"prior": []} for code in (B, C))

    report = run(tmp_path, reports, read)
    assert report["triggered"] == [A]
    assert report["due_reviews"][0]["reasons"] == ["announcement"]


def test_recovery_preserves_old_disclosure_receipt_but_rechecks_its_decisions(tmp_path, monkeypatch):
    reports = snapshots(tmp_path)
    for r in reports.values():
        r["report"] = "公开资料"
    key = A + "/pdf/AN202601090000000012"
    add_notice(tmp_path, reports, key.split("/")[-1])
    controls = {}
    target = note(A, "变更", DAYS[1])
    reports[DAYS[1]]["decisions"] = [target]

    def fetch(query, data, day, actions):
        assert query == key
        archive = [dict(first=2, last=2, text="交付有变")]
        body = dict(excerpt="原文", sections=1, sha256="b"*64, section_hash=native._hash(archive),
                    limitations=[], page_count=2)
        return dict(subject=A, tool=key.split("/", 1)[1], status="observed", as_of=day,
                    result=body, digest=native._hash(body), archive=archive)

    monkeypatch.setattr(discovery_sources, "fetch", fetch)
    old = {}

    def stage(message, tool, tools):
        assert tool("research_data", key=key)["status"] == "observed"
        for name in ("变更", "回款"):
            action = dict(subject=A, hypothesis=name, action="watch", revisit="2026-02-23",
                          invalidate="延期", method="核查合同", finding="核查变动", source=key,
                          parent=DAYS[1] if name == "变更" else None)
            assert tool("record_review", note=json.dumps(action))["status"] == "staged"
        original = tool("audit_disclosures", keys=[key])["entries"][key]
        assert len(original["decisions"]) == 2 and len(original["reads"]) == 1
        controls[review.owner_key(target)] = dict(state="taken_over", revision=3)
        old.update(original, decisions=[dict(action="watch", hypothesis="回款")])
        assert tool("recall_action", index="3")["entries"][key] == old
        assert tool("audit_disclosures", keys=[key])["entries"][key] == old

    first = run(tmp_path, reports, stage, controls)
    checkpoint = {k: first[k] for k in ("inputs", "snapshot_hash", "actions")}

    def resume(message, tool, tools):
        for i in ("3", "4"):
            assert tool("recall_action", index=i)["entries"][key] == old
        assert tool("audit_disclosures", keys=[key])["original"] == 4

    assert run(tmp_path, reports, resume, controls, checkpoint)["actions"] == first["actions"]
    damaged = deepcopy(checkpoint)
    del damaged["actions"][4]["excluded"]
    with pytest.raises(ValueError, match="公告复查回执不匹配"):
        run(tmp_path, reports, resume, controls, damaged)


def add_notice(tmp_path, reports, article):
    f = tmp_path / (DAYS[4]+".json")
    raw = json.loads(f.read_text())
    raw["data"]["notices"][article] = dict(codes=[dict(stock_code=A[:6])], title="合同进展",
                                              eiTime=DAYS[4]+" 16:00:00")
    raw["digest"] = native._hash(raw["data"])
    reports[DAYS[4]]["inputs"][1] = raw["digest"]
    f.write_text(json.dumps(raw))
