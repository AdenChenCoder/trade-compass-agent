from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import time

import pytest
from fastapi.testclient import TestClient

from trade_compass_agent.domain import AccountKind, PaperTrade
from trade_compass_agent.ops.audit import JsonAuditLog
from trade_compass_agent.portfolio import JsonPaperPortfolio


def _get(client: TestClient, path: str) -> dict | list:
    response = client.get(path)
    assert response.status_code == 200, f"GET {path} -> {response.status_code}: {response.text[:200]}"
    return response.json()


def test_market_pulse(client: TestClient) -> None:
    body = _get(client, "/api/market-pulse")
    assert {"timestamp", "provider_name", "sectors", "limit_up", "notes"} <= body.keys()
    assert isinstance(body["sectors"], list)


def test_bars(client: TestClient) -> None:
    body = _get(client, "/api/bars?symbol=600519&timeframe=1d&limit=30")
    assert body["symbol"] == "600519"
    assert body["timeframe"] == "1d"
    assert body["limit"] == 30
    assert isinstance(body["bars"], list) and body["bars"]
    assert {"symbol", "timestamp", "open", "high", "low", "close", "volume"} <= body["bars"][0].keys()


def test_forecast_missing_dependency_is_structured_503(
    client: TestClient,
    monkeypatch,
) -> None:
    from trade_compass_agent.data import kronos_adapter

    monkeypatch.setattr(kronos_adapter, "is_kronos_available", lambda: False)
    response = client.get("/api/forecast?symbol=600519&horizon=5")

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["code"] == "forecast_unavailable"
    assert detail["message"] == "预测引擎尚未安装。"
    assert "trade-compass-agent[forecast]==" in detail["recovery"]["command"]
    assert "pip install -e" not in detail["recovery"]["command"]
    assert detail["recovery"]["restart_required"] is True


def test_forecast_insufficient_history_is_structured_422(
    client: TestClient,
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from trade_compass_agent.data import kronos_adapter
    from trade_compass_agent.web import api as web_api

    monkeypatch.setattr(kronos_adapter, "is_kronos_available", lambda: True)
    monkeypatch.setattr(
        web_api,
        "_stack",
        lambda: SimpleNamespace(
            provider=SimpleNamespace(get_bars=lambda *args, **kwargs: [])
        ),
    )
    response = client.get("/api/forecast?symbol=600519&horizon=5")

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "insufficient_history"


def test_forecast_failure_hides_internal_exception(
    client: TestClient,
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from trade_compass_agent.data import kronos_adapter
    from trade_compass_agent.web import api as web_api

    def fail_forecast(*args, **kwargs):
        raise RuntimeError("private path /tmp/model")

    bars = [SimpleNamespace(close=100.0) for _ in range(30)]
    monkeypatch.setattr(kronos_adapter, "is_kronos_available", lambda: True)
    monkeypatch.setattr(kronos_adapter, "forecast_kline", fail_forecast)
    monkeypatch.setattr(
        web_api,
        "_stack",
        lambda: SimpleNamespace(
            provider=SimpleNamespace(get_bars=lambda *args, **kwargs: bars)
        ),
    )
    response = client.get("/api/forecast?symbol=600519&horizon=5")

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail["code"] == "forecast_failed"
    assert "private path" not in detail["message"]
    assert "/tmp/model" not in response.text


def test_forecast_provider_failure_is_structured_and_sanitized(
    client: TestClient,
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from trade_compass_agent.data import kronos_adapter
    from trade_compass_agent.web import api as web_api

    def fail_bars(*args, **kwargs):
        raise RuntimeError("private provider path /tmp/provider")

    monkeypatch.setattr(kronos_adapter, "is_kronos_available", lambda: True)
    monkeypatch.setattr(
        web_api,
        "_stack",
        lambda: SimpleNamespace(provider=SimpleNamespace(get_bars=fail_bars)),
    )

    response = client.get("/api/forecast?symbol=600519&horizon=5")

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail["code"] == "forecast_failed"
    assert "/tmp/provider" not in response.text


def test_forecast_rejects_mismatched_result_lengths(
    client: TestClient,
    monkeypatch,
) -> None:
    from datetime import datetime
    from types import SimpleNamespace

    from trade_compass_agent.data import kronos_adapter
    from trade_compass_agent.web import api as web_api

    bars = [SimpleNamespace(close=100.0) for _ in range(30)]
    result = SimpleNamespace(
        model_id="NeoQuasar/Kronos-small",
        lookback_used=30,
        horizon=2,
        mean_bars=[
            SimpleNamespace(
                timestamp=datetime(2026, 8, 5),
                open=100.0,
                high=102.0,
                low=99.0,
                close=101.0,
                volume=5000.0,
            ),
        ],
        confidence_upper=[],
        confidence_lower=[99.0],
    )
    monkeypatch.setattr(kronos_adapter, "is_kronos_available", lambda: True)
    monkeypatch.setattr(kronos_adapter, "forecast_kline", lambda **kwargs: result)
    monkeypatch.setattr(
        web_api,
        "_stack",
        lambda: SimpleNamespace(
            provider=SimpleNamespace(get_bars=lambda *args, **kwargs: bars)
        ),
    )

    response = client.get("/api/forecast?symbol=600519&horizon=2")

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "forecast_failed"


def test_forecast_success_reports_quality_and_parameters(
    client: TestClient,
    monkeypatch,
) -> None:
    from datetime import datetime
    from types import SimpleNamespace

    from trade_compass_agent.data import kronos_adapter
    from trade_compass_agent.web import api as web_api

    bars = [SimpleNamespace(close=100.0) for _ in range(60)]
    result = SimpleNamespace(
        model_id="NeoQuasar/Kronos-mini",
        lookback_used=60,
        horizon=2,
        mean_bars=[
            SimpleNamespace(
                timestamp=datetime(2026, 8, 5),
                open=100.0,
                high=102.0,
                low=99.0,
                close=101.0,
                volume=5000.0,
            ),
            SimpleNamespace(
                timestamp=datetime(2026, 8, 6),
                open=101.0,
                high=103.0,
                low=100.0,
                close=102.0,
                volume=5100.0,
            ),
        ],
        confidence_upper=[102.0, 103.0],
        confidence_lower=[99.0, 100.0],
    )
    monkeypatch.setattr(kronos_adapter, "is_kronos_available", lambda: True)
    monkeypatch.setattr(kronos_adapter, "forecast_kline", lambda **kwargs: result)
    monkeypatch.setattr(
        web_api,
        "_stack",
        lambda: SimpleNamespace(
            provider=SimpleNamespace(get_bars=lambda *args, **kwargs: bars)
        ),
    )

    response = client.get(
        "/api/forecast?symbol=600519&horizon=2&model_size=mini&sample_count=3&lookback=60"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["quality_status"] == "experimental"
    assert body["parameters"] == {
        "horizon": 2,
        "model_size": "mini",
        "sample_count": 3,
        "lookback": 60,
    }


def test_events(client: TestClient) -> None:
    body = _get(client, "/api/events?symbol=600519&limit=3")
    assert body["symbol"] == "600519"
    assert isinstance(body["events"], list)


def test_workflow_api_prefers_v2_assets(client: TestClient) -> None:
    workflows = _get(client, "/api/workflows")
    by_id = {item["id"]: item for item in workflows}

    assert by_id["morning_plan"]["asset_version"] == 2
    assert by_id["morning_plan"]["steps"]

    detail = _get(client, "/api/workflows/morning_plan")
    assert detail["asset_version"] == 2
    step_types = [step["type"] for step in detail["steps"]]
    assert "tool" in step_types
    assert "workflow" in step_types

    validation = _get(client, "/api/workflows/morning_plan/validation")
    assert validation["ok"] is True
    assert any(item["name"] == "steps" and item["ok"] for item in validation["checks"])
    assert any(item["name"] == "output_schema_schema" and item["ok"] for item in validation["checks"])


def test_portfolio_get_empty(client: TestClient) -> None:
    body = _get(client, "/api/portfolio")
    assert {"accounts", "positions_by_account", "trades", "realized_trades", "costs"} <= body.keys()
    assert body["trades"] == []


@pytest.mark.parametrize("damage", [None, "missing", "malformed", "array", "bad-entry", "bad-snapshot", "unreadable"])
def test_portfolio_get_preserves_ledger_when_signal_recovery_metadata_is_unavailable(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, damage: str | None,
) -> None:
    ledger = tmp_path / "data" / "paper_trades.jsonl"
    portfolio = JsonPaperPortfolio(ledger)
    portfolio.record(PaperTrade(
        symbol="600519", account=AccountKind.SHORT_STOCK, side="buy", quantity=200,
        price=10, timestamp=datetime(2026, 11, 24, 10), reason="buy",
        trade_id="buy-linked", signal_id="signal-1", signal_attribution="migrated_historical",
    ))
    portfolio.record(PaperTrade(
        symbol="600519", account=AccountKind.SHORT_STOCK, side="sell", quantity=100,
        price=11, timestamp=datetime(2026, 11, 25, 10), reason="sell", trade_id="sell",
    ))

    # Simulate an older writer retaining the ID while removing the newer metadata fields.
    buy, sell = ledger.read_text().splitlines()
    old_buy = json.loads(buy)
    del old_buy["signal_attribution"]
    ledger.write_text(f"{json.dumps(old_buy)}\n{sell}\n")
    sidecar = portfolio.signal_metadata_path
    contents = {
        "malformed": b'{"unfinished":', "array": b"[]", "bad-entry": b'{"buy-linked": []}',
        "bad-snapshot": b'{"buy-linked": {"signal_id": "signal-1", "execution_signal": {"rating": "other"}}}',
    }
    if damage in contents:
        sidecar.write_bytes(contents[damage])
    elif damage == "missing":
        sidecar.unlink()
    elif damage == "unreadable":
        read_text = Path.read_text

        def deny_sidecar(path, *args, **kwargs):
            if path == sidecar:
                raise PermissionError("denied recovery metadata")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", deny_sidecar)
    before = ledger.read_bytes(), sidecar.read_bytes() if sidecar.exists() else None

    result = _get(client, "/api/portfolio")
    assert len(result["trades"]) == 2
    assert result["positions_by_account"]["short_stock"][0]["quantity"] == 100
    recovered = JsonPaperPortfolio(ledger).trades[0]
    assert recovered.signal_id == "signal-1"
    assert recovered.signal_attribution == ("migrated_historical" if damage is None else None)
    assert recovered.execution_signal is None
    assert (ledger.read_bytes(), sidecar.read_bytes() if sidecar.exists() else None) == before
    if damage in {"malformed", "array", "unreadable"}:
        assert "Signal recovery metadata unavailable" in caplog.text


def test_portfolio_trade_valid_and_invalid(client: TestClient) -> None:
    valid_payload = {
        "symbol": "600519",
        "account": "short_stock",
        "side": "buy",
        "quantity": 100,
        "price": 10.0,
        "reason": "api test",
    }
    response = client.post("/api/portfolio/trades", json=valid_payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert {"accounts", "trades"} <= body.keys()
    assert len(body["trades"]) == 1
    assert body["trades"][0]["symbol"] == "600519"
    assert body["trades"][0]["account"] == "short_stock"
    assert body["trades"][0]["trade_id"]
    assert body["trades"][0]["price_source"] == "user_confirmed"

    invalid_payload = dict(valid_payload, quantity=37)
    invalid_response = client.post("/api/portfolio/trades", json=invalid_payload)
    # Lot size no longer enforced at OMS — odd quantities are accepted
    assert invalid_response.status_code == 200


def test_account_identity_and_invalid_updates_preserve_holdings(client: TestClient) -> None:
    assert client.post("/api/accounts", json={
        "kind": "etf_rotation", "name": "重复 ETF", "capital": 100_000,
    }).status_code == 400
    created = client.post("/api/accounts", json={
        "kind": "long_term", "name": "长线", "capital": 100_000,
    })
    assert created.status_code == 200
    account_id = created.json()["id"]
    trade = {"symbol": "510300", "account": "long_term", "side": "buy", "quantity": 100, "price": 10}
    assert client.post("/api/portfolio/trades", json=trade).status_code == 200
    assert client.delete(f"/api/accounts/{account_id}").status_code == 400

    assert client.put(f"/api/accounts/{account_id}", json={"kind": "invalid_kind"}).status_code == 400
    assert client.put(f"/api/accounts/{account_id}", json={"kind": "mixed"}).status_code == 400
    accounts = _get(client, "/api/accounts")
    assert next(item for item in accounts if item["id"] == account_id)["used"] == 1000

    assert client.delete("/api/accounts/etf_rotation").status_code == 200
    absent = dict(trade, account="etf_rotation")
    assert client.post("/api/portfolio/trades", json=absent).status_code == 400


def test_audit_listing_and_lookup(client: TestClient, tmp_path) -> None:
    audit_path = tmp_path / "data" / "audit.jsonl"
    audit = JsonAuditLog(audit_path)
    event = audit.record(
        "recommendation",
        "600519 observe",
        payload={"symbol": "600519"},
    )
    listing = _get(client, "/api/audit?limit=10")
    assert isinstance(listing, list)
    assert any(item["id"] == event.id for item in listing)

    detail = _get(client, f"/api/audit/{event.id}")
    assert detail["id"] == event.id
    assert detail["event_type"] == "recommendation"

    missing = client.get("/api/audit/does-not-exist")
    assert missing.status_code == 404


def test_rules_crud(client: TestClient) -> None:
    listing = _get(client, "/api/rules")
    assert {"content", "entries", "version", "chars_used", "limit"} <= listing.keys()
    assert "document" not in listing
    assert listing["entries"] == []

    create_response = client.post(
        "/api/rules/entries",
        headers={"If-Match": listing["version"]},
        json={"text": "API smoke rule"},
    )
    assert create_response.status_code == 200, create_response.text
    entries = create_response.json()["entries"]
    assert len(entries) == 1
    entry_id = entries[0]["id"]
    assert create_response.headers["x-rules-version"]

    update_response = client.patch(
        f"/api/rules/entries/{entry_id}",
        headers={"If-Match": create_response.json()["version"]},
        json={"text": "updated § smoke rule"},
    )
    assert update_response.status_code == 200, update_response.text
    assert len(update_response.json()["entries"]) == 1
    assert update_response.json()["entries"][0]["id"] == entry_id
    assert update_response.json()["entries"][0]["text"] == "updated § smoke rule"

    assert client.put("/api/rules", json={"content": "retired"}).status_code in {404, 405}

    delete_response = client.delete(
        f"/api/rules/entries/{entry_id}",
        headers={"If-Match": update_response.json()["version"]},
    )
    assert delete_response.status_code == 200, delete_response.text
    assert delete_response.json()["entries"] == []

    assert client.post("/api/rules/propose", json={}).status_code in {404, 405}
    assert client.post("/api/rules/approve", json={}).status_code in {404, 405}


def test_memory_pin_and_forget_api(client: TestClient) -> None:
    text = "用户确认固定的交易纪律"

    pin_response = client.post("/api/memory/memory/pin", json={"content": text})
    assert pin_response.status_code == 200, pin_response.text
    pinned = pin_response.json()["entries"][0]
    assert pinned["text"] == text
    assert pinned["source"] == "user_pin"
    assert pinned["confidence"] == 1.0
    assert pinned["status"] == "active"

    forget_response = client.post("/api/memory/memory/forget", json={"content": "用户确认固定"})
    assert forget_response.status_code == 200, forget_response.text
    forgotten = forget_response.json()["entries"][0]
    assert forgotten["text"] == text
    assert forgotten["status"] == "archived"
    assert forgotten["confidence"] == 1.0  # retirement preserves recorded confidence


def test_jobs_listing_and_run(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(
        "trade_compass_agent.runtime.workflows.engine.run_workflow_asset_by_id",
        lambda *args, **kwargs: {"analysis": "归档验收报告", "workflow_id": "postmarket_archive"},
    )
    jobs = _get(client, "/api/jobs")
    assert isinstance(jobs, list)
    job_ids = {job["id"] for job in jobs}
    assert job_ids == {"premarket", "morning_plan", "close", "eod_review", "postmarket", "weekly", "autonomous_trading"}
    for job in jobs:
        assert "delivery_channels" in job
        assert isinstance(job["delivery_channels"], list)

    premarket_detail = _get(client, "/api/jobs/premarket")
    assert premarket_detail["workflow_id"] == "premarket_briefing"
    assert premarket_detail["steps"] == []
    postmarket_detail = _get(client, "/api/jobs/postmarket")
    assert postmarket_detail["workflow_id"] == "postmarket_archive"
    assert postmarket_detail["steps"] == []

    patched = client.patch(
        "/api/jobs/eod_review",
        json={"delivery_channels": ["web_log", "feishu"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["delivery_channels"] == ["web_log", "feishu"]

    jobs_after = _get(client, "/api/jobs")
    eod = next(j for j in jobs_after if j["id"] == "eod_review")
    assert eod["delivery_channels"] == ["web_log", "feishu"]

    run_response = client.post("/api/jobs/postmarket/run")
    assert run_response.status_code == 200, run_response.text
    run_body = run_response.json()
    assert run_body["job_id"] == "postmarket"
    assert run_body["id"] and run_body["status"] in {"running", "completed"}
    deadline = time.monotonic() + 5
    while run_body["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.01)
        run_body = _get(client, f"/api/jobs/runs/{run_body['id']}")
    assert run_body["status"] == "completed"

    runs = _get(client, "/api/jobs/runs?limit=5")
    assert isinstance(runs, list) and runs
    assert runs[0]["job_id"] == "postmarket"

    missing = client.post("/api/jobs/unknown-job/run")
    assert missing.status_code == 404


def test_job_runs_hide_internal_without_hiding_autonomous_or_custom(
    client: TestClient,
    tmp_path: Path,
) -> None:
    from trade_compass_agent.ops.prompt_jobs import PromptJobStore
    from trade_compass_agent.ops.run_store import SqliteRunStore

    db_path = tmp_path / "data" / "scheduler.db"
    store = SqliteRunStore(db_path)
    custom = PromptJobStore(db_path).create(
        name="自建检查",
        prompt="检查持仓",
        schedule="trading_day 10:00",
    )

    def completed_run(job_id: str):
        run = store.create_run(job_id)
        store.start_run(run)
        store.complete_run(run, message=job_id)
        return run

    completed_run("premarket")
    autonomous = completed_run("autonomous_trading")
    custom_run = completed_run(f"custom:{custom.id}")
    internal = completed_run("background-review")

    visible = _get(client, "/api/jobs/runs?limit=2")
    assert [run["id"] for run in visible] == [custom_run.id, autonomous.id]
    assert all(run["job_id"] != "background-review" for run in visible)

    assert _get(client, "/api/jobs/runs?job_id=background-review") == []
    internal_runs = _get(
        client,
        "/api/jobs/runs?job_id=background-review&include_internal=true",
    )
    assert [run["id"] for run in internal_runs] == [internal.id]

    detail = _get(client, f"/api/jobs/runs/{internal.id}")
    assert detail["job_id"] == "background-review"

    assert client.delete(f"/api/jobs/custom/{custom.id}").status_code == 200
    after_delete = _get(client, "/api/jobs/runs?limit=2")
    assert [run["id"] for run in after_delete] == [custom_run.id, autonomous.id]
    assert [run["id"] for run in _get(client, f"/api/jobs/runs?job_id=custom:{custom.id}")] == [custom_run.id]


def test_custom_jobs_crud_and_route_order(client: TestClient) -> None:
    created = client.post(
        "/api/jobs/custom",
        json={
            "name": "测试任务",
            "prompt": "输出 hello",
            "schedule": "trading_day 10:00",
            "delivery_channels": ["web_log", "feishu"],
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    job_id = body["id"]
    assert body["delivery_channels"] == ["web_log", "feishu"]

    listed = _get(client, "/api/jobs/custom")
    assert any(item["id"] == job_id for item in listed)

    patched = client.patch(
        f"/api/jobs/custom/{job_id}",
        json={"delivery_channels": ["web_log", "weixin"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["delivery_channels"] == ["web_log", "weixin"]

    deleted = client.delete(f"/api/jobs/custom/{job_id}")
    assert deleted.status_code == 200


def test_notifications(client: TestClient, monkeypatch) -> None:
    import time
    monkeypatch.setattr(
        "trade_compass_agent.runtime.workflows.engine.run_workflow_asset_by_id",
        lambda *args, **kwargs: {"analysis": "通知流程验收报告", "workflow_id": "close_check"},
    )
    response = client.post("/api/jobs/close/run")
    assert response.status_code == 200
    body: list = []
    for _ in range(10):
        body = _get(client, "/api/notifications?limit=5")
        if body:
            break
        time.sleep(0.5)
    assert isinstance(body, list)
    assert body, "expected at least one notification after running a job"
    assert {"channel", "title", "message", "severity"} <= body[0].keys()
    assert "通知流程验收报告" in body[0]["message"]


def test_config_watchlists(client: TestClient) -> None:
    body = _get(client, "/api/config/watchlists")
    assert {"stocks", "etfs", "mid_term"} <= body.keys()
    assert body["stocks"], "watchlist should not be empty under default config"


def test_scheduler_config_get_and_patch(client: TestClient, tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "scheduler-test.yaml"
    config_path.write_text(
        "scheduler:\n  enabled: true\n  premarket_time: \"08:50\"\n  close_time: \"15:10\"\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TRADE_COMPASS_CONFIG", str(config_path))
    from trade_compass_agent.config import invalidate_config_cache

    invalidate_config_cache()

    body = _get(client, "/api/config/scheduler")
    assert body["enabled"] is True
    assert body["premarket_time"] == "08:50"

    patch = client.patch("/api/config/scheduler", json={"premarket_time": "08:55"})
    assert patch.status_code == 200, patch.text
    patched = patch.json()
    assert patched["config"]["premarket_time"] == "08:55"
    assert "message" in patched

    invalid = client.patch("/api/config/scheduler", json={"premarket_time": "invalid"})
    assert invalid.status_code == 422


def test_decisions_curate_and_reflect(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    from trade_compass_agent.memory.decision_store import DecisionStore

    calls = []
    def reflect(system, user):
        calls.append((system, user))
        return "冻结样本的复盘结果"
    monkeypatch.setattr("trade_compass_agent.web.api._decision_llm_call", lambda _: reflect)
    data_dir = tmp_path / "data"
    store = DecisionStore(data_dir)
    d = store.store_decision(symbol="600549", side="buy", quantity=100, price=90.0, account="short_stock", reasoning="板块强势")
    store.resolve(symbol="600549", account="short_stock", sell_price=80.0)

    listed = _get(client, "/api/decisions")
    assert listed["stats"]["awaiting_reflection"] == 1
    assert listed["decisions"][-1]["status"] == "resolved"

    curated = client.post("/api/decisions/curate", json={"max_reflect": 5})
    assert curated.status_code == 200, curated.text
    body = curated.json()
    assert body["reflected_count"] == 1
    assert body["reflected_ids"] == [d.id]
    assert body["stats"]["reflected"] == 1

    manual = client.post(f"/api/decisions/{d.id}/reflect", json={"reflection": "手动复盘"})
    assert manual.status_code == 409

    d2 = store.store_decision(symbol="002938", side="buy", quantity=100, price=20.0, account="a")
    store.resolve(symbol="002938", account="a", sell_price=19.0)
    reflected = client.post(f"/api/decisions/{d2.id}/reflect")
    assert reflected.status_code == 200, reflected.text
    assert reflected.json()["decision"]["status"] == "reflected"
    assert reflected.json()["decision"]["reflection"] == "冻结样本的复盘结果"
    assert len(calls) == 2


@pytest.mark.parametrize(("symbol", "minimum", "step"), [
    ("600519", 100, 100), ("SH688001", 200, 1),
    ("830001.BJ", 100, 1), ("SZ123001", 10, 10),
])
def test_buy_quantity_steps_use_market_rules(client, symbol, minimum, step) -> None:
    result = client.get("/api/portfolio/buy-quantity-step", params={"symbol": symbol})
    assert result.status_code == 200, result.text
    assert result.json() == {"minimum": minimum, "step": step}


def test_trade_rejects_recreated_account_of_same_kind(client) -> None:
    account = client.post("/api/accounts", json={
        "kind": "long_term", "name": "原账户", "capital": 100_000,
    }).json()
    draft = {"symbol": "600519", "account": "long_term", "expected_account_id": account["id"],
             "side": "buy", "quantity": 37, "price": 10}
    assert client.delete(f"/api/accounts/{account['id']}").status_code == 200
    assert client.post("/api/portfolio/trades", json=draft).status_code == 409
    replacement = client.post("/api/accounts", json={
        "kind": "long_term", "name": "新账户", "capital": 100_000,
    }).json()
    assert replacement["id"] != account["id"]
    assert client.post("/api/portfolio/trades", json=draft).status_code == 409
    assert _get(client, "/api/portfolio")["trades"] == []
    accepted = client.post("/api/portfolio/trades", json={**draft, "expected_account_id": replacement["id"]})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["trades"][0]["quantity"] == 37


def test_rules_per_entry_edits_preserve_disabled_state_and_reject_stale_versions(client) -> None:
    created = client.post("/api/rules/entries", json={"text": "示例规则"}).json()
    second = client.post("/api/rules/entries", json={"text": "另一条规则"}).json()
    first_id = created["entries"][0]["id"]
    second_id = second["entries"][1]["id"]

    response = client.patch(f"/api/rules/entries/{first_id}", json={"enabled": False})
    assert response.status_code == 200, response.text
    toggled = response.json()
    assert toggled["content"] == "另一条规则"
    assert toggled["entries"][0]["enabled"] is False
    assert toggled["version"] != second["version"]

    stale_patch = client.patch(
        f"/api/rules/entries/{first_id}",
        headers={"If-Match": second["version"]},
        json={"text": "过时的条目草稿"},
    )
    assert stale_patch.status_code == 412
    assert stale_patch.headers["x-rules-version"] == toggled["version"]

    stale_add = client.post(
        "/api/rules/entries",
        headers={"If-Match": second["version"]},
        json={"text": "过时的新增草稿"},
    )
    assert stale_add.status_code == 412

    stale_delete = client.delete(
        f"/api/rules/entries/{first_id}",
        headers={"If-Match": second["version"]},
    )
    assert stale_delete.status_code == 412

    assert client.patch(f"/api/rules/entries/{first_id}", json={"enabled": "false"}).status_code == 422

    edited = client.patch(
        f"/api/rules/entries/{first_id}",
        headers={"If-Match": toggled["version"]},
        json={"text": "改写后的停用规则 § 另一条规则"},
    )
    assert edited.status_code == 200, edited.text
    edited_body = edited.json()
    assert edited_body["content"] == "另一条规则"
    assert [(item["id"], item["text"], item["enabled"]) for item in edited_body["entries"]] == [
        (first_id, "改写后的停用规则 § 另一条规则", False),
        (second_id, "另一条规则", True),
    ]

    restored = client.patch(
        f"/api/rules/entries/{first_id}",
        headers={"If-Match": edited_body["version"]},
        json={"enabled": True},
    ).json()
    assert restored["content"] == "改写后的停用规则 § 另一条规则\n\n另一条规则"
