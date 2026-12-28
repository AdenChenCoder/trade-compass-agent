"""Paired owners read the same Bot book. No daily or account grants over the peer API."""
import re
from uuid import uuid4

from test_discovery_resident import at
from test_discovery_settings import change, cycle, mock_research
from test_discovery_worker import setup
from test_mobile_access import access, approve, pair  # noqa: F401

from trade_compass_agent.bots import discovery_review, discovery_settings
from trade_compass_agent.bots.runtime import BotSupervisor
from trade_compass_agent.mobile.peer import ROUTES


def test_pair_accept_feedback_pause_and_revoke(access, tmp_path, monkeypatch):  # noqa: F811
    _, _, _, mobile, local = access
    svc, cfg, args = setup(tmp_path)
    at(monkeypatch, args.start)
    mock_research(monkeypatch)
    discovery_settings.configure(svc, cfg, args.bot_id, change())
    sup = BotSupervisor(cfg, automatic=False, research_automatic=True)
    try:
        cycle(sup)
    finally:
        sup.stop()
    route = f"bots/{args.bot_id}/discovery"
    assert re.fullmatch(ROUTES["GET"], route)
    for extra in ("/settings", "/accounts", "/recovery", "/comparisons", "/work"):
        assert not any(re.fullmatch(p, route + extra) for p in ROUTES.values())
    path = "/mobile/v1/" + route
    secret, claim = pair(mobile, local)
    headers = {"Authorization": f"Bearer {secret}"}
    assert mobile.get(path, headers=headers).status_code == 403
    approve(local, claim)
    result = mobile.get(path, headers=headers).json()
    assert result == discovery_review.inbox(svc, args.bot_id)
    assert result == local.get("/api/" + route).json()
    report, = result["native_reviews"]
    for endpoint, payload in [
        ("feedback", dict(study_id=report["id"], reaction="useful")),
        ("control", dict(action="pause")),
    ]:
        assert re.fullmatch(ROUTES["POST"], route+"/"+endpoint)
        response = mobile.post(path+"/"+endpoint, json=dict(**payload, expected_revision=0,
                               request_id=uuid4().hex), headers=headers)
        assert response.status_code == 200, response.text
    after = local.get("/api/" + route).json()
    assert after["status"] == "paused" and after["native_reviews"][0]["feedback"]["reaction"] == "useful"
    assert mobile.get(path+"/accounts", headers=headers).status_code == 404
    local.delete(f"/api/mobile/devices/{claim['device_id']}")
    assert mobile.get(path, headers=headers).status_code == 401
    assert mobile.post(path+"/control", headers=headers, json=dict(action="resume", expected_revision=1,
                       request_id=uuid4().hex)).status_code == 401
    assert local.get("/api/" + route).json() == after
