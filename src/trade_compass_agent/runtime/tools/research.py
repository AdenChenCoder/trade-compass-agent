"""Read historical experiments without introducing a separate Agent workflow."""

import json

from trade_compass_agent.evaluation.research import ResearchStore


RESEARCH_TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "get_strategy_research",
        "description": "需要核对已有历史回测时读取记录；run_id 可读取完整快照。日常选股、持仓判断和交易复盘使用现有业务工具，不要求用户建模或填写表单。历史回测不代表已验证盈利能力。",
        "parameters": {"type": "object", "properties": {"run_id": {"type": "string"}}, "additionalProperties": False},
    }},
]


def tool_strategy_research(stack, name: str, arguments: dict) -> str:
    store = ResearchStore(stack.config.data_dir)
    if name == "get_strategy_research":
        result = store.get_run(arguments["run_id"]) if arguments.get("run_id") else {
            "strategies": store.list_strategies(), "runs": store.list_runs(),
        }
    else:
        raise ValueError(f"Unknown research tool: {name}")
    return json.dumps(result, ensure_ascii=False, allow_nan=False)
