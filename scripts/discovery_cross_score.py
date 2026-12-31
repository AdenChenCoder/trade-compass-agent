"""Offline measurements. Never provide later market frames to a research process."""
import sqlite3

from trade_compass_agent.evaluation.discovery_reactions import reactions as reactions


def usage(root, run_id, model):
    """Cost for one completed work item, including all its recorded attempts."""
    uri = (root / "llm_usage.db").resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM llm_usage_calls WHERE run_id=?", (run_id,)).fetchall()
    if not rows or not any(r["status"] == "completed" for r in rows):
        raise ValueError("缺少已完成的用量记录")
    if any(r["provider"] != "codex" or r["model"] != model for r in rows):
        raise ValueError("模型来源不一致")
    def total(key):
        values = [r[key] for r in rows]
        return sum(values) if None not in values else None
    result = {k: total(k) for k in ("prompt_tokens", "completion_tokens", "cached_tokens",
                                     "total_tokens", "duration_ms")}
    currencies = {r["billed_currency"] for r in rows}
    if len(currencies) == 1 and all(currencies) and total("billed_amount") is not None:
        result.update(amount=total("billed_amount"), currency=currencies.pop())
    return dict(result, attempts=len(rows), failures=sum(r["status"] != "completed" for r in rows))
