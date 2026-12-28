"""Corrections target a publication. The previous review can be a different, quiet decision."""
from copy import deepcopy

import pytest

from test_discovery_native import _delivered_history
from test_discovery_settings import client
from trade_compass_agent.bots import discovery, discovery_delivery
from trade_compass_agent.bots.store import BotService


def test_same_issuer_different_assumptions_reopen_the_right_original(tmp_path, monkeypatch):
    _, cfg, bot = _delivered_history(tmp_path, monkeypatch)
    service = BotService(cfg.data_dir, cfg.memory_dir)
    messages = service.snapshot(bot, config=cfg)["messages"]
    response = client(monkeypatch, cfg).get(f"/bots/{bot}/discovery")
    assert response.status_code == 200
    current, prior = response.json()["native_reviews"]
    original, independent = prior["decisions"]
    corrected, = current["decisions"]
    assert original["id"] == messages[-1]["metadata"]["previous_study"]
    assert "links" not in independent
    assert corrected["links"] == [dict(relation="corrects", report_id=prior["id"], id=original["id"], day=prior["day"])]
    assert original["links"] == [dict(relation="corrected_by", report_id=current["id"],
                                      id=corrected["id"], day=current["day"])]
    book = discovery.history(service, bot)
    assert book["native_reviews"] == [current, prior]
    assert all("links" not in n for r in book["native_reports"] for n in r["decisions"])
    assert service.snapshot(bot, config=cfg)["messages"] == messages


def chain():
    rows = []
    for day, action in ((5, "alert"), (6, "watch"), (7, "watch"), (8, "correct")):
        n = dict(subject="行业样本", hypothesis="运价", day=f"2026-01-0{day}", action=action, id=f"d{day}",
                 parent=rows[-1]["day"] if rows else None)
        rows.append(dict(id=f"r{day}", day=n["day"], decisions=[n]))
    sent = dict(d5=dict(status="local", session="s", kind="update"),
                d8=dict(status="published", session="s", kind="correction", parent="d5"))
    return rows[::-1], sent


def links(reviews, history):
    saved = deepcopy(history)
    discovery_delivery.link_decisions(reviews, history)
    assert saved == history
    return {n["id"]: {t["relation"]: t["id"] for t in n.get("links", [])}
            for r in reviews for n in r["decisions"]}


def test_quiet_rechecks_between_two_local_messages_retain_both_paths():
    rows, receipts = chain()
    assert links(rows, receipts) == {
        "d5": {"next": "d6", "corrected_by": "d8"}, "d6": {"previous": "d5", "next": "d7"},
        "d7": {"previous": "d6", "next": "d8"}, "d8": {"previous": "d7", "corrects": "d5"},
    }


@pytest.mark.parametrize("change", [
    "other_session", "never_sent", "pending", "missing", "other_thesis", "orphan", "intervening", "wrong_parent",
    "wrong_kind", "same_day", "different_issuer",
])
def test_an_unconfirmed_or_unrelated_receipt_has_no_publication_link(change):
    rows, history = chain()
    middle = rows[1]["decisions"][0]
    if change == "other_session":
        history["d5"]["session"] = "private"
    elif change == "never_sent":
        history["d8"]["status"] = "withheld"
    elif change == "pending":
        history["d5"]["status"] = "pending"
    elif change == "missing":
        history.clear()
    elif change == "other_thesis":
        middle["hypothesis"] = "产量"
    elif change == "different_issuer":
        middle["subject"] = "另一行业"
    elif change == "orphan":
        rows.pop(2)
    elif change == "intervening":
        rows[2]["decisions"][0]["action"] = "alert"
        history["d6"] = history["d5"].copy()
    elif change == "wrong_parent":
        history["d8"]["parent"] = "d7"
    elif change == "wrong_kind":
        history["d8"]["kind"] = "update"
    elif change == "same_day":
        middle["day"] = middle["parent"]
    result = links(rows, history)
    assert "corrects" not in result["d8"] and "corrected_by" not in result["d5"]
    if change in ("different_issuer", "other_thesis", "same_day"):
        assert not result["d7"]
