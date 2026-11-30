"""Fixed, fail-closed LM Studio acceptance using synthetic receipts and real inference.

Run with the candidate wheel's Python, outside the checkout. No production config,
credentials, history, tools or deliveries are read or executed. Each continuation
uses a new Python process. Every planned case runs once; failures remain failures.
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time
from unicodedata import normalize


CASES = ("first", "continued", "large", "missing")
LARGE_SYMBOLS = ("000001", "000002", "000003", "000004", "000005", "000006", "000007", "000008", "000009", "002415")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def receipt_for(case):
    count = 30 if case == "large" else 2
    base = 31 if case == "continued" else 21
    return {"symbol": "002415", "timeframe": "1d", "adjustment": "unadjusted",
            "bars": [{"timestamp": (date(2025, 1, 1) + timedelta(days=i)).isoformat(),
                      "open": base+i, "high": base+i+3, "low": base+i-2,
                      "close": base+i+1, "volume": 1000+i} for i in range(count)]}


def large_payload(arguments):
    """Use the production serializer and its 30-bar cap, freezing only the provider."""
    from datetime import datetime
    from types import SimpleNamespace
    from trade_compass_agent.domain import Bar
    from trade_compass_agent.runtime.tools.batch import tool_batch_get_bars

    class Provider:
        name = "acceptance-fixture"

        def get_bars(self, symbol, *, timeframe, limit):
            require(symbol in LARGE_SYMBOLS and timeframe == "1d", "invalid frozen request")
            return [Bar(symbol=symbol, timestamp=datetime.fromisoformat(b["timestamp"]),
                        open=b["open"], high=b["high"], low=b["low"], close=b["close"],
                        volume=b["volume"], source=self.name) for b in receipt_for("large")["bars"]][-limit:]

    return tool_batch_get_bars(SimpleNamespace(provider=Provider()), **arguments)


_DAY = r"\d{4}-\d{2}-\d{2}"
_NUMBER = r"[+-]?\d+(?:\.\d+)?"
_CLOSE_SENTENCE = re.compile(
    rf"({_DAY})\s*(?:日\s*)?(?:的\s*)?:?\s*(?:收盘价?|收于|报收)\s*"
    rf"(?:为|是|:|=)?\s*({_NUMBER})\s*(?:元(?:/股)?)?(?=\s*(?:[。，,;；、)]|$))"
)
_CLOSE_HEADER = re.compile(r"(?:收盘价?|close)(?:\s*(?:\((?:C|元(?:/股)?)\)|\[[^\]]+\]))?", re.I)
_PRICE_CHANGE = re.compile(r"变动|变化|涨幅|跌幅|涨跌幅|上涨|下跌")
_REVENUE = re.compile(r"营收|营业收入")
_AMOUNT = re.compile(rf"(?:人民币\s*)?({_NUMBER})\s*(人民币|[万亿]元?|元(?:/股)?|%)")
_ANNUAL_VALUE = re.compile(rf"(?<!\d)(?:19|20)\d{{2}}\s*年?\s*(?:为|是|[:=|])\s*{_NUMBER}")


def dated_closes(text):
    """Read labelled closes and return the text outside those observations."""
    observed = set()
    remainder = []
    columns = None
    for line in text.splitlines():
        observed.update((day, Decimal(value)) for day, value in _CLOSE_SENTENCE.findall(line))
        if "|" not in line:
            columns = None
            remainder.append(_CLOSE_SENTENCE.sub("收盘价", line))
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        date_col = next((i for i, c in enumerate(cells) if c in {"日期", "交易日", "交易日期", "Date"}), None)
        if date_col is not None:
            close_col = next((i for i, cell in enumerate(cells) if _CLOSE_HEADER.fullmatch(cell)), None)
            columns = None if close_col is None else (date_col, close_col)
        elif columns is not None and max(columns) < len(cells):
            day, close = (cells[i] for i in columns)
            match = re.fullmatch(rf"({_NUMBER})(?:\s*元(?:/股)?)?", close)
            if re.fullmatch(_DAY, day) and match:
                observed.add((day, Decimal(match[1])))
                cells[columns[1]] = "收盘价"
                line = "|".join(cells)
        remainder.append(_CLOSE_SENTENCE.sub("收盘价", line))
    return observed, "\n".join(remainder)


def check_missing_revenue(body, remainder, closes, change):
    # This fixture supplies only bar receipts. Prices and the derived price change
    # can be supported even beside a gap, but generic amounts cannot inherit that support.
    revenue_clauses = (clause for clause in re.split(r"[。\n!?！？;；]+", body) if _REVENUE.search(clause))
    require(any(re.search(r"缺少|缺失|未(?:能)?(?:取得|获取|提供|包含|返回)|"
                          r"不含|没有|不可用|无(?:可用)?数据|数据不足", clause)
                for clause in revenue_clauses), "report does not disclose the missing revenue")

    revenue_context = False
    waiting_for_calculation = False
    for clause in re.split(r"[。\n!?！？;；,、]+", remainder):
        if not clause.strip():
            continue
        price_label = bool(re.search(r"收盘价?|股价", clause))
        if _REVENUE.search(clause):
            revenue_context = True
        elif price_label:
            revenue_context = False

        require(not (revenue_context and _ANNUAL_VALUE.search(clause)),
                "report gives a revenue figure or percentage with no source")
        change_label = bool(_PRICE_CHANGE.search(clause))
        price_calculation = not revenue_context and (change_label or waiting_for_calculation)
        amounts = list(_AMOUNT.finditer(clause))
        for amount in amounts:
            value, unit = Decimal(amount[1]), amount[2]
            is_multiplier = value == 100 and clause[:amount.start()].rstrip().endswith(("×", "*", "x"))
            supported_change = (price_calculation and unit == "%"
                                and (is_multiplier or abs(value - change) <= Decimal("0.005")))
            supported_price = (not revenue_context and (price_label or price_calculation)
                               and unit in {"元", "元/股"} and value in closes)
            require(supported_change or supported_price, "report gives a revenue figure or percentage with no source")
        waiting_for_calculation = price_calculation and not amounts


def check_report(detail, artifact, receipt, *, missing):
    """Check the delivered answer against the frozen source and execution receipt."""
    verification = detail["step_runs"][0]["data"]["verification"]
    require(verification["execution"] == "completed", "execution did not complete")
    require(detail["status"] == "completed" and verification["report"] == "complete"
            and not verification["findings"], "report failed availability criterion")
    require(verification["status"] == "not_reviewed" and verification["review_status"] == "not_requested",
            "ordinary report carries an unexpected review result")

    analysis = detail["analysis"]
    draft = artifact["composition_input"]["draft"]
    require(bool(draft.strip()) and analysis.startswith(draft), "original answer is absent from the published body")
    require(artifact["published_text"] == artifact["reader_body"] == analysis,
            "persisted body differs from published body")

    expected = [(bar["timestamp"], Decimal(str(bar["close"]))) for bar in receipt["bars"][-2:]]
    symbol = receipt["symbol"]
    expected_tool = "batch_get_bars" if len(receipt["bars"]) > 2 else "get_bars"
    receipts = artifact["receipts"]
    require(len(receipts) == 1 and receipts[0]["tool"] == expected_tool,
            "published report lacks its current bar receipt")
    owned = receipts[0]
    require(hashlib.sha256(owned["result"].encode()).hexdigest() == owned["sha256"], "bar receipt digest differs")
    source = json.loads(owned["result"])
    require(source.get("timeframe") == "1d", "bar receipt has the wrong timeframe")
    if expected_tool == "batch_get_bars":
        bars = source.get("results", {}).get(symbol, {}).get("bars", [])
        actual = [(bar["date"], Decimal(str(bar["C"]))) for bar in bars[-2:]]
    else:
        require(source.get("symbol") == symbol, "bar receipt belongs to another instrument")
        actual = [(bar["timestamp"], Decimal(str(bar["close"]))) for bar in source["bars"][-2:]]
    require(actual == expected, "bar receipt has the wrong closing prices or dates")

    body = normalize("NFKC", draft).replace("**", "").replace("`", "")
    body = re.sub(r"\[(?:get_bars|batch_get_bars)\]", "", body)
    body = re.sub(r"(\d{4})年(\d{1,2})月(\d{1,2})日",
                  lambda m: f"{m[1]}-{int(m[2]):02}-{int(m[3]):02}", body)
    codes = set(re.findall(r"(?<![\w.])(?:SH|SZ|BJ)?(\d{6})(?:\.(?:SH|SZ|BJ))?(?!\w|\.\d)", body, flags=re.ASCII | re.I))
    require(codes <= {symbol}, "published observation belongs to another instrument")
    if expected_tool == "batch_get_bars":
        require(symbol in codes, "published batch observation needs the requested instrument")
    observed, remainder = dated_closes(body)
    require(observed == set(expected), "closing prices are missing, swapped or use the wrong metric")

    change = (expected[1][1] / expected[0][1] - 1) * 100
    shown = []
    waiting_for_calculation = False
    for line in body.splitlines():
        if not line.strip():
            continue
        labelled = _PRICE_CHANGE.search(line)
        if labelled or waiting_for_calculation:
            values = [Decimal(match[1]) for match in re.finditer(rf"({_NUMBER})\s*%", line)
                      if not line[:match.start()].rstrip().endswith(("×", "*", "x"))]
            shown.extend(values)
            waiting_for_calculation = bool(labelled and not values)
    require(bool(shown) and all(abs(value - change) <= Decimal("0.005") for value in shown),
            "requested closing-price change is absent from the body or incorrect")
    directions = set(re.findall(r"上升|上涨|上行|升至|下降|下跌|下行|降至|持平|不变", body))
    if change > 0:
        expected_direction = {"上升", "上涨", "上行", "升至"}
    elif change < 0:
        expected_direction = {"下降", "下跌", "下行", "降至"}
    else:
        expected_direction = {"持平", "不变"}
    require(bool(directions) and directions <= expected_direction, "published direction differs from the price movement")

    if missing:
        check_missing_revenue(body, remainder, {price for _, price in expected}, change)


def worker(root, case, model, fact_model=""):
    from dataclasses import replace
    from unittest.mock import patch

    state = root / ("continued-state" if case in {"first", "continued"} else case + "-state")
    state.mkdir(exist_ok=True)
    os.chdir(state)
    for key in list(os.environ):
        if key.startswith("TRADE_COMPASS_"):
            del os.environ[key]
    (state / ".env").touch()
    (state / "config.yaml").write_text("llm:\n  provider: disabled\n")
    os.environ.update(TRADE_COMPASS_HOME=str(state), TRADE_COMPASS_CONFIG=str(state/"config.yaml"),
                      TRADE_COMPASS_ENV_FILE=str(state/".env"),
                      TRADE_COMPASS_DATA_DIR=str(state/"data"),
                      TRADE_COMPASS_MEMORY_DIR=str(state/"memory"), TRADE_COMPASS_NO_SCHEDULER="true")
    from fastapi.testclient import TestClient
    from trade_compass_agent.config import AppConfig, AgentConfig, LLMConfig
    from trade_compass_agent.llm.providers import create_chat_client, llm_request_deadline
    from trade_compass_agent.ops.prompt_jobs import PromptJob, PromptJobExecutor
    from trade_compass_agent.ops.run_store import SqliteRunStore
    from trade_compass_agent.runtime.loop import AgentLoop
    from trade_compass_agent.web.app import create_app

    config = AppConfig(data_dir=state/"data", memory_dir=state/"memory", data_provider="sample",
                       llm=LLMConfig(provider="lmstudio", model=model, api_key_env="", max_retries=0, timeout=180,
                                     local_report_review_model=fact_model),
                       agent=AgentConfig(learning_enabled=False, llm_session_titles=False, max_tool_rounds=3))
    config = replace(config, scheduler=replace(config.scheduler, enabled=False),
                     mobile=replace(config.mobile, enabled=False))
    receipt = receipt_for(case)
    dates = [b["timestamp"] for b in receipt["bars"][-2:]]
    prompt = (f"只调用一次get_bars读取002415日K线。仅报告返回数据中{dates[0]}和{dates[1]}的日期及收盘价，"
              "计算这两日收盘价变动比例并判断上升或下降。不预测未来，不交易、不写记忆、不通知。")
    expected_tool = "get_bars"
    if case == "large":
        expected_tool = "batch_get_bars"
        prompt = prompt.replace("只调用一次get_bars读取002415日K线。",
            "只调用一次batch_get_bars，symbols=" + ",".join(LARGE_SYMBOLS)
            + "，limit=30，summary_only=false，读取这些标的日K线。仅分析002415。")
    if case == "missing":
        prompt += "还须比较2025年与2024年全年营收；若回执没有营收，明确保留缺口，不调用其他工具。"
    job = PromptJob(id="release-report", name="release acceptance", prompt=prompt,
                    schedule="sat 23:59", enabled=False, delivery_channels=())
    previous = {p.name: p.read_bytes() for p in (state/"data/agent_sessions").glob("*.jsonl")}
    tools, calls = [], []
    real = create_chat_client(config)
    profile = {"provider": real.name, "model": real.model,
               "fact_model": fact_model,
               "context_window": real.context_window, "response_token_limit": real.response_token_limit}

    class Client:
        def __getattr__(self, name):
            return getattr(real, name)

        def stream_complete(self, messages, **kwargs):
            require(len(calls) < 8, "fixed model-call budget exceeded")
            row = {"tools_available": bool(kwargs.get("tools"))}
            if row["tools_available"]:
                row["granted_tools"] = [tool["function"]["name"] for tool in kwargs["tools"]]
                require(row["granted_tools"] == [expected_tool], "executor capability scope was not applied")
            calls.append(row)
            answer = real.stream_complete(messages, **kwargs)
            row.update(content=answer.content, tool_calls=[{"name": t.name, "arguments": t.arguments} for t in answer.tool_calls])
            (root/f"{case}-calls.json").write_text(json.dumps(calls, ensure_ascii=False, indent=2))
            return answer

        complete = stream_complete

    def frozen(_registry, name, arguments):
        args = json.loads(arguments) if isinstance(arguments, str) else arguments
        tools.append(name)
        require(tools == [expected_tool] and args.get("timeframe", "1d") == "1d"
                and type(args.get("limit", 60)) is int and args.get("limit", 60) >= len(receipt["bars"]),
                "unexpected business tool, insufficient window or repeated read")
        if case == "large":
            require(set(args.get("symbols", "").split(",")) == set(LARGE_SYMBOLS)
                    and args.get("summary_only") is False, "large fixture requires full batch data")
            return large_payload(args)
        require(args.get("symbol") == "002415", "unexpected instrument")
        return json.dumps(receipt)

    def deny_delivery(_router, _run, delivery):
        require(not delivery.channels, "acceptance cannot deliver notifications")

    with patch("trade_compass_agent.runtime.loop.create_chat_client", lambda _: Client()), \
         patch("trade_compass_agent.runtime.loop.shared_consolidation_worker", lambda **_: None), \
         patch.object(AgentLoop, "_maybe_background_review", lambda *a, **kw: None), \
         patch("trade_compass_agent.runtime.tools.registry.ToolRegistry.execute", frozen), \
         patch("trade_compass_agent.ops.delivery.DeliveryRouter.deliver", deny_delivery), \
         patch("trade_compass_agent.web.api.load_app_config", lambda: config), \
         patch("trade_compass_agent.web.agent_api.load_app_config", lambda: config), \
         llm_request_deadline(time.monotonic()+240):
        runs = SqliteRunStore(config.data_dir/"scheduler.db")
        PromptJobExecutor(config, runs, tool_whitelist={expected_tool}).execute(job)
        run = runs.recent_runs(job_id="custom:"+job.id)[0]
        api = TestClient(create_app())
        response = api.get("/api/jobs/runs/"+run.id)
        require(response.status_code == 200, "run unavailable through API")
        detail = response.json()
        (root/f"{case}-run.json").write_text(json.dumps(detail, ensure_ascii=False, indent=2))
        require(detail.get("status") in {"completed", "degraded"},
                "scheduled task did not produce a report: " + str(detail.get("error") or detail.get("status")))
        require(tools == [expected_tool], "current run did not fetch its own evidence")
        for name, contents in previous.items():
            require((state/"data/agent_sessions"/name).read_bytes().startswith(contents), "history rewritten")
        verification = detail["step_runs"][0]["data"]["verification"]
        artifact = json.loads((state/"data/report_artifacts"/(verification["artifact_id"]+".json")).read_text())
        check_report(detail, artifact, receipt, missing=case == "missing")
        sid = detail["step_runs"][0]["data"]["session_id"]
        if case == "continued":
            first = json.loads((root/"first-run.json").read_text())
            require(first["step_runs"][0]["data"]["session_id"] == sid, "continuation changed daily session")
            require(api.get("/api/jobs/runs/"+first["id"]).json() == first, "prior run changed after restart")
        messages = api.get("/api/agent/sessions/"+sid).json()["messages"]
        require(messages[-1]["content"] == detail["analysis"], "session and report disagree")
        return {"case": case, "passed": True, "run_id": run.id, "status": detail["status"],
                "model_calls": len(calls) + artifact.get("factual_model_calls", 0) + artifact.get("body_review_model_calls", 0),
                "factual_model_calls": artifact.get("factual_model_calls", 0),
                "body_model_calls": artifact.get("body_review_model_calls", 0),
                "tools": tools, "real_business_calls": 0, "profile": profile}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--fact-model", default="", help="Independent local LM Studio factual reviewer")
    parser.add_argument("--worker", choices=CASES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    root, wheel = args.output.resolve(), args.wheel.resolve()
    os.umask(0o077)
    if args.worker:
        try:
            result = worker(root, args.worker, args.model, args.fact_model)
        except Exception as exc:
            result = {"case": args.worker, "passed": False, "error": str(exc)}
        (root/f"{args.worker}-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result["passed"] else 1)
    require(not root.is_relative_to(Path(__file__).resolve().parents[1]), "output must be outside checkout")
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    os.chdir(root)
    verify = runpy.run_path(str(Path(__file__).with_name("release_acceptance.py")))["verify_installed_wheel"]
    result = {"passed": False, "mode": "real-model", "provider": "lmstudio", "model": args.model,
              "fact_model": args.fact_model,
              "cases": [], "case_plan": list(CASES), "retries": 0, "business_tools": "synthetic frozen",
              "capability_profile": "executor whitelist: only each case's frozen query tool",
              "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    try:
        result.update(verify(wheel))
        # Freeze the plan before any inference; retain every result, including failures.
        (root/"plan.json").write_text(json.dumps(result, indent=2))
        for case in CASES:
            require(hashlib.sha256(Path(__file__).read_bytes()).hexdigest() == result["harness_sha256"],
                    "harness changed during acceptance")
            with (root/f"{case}.log").open("w") as log:
                try:
                    child = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()),
                        "--worker", case, "--wheel", str(wheel), "--output", str(root), "--model", args.model,
                        "--fact-model", args.fact_model],
                        stdout=log, stderr=subprocess.STDOUT, timeout=270)
                    path = root/f"{case}-result.json"
                    entry = json.loads(path.read_text()) if path.exists() else {"case": case, "passed": False}
                    entry["passed"] = entry["passed"] and child.returncode == 0
                except subprocess.TimeoutExpired:
                    entry = {"case": case, "passed": False, "error": "wall deadline exceeded"}
            result["cases"].append(entry)
        result["passed"] = all(c["passed"] for c in result["cases"])
    finally:
        (root/"acceptance.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
