from datetime import date
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("audit", Path(__file__).parents[1]/"scripts/discovery_peer_audit.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.mark.parametrize("change,reason", [
    ({}, "needs_driver_review"),
    ({"PARENT_NETPROFIT": 10}, "quarter_not_stronger"),
    ({"MGJYXJJE": 0}, "nonpositive_ytd_cash"),
    ({"MGJYXJJE": None}, "peer_missing_metric"),
    ({"EITIME": "2026-12-10"}, "peer_missing_or_late"),
    ({"SJLTZ": 10}, "peer_changed_snapshot"),
    ({"SECUCODE": "X"}, "peer_missing_or_late"),
])
def test_same_period_growth_does_not_imply_sustained_profit(change, reason):
    context = dict(day="2026-12-10", positions={"A": dict(hurdles={"B": dict(peer={"pe": 10}, held={"pe": 15})})})
    panel = {}
    for year in (2025, 2026):
        for month in (6, 9):
            end = date(year, month, 30)
            data = {}
            for i, code in enumerate("AB"):
                data[code] = dict(SECUCODE=code, REPORTDATE=str(end), NOTICE_DATE=str(end),
                                  UPDATE_DATE=str(end), EITIME=str(end), YSTZ=i, SJLTZ=i, MGJYXJJE=1,
                                  PARENT_NETPROFIT=5 if month == 6 else 10+i*(year-2025))
            if end == date(2026, 9, 30):
                data["B"].update(change)
            panel[end] = dict(data=data, digest=module._hash(data))
    snapshot = dict(day=context["day"], period=str(end), finance={c: {"YSTZ": i, "SJLTZ": i} for i, c in enumerate("AB")})
    assert module.audit(context, snapshot, panel) == {"peers": 1, reason: 1}
    panel[end]["data"]["B"]["SJLTZ"] = 100
    with pytest.raises(ValueError, match="changed panel"):
        module.audit(context, snapshot, panel)
