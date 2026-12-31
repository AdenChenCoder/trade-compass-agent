"""Index associations and company issuers can use the same six digits in one listing."""
from copy import deepcopy
from datetime import date
import json

import pytest

from test_discovery_worker import public_feed
from trade_compass_agent.data import announcements
from trade_compass_agent.evaluation import discovery_competition as competition, discovery_tracking as tracking
from trade_compass_agent.evaluation import discovery_method_audit as audit, discovery_native as native
from trade_compass_agent.evaluation.agent_research import _hash


@pytest.mark.parametrize("kinds,market,code,valid", [
    ("Index", "1", "000020", False), ("Index", "0", "000020", False), ("A,SHA", "1", "000020", False),
    ("A,SZA", "0", "000020", True), ("A,SZA", 1, "000020", False), ("INV", "1", "600005", True),
    ("A,KCB,SHA", 1, "688000", True), ("A,CYB", "0", "301000", True), ("A,BJA", "0", "920008", True),
    ("A,CYB", "0", "920008", False), ("A", "0", "300000", True), ("SB", "0", "870002", False),
    ("Fund", "0", "000020", False), ("A,SHA", "0", "000020", False), ("Index,A", "0", "000020", False),
])
def test_issuer_requires_matching_instrument_and_exchange(kinds, market, code, valid):
    issuer = dict(stock_code=code, ann_type=kinds, market_code=market)
    assert (code in announcements.equity_issuers([issuer, {}, None])) is valid


def notice():
    return dict(art_code="AN"+"1"*18, title="两家公司签署联合供应协议", eiTime="2026-01-06 18:00:00",
                notice_date="2026-01-06", columns=[dict(column_name="公开披露", column_code="001002004002")],
                codes=[dict(stock_code="000001", ann_type="Index", market_code="1"),
                       dict(stock_code="000002", ann_type="A,SZA", market_code="0"),
                       dict(stock_code="000002", ann_type="INV", market_code="0"), dict(stock_code="000003")])


def test_disclosure_identity_controls_both_catalogues_and_read_permission(monkeypatch):
    row = notice()
    def page(*a, **kw):
        return dict(page_index=1, page_size=kw["size"], total_hits=1, list=[row])
    monkeypatch.setattr(tracking, "announcement_page", page)
    monkeypatch.setattr(announcements, "announcement_page", page)
    day = date(2026, 1, 6)
    with pytest.raises(ValueError, match="unbound"):
        tracking.catalogue("000001.SZ", day)
    with pytest.raises(announcements.AnnouncementGap, match="unverified"):
        announcements.recent_announcements("000001", since=day, today=day)
    assert tracking.catalogue("000002.SZ", day)["articles"][0][0] == row["art_code"]
    assert announcements.recent_announcements("000003", since=day, today=day)[0].title == row["title"]


def test_fresh_snapshot_legacy_audit_and_checkpoint_have_separate_provenance(tmp_path):
    rows = [public_feed(date(2026, 1, i), date(2025, 9, 30)) for i in [5, 6]]
    previous, now = rows
    previous.update(captured="2026-01-05T20:00:00+08:00")
    previous["market"]["000002.SZ"]["SECURITY_NAME_ABBR"] = "当时名称"
    now.update(captured="2026-01-07T20:00:00+08:00")
    now["market"]["000002.SZ"]["SECURITY_NAME_ABBR"] = "后来的名称"
    disclosed = notice()
    now["notices"][disclosed["art_code"]] = disclosed
    for frame in rows:
        (tmp_path / (frame["day"]+".json")).write_text(json.dumps(dict(data=frame, digest=_hash(frame))))
    inputs = [_hash(x) for x in rows]
    packet = dict(day=now["day"], market=dict(before=previous["day"], receipts=inputs), summaries={"行业": []})
    cats = {}
    data = native.snapshot(tmp_path, packet, dict(receipts=inputs), categories=cats)
    assert data["000002.SZ"]["today"]["SECURITY_NAME_ABBR"] == "000002.SZ"
    assert data["000002.SZ"]["previous"]["SECURITY_NAME_ABBR"] == "当时名称"
    assert not data["000001.SZ"]["notices"] and len(data["000002.SZ"]["notices"]) == 1
    assert len(data["000003.SZ"]["notices"]) == 1 and len(cats["公开披露"]) == 2
    flags = competition.filings(now, {"行业": data.keys()})["行业"]
    assert not flags["000001.SZ"] and flags["000002.SZ"] == flags["000003.SZ"] == ["flash"]
    # Rebuild the exact pre-upgrade projection for a previously saved program, never for a new run.
    old = deepcopy(data)
    for code, item in old.items():
        for k, frame in zip(("previous", "today"), rows, strict=True):
            item[k]["SECURITY_NAME_ABBR"] = frame["market"][code].get("SECURITY_NAME_ABBR")
    old["000001.SZ"]["notices"] = old["000002.SZ"]["notices"].copy()
    old["000002.SZ"]["notices"] *= 2
    code = "print(len(data))"
    record = dict(day=now["day"], before=previous["day"], boards=["行业"], snapshot_hash=_hash(old), inputs=inputs,
                  actions=[dict(code=code, evidence_hash=_hash({}), request_hash=_hash(["run_python", dict(code=code), 0]))])
    assert audit.original_inputs(tmp_path, record, 0) == (old, {})
    checkpoint = dict(snapshot_hash=record["snapshot_hash"])
    assert native.snapshot(tmp_path, packet, dict(receipts=inputs, native_checkpoint=checkpoint)) == old
    assert native.snapshot(tmp_path, packet, dict(receipts=inputs)) == data
    with pytest.raises(ValueError, match="历史样本已改变"):
        audit.original_inputs(tmp_path, dict(record, snapshot_hash="changed"), 0)
    with pytest.raises(ValueError, match="恢复资料版本"):
        native.snapshot(tmp_path, packet, dict(receipts=inputs, native_checkpoint=dict(snapshot_hash="changed")))
