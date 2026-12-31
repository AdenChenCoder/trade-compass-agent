"""Related updates have a reading order without merging evidence or follow-up authority."""
from types import SimpleNamespace
from uuid import uuid4
import json

import pytest

from test_discovery_settings import BotService, BotSupervisor, at, change, client, cycle, daily, mock_research, setup, worker
from trade_compass_agent.bots import discovery_delivery as delivery, discovery_review
from trade_compass_agent.bots.runtime import BotExecutor
from trade_compass_agent.evaluation import discovery_sources


@pytest.mark.parametrize("shape", [
    "single", "two", "interleaved", "different_condition", "different_method", "lost_ack", "withheld",
])
def test_native_series_reconciles_each_decision_and_never_assumes_ambiguous_control(tmp_path, monkeypatch, shape):
    service, cfg, args = setup(tmp_path)
    bid = args.bot_id
    at(monkeypatch, args.start)
    monkeypatch.setattr(delivery, "_today", lambda: str(args.start))
    daily.configure(service, cfg, bid, change(local_updates=True))

    def read(key, data, day, records):
        code, tool = key.split("/", 1)
        result = dict(excerpt=code+" 结算约定变更", sha256=worker.shadow._hash(code), page=1, through=1)
        return dict(subject=code, tool=tool, status="observed", as_of=day, result=result,
                    digest=worker.shadow._hash(result))

    count = 1 if shape == "single" else 4 if shape == "interleaved" else 2
    def research(execute):
        def use(tool, **values):
            return json.loads(execute(SimpleNamespace(name=tool, arguments=json.dumps(values))))
        for i in range(count):
            code = f"00000{i+1}.SZ"
            key = code + f"/pdf/AN20260106123456789{i}"
            assert use("research_data", key=key)["status"] == "observed"
            other = shape == "interleaved" and i%2 == 1
            note = dict(subject=code, action="alert", finding=f"合约金额变化 {i}", source=key,
                        hypothesis="付款安排" if other else "订单变更", method="核对付现" if other else "核对原件",
                        invalidate="安排撤回", revisit=str(args.end))
            if i and shape == "different_method":
                note["method"] = "对照往期"
            if i and shape == "different_condition":
                note["revisit"] = "2026-03-31"
            assert use("record_review", note=json.dumps(note))["status"] == "staged"

    monkeypatch.setattr(discovery_sources, "fetch", read)
    calls = mock_research(monkeypatch, research)
    supervisor = BotSupervisor(cfg, automatic=False, research_automatic=True)
    with monkeypatch.context() as held:
        held.setattr(delivery, "drain", lambda *a, **kw: None)
        try:
            cycle(supervisor)
        finally:
            supervisor.stop()
    assert len(calls) == 1
    if shape == "withheld":
        first = discovery_review.inbox(service, bid)["native_reviews"][0]["decisions"][0]
        discovery_review.control_research(service, bid, discovery_review.ResearchControl(
            action="takeover", expected_revision=0, request_id=uuid4().hex, study_id=first["id"]))
    if shape == "lost_ack":
        send = service._materialize_publication

        def crash(*a, **kw):
            send(*a, **kw)
            raise OSError("lost SQL acknowledgement")
        monkeypatch.setattr(service, "_materialize_publication", crash)
        with pytest.raises(OSError):
            delivery.drain(service, bid, notify=False)
    fresh = BotService(cfg.data_dir, cfg.memory_dir)
    delivery.drain(fresh, bid, notify=False)
    delivery.drain(fresh, bid, notify=False)
    api = client(monkeypatch, cfg)
    base = f"/bots/{bid}"
    records = api.get(base).json()["messages"]
    review, = api.get(base+"/discovery").json()["native_reviews"]
    rows = review["decisions"]
    if shape == "withheld":
        assert len(records) == 1 and len(rows) == 2 and rows[0]["delivery"] == "withheld"
        assert "000001.SZ" not in json.dumps(records) and "合约金额变化 0" not in json.dumps(records, ensure_ascii=False)
        assert records[0]["message_id"] == "research-"+rows[1]["id"]
        executor = BotExecutor(cfg, fresh)
        monkeypatch.setattr(executor, "_review_user_request", lambda *a, **kw: dict(kind="pause", hypothesis=None))
        assert api.post(base+"/messages", json=dict(request_id=uuid4().hex, content="暂停这条")).status_code == 202
        executor.execute(fresh.claim("coordinate", config=cfg))
        decisions = api.get(base+"/discovery").json()["native_reviews"][0]["decisions"]
        assert [n["control"]["state"] for n in decisions] == ["taken_over", "paused"]
        return
    assert len(records) == count == len(rows)
    for message, row in zip(records, rows, strict=True):
        assert row["delivery"] == "local" and message["message_id"] == "research-"+row["id"]
        assert message["metadata"]["discovery_study"] == review["id"]
        assert row["finding"] in message["content"] and row["source_name"] in message["content"]
    grouped = [m["metadata"].get("research_series") for m in records]
    if shape in ("single", "different_condition", "different_method"):
        assert grouped == [None]*count
        return
    assert all(grouped)
    assert len({g["id"] for g in grouped}) == count//2
    assert [g["subject"] for g in grouped] == [r["subject"] for r in rows]
    assert [g["finding"] for g in grouped] == [r["finding"] for r in rows]
    assert grouped[0]["id"] == grouped[count//2]["id"]
    executor = BotExecutor(cfg, fresh)
    monkeypatch.setattr(executor, "_review_user_request", lambda *a, **kw: dict(kind="pause", hypothesis=None))

    def send_chat(text):
        answer = api.post(base+"/messages", json=dict(request_id=uuid4().hex, content=text))
        assert answer.status_code == 202
        executor.execute(fresh.claim("coordinate", config=cfg))
        return [r["control"]["state"] for r in api.get(base+"/discovery").json()["native_reviews"][0]["decisions"]]
    assert send_chat("这条先暂停") == ["active"]*count
    assert "哪一条" in api.get(base).json()["messages"][-1]["content"]
    assert send_chat("请暂停 000001.SZ 的跟踪") == ["paused"]+["active"]*(count-1)
    assert not (cfg.data_dir/"notifications.jsonl").exists()


@pytest.mark.parametrize("change", [dict(action="correct"), dict(parent="2026-01-05"),
                                    dict(members=["a","b"]), dict(reminder={"until": "20:30"}),
                                    dict(benchmark="b"), dict(hypothesis=None), dict(native=False)])
def test_sensitive_updates_stay_separate(change):
    example = dict(native=True, status="current", report_id="r", day="2026-01-06", action="alert",
                   method="对照", invalidate="协议取消", hypothesis="协议变动", subject="a",
                   finding="合同被修订", evidence=dict(status="observed"))
    assert not delivery._series([example, dict(dict(example,subject="b"), **change)])
