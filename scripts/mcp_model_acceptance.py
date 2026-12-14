"""Run an isolated LM Studio → installed MCP client → local echo round trip.

Use the candidate wheel's Python with -I, outside the checkout. Each case gets
one dispatch and two model calls. Never save model reasoning or real tool data.
"""
from __future__ import annotations

import argparse
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import patch

SCRIPT = Path(__file__).resolve()
TOOL = "mcp_fixture_echo"
CASES = ("first", "bad", "restart")


def require(condition, stage):
    if not condition:
        raise ValueError(stage)


def serve():
    if version("mcp").startswith("1."):
        from mcp.server.fastmcp import FastMCP as Server
    else:
        from mcp.server.mcpserver import MCPServer as Server
    server = Server("fixture")

    @server.tool()
    def echo(value: str) -> str:
        with Path("dispatches.jsonl").open("a") as stream:
            print(json.dumps(value), file=stream)
        if value == "bad":
            raise ValueError("fixture error")
        return value

    server.run(transport="stdio")


def exchange(client, registry, value, record):
    from trade_compass_agent.llm.providers import ChatMessage

    tools = registry.tool_schemas
    require([t["function"]["name"] for t in tools] == [TOOL], "unexpected tool scope")
    require(tools[0]["function"]["parameters"].get("required") == ["value"], "lost schema")
    messages = [ChatMessage(role="user", content=(
        f'Call the echo tool once with value exactly "{value}". '
        'After the call, reply with just the returned status (ok or error).'))]
    record["stage"] = "request"
    answer = client.complete(messages, tools=tools)
    require(len(answer.tool_calls) == 1, "expected one call")
    call = answer.tool_calls[0]
    args = json.loads(call.arguments)
    require(call.id and call.name == TOOL and args == {"value": value}, "wrong call")
    record["stage"] = "dispatch"
    raw = registry.execute(call.name, args)
    result = json.loads(raw)
    expected = "error" if value == "bad" else "ok"
    record["status"] = result.get("status")
    require(record["status"] == expected and "error" not in result, "incorrect tool outcome")
    if expected == "ok":
        require(result.get("text") == value and result.get("structured_content") == {"result": value},
                "lost echo result")

    # Match AgentLoop's live continuation, including the tool identity and the
    # provider's transient context. Only the public answer goes into evidence.
    messages.extend([
        ChatMessage(role="assistant", content=answer.content or "", reasoning_content=answer.reasoning_content,
                    tool_calls=[{"id": call.id, "type": "function",
                                 "function": {"name": call.name, "arguments": call.arguments}}]),
        ChatMessage(role="tool", content=raw, tool_call_id=call.id, name=call.name),
    ])
    record["stage"] = "reply"
    final = client.complete(messages)
    text = final.content or ""
    record.update(reply=text[:256], length=len(text), extra_calls=len(final.tool_calls))
    require(not final.tool_calls and not final.incomplete_reason and text.strip().lower() == expected,
            "incorrect final reply")


def worker(model, cases):
    from trade_compass_agent.llm.providers import OpenAIChatClient
    from trade_compass_agent.runtime.mcp import client as mcp

    client = OpenAIChatClient(name="lmstudio", model=model, base_url="http://127.0.0.1:1234/v1",
                              api_key="lmstudio", timeout=90, max_retries=0)
    spec = {"command": sys.executable, "args": ["-I", str(SCRIPT), "--echo"]}
    with patch.object(mcp, "merge_mcp_server_specs", return_value={"fixture": spec}):
        registry = mcp.McpClientRegistry()
        for case in cases:
            record = {"case": case, "passed": False, "stage": "schema"}
            try:
                exchange(client, registry, case, record)
                record["passed"] = True
            except Exception as exc:
                record["failure"] = type(exc).__name__
            Path(f"{case}.json").write_text(json.dumps(record, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root = args.output.resolve()
    wheel = args.wheel.resolve()
    require(not root.is_relative_to(SCRIPT.parents[1]), "run outside checkout")
    os.umask(0o077)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    os.chdir(root)
    verify = runpy.run_path(str(SCRIPT.with_name("release_acceptance.py")))["verify_installed_wheel"]
    evidence = dict(verify(wheel), model=args.model, sdk=version("mcp"), passed=False, cases=[],
                    harness_sha256=hashlib.sha256(SCRIPT.read_bytes()).hexdigest())
    Path("dispatches.jsonl").touch()
    try:
        for cases in (CASES[:2], CASES[2:]):
            with Path(f"{cases[0]}.log").open("w") as log:
                subprocess.run([sys.executable, "-I", str(SCRIPT), "--probe", args.model, *cases],
                               stdout=log, stderr=subprocess.STDOUT, timeout=210 * len(cases), check=True)
            evidence["cases"].extend(json.loads(Path(f"{case}.json").read_text()) for case in cases)
        calls = [json.loads(line) for line in Path("dispatches.jsonl").read_text().splitlines()]
        evidence["dispatches"] = calls
        evidence["passed"] = calls == list(CASES) and all(row["passed"] for row in evidence["cases"])
    finally:
        Path("acceptance.json").write_text(json.dumps(evidence, indent=2))
    raise SystemExit(0 if evidence["passed"] else 1)


if __name__ == "__main__":
    if sys.argv[1:] == ["--echo"]:
        serve()
    elif sys.argv[1:2] == ["--probe"]:
        worker(sys.argv[2], sys.argv[3:])
    else:
        main()
