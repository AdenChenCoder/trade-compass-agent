"""Research HTTP surface; Agent and CLI use the same store and engine."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Query

from trade_compass_agent.config import load_app_config
from trade_compass_agent.evaluation.research import (
    ResearchRequest, ResearchStore, StrategyDefinition, run_strategy_research,
)
from trade_compass_agent.ops.research_tasks import ResearchTaskError, ResearchTaskService
from trade_compass_agent.runtime.market_stack import MarketStack

router = APIRouter(prefix="/research", tags=["research"])


def _store() -> ResearchStore:
    return ResearchStore(load_app_config().data_dir)


@router.get("/strategies")
def list_strategies():
    return {"strategies": _store().list_strategies()}


@router.post("/strategies")
def save_strategy(definition: StrategyDefinition):
    return _store().save_strategy(definition)


@router.get("/runs")
def list_runs(limit: int = Query(50, ge=1, le=100)):
    return {"runs": _store().list_runs(limit)}


@router.get("/runs/{run_id}")
def get_run(run_id: str):
    try:
        return _store().get_run(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/runs")
def run_research(request: ResearchRequest):
    from trade_compass_agent.data.providers import ProviderError
    try:
        return run_strategy_research(MarketStack.from_config(), request)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _tasks() -> ResearchTaskService:
    config = load_app_config()
    return ResearchTaskService(config.data_dir / "scheduler.db", config=config)


@router.get("/tasks")
def list_research_tasks(after: int = Query(0, ge=0, lt=2**63)):
    return _tasks().list(after=after)


@router.get("/tasks/{task_id}")
def get_research_task(task_id: UUID):
    try:
        return _tasks().get(str(task_id))
    except ResearchTaskError as exc:
        if exc.detail["code"] != "not_found":
            raise
        raise HTTPException(404, "没有找到这项研究任务。") from exc


@router.get("/tasks/{task_id}/checks/{run_id}")
def get_research_check(task_id: UUID, run_id: UUID):
    try:
        check = _tasks().get_check(str(task_id), str(run_id))
    except ResearchTaskError as exc:
        if exc.detail["code"] != "not_found":
            raise
        raise HTTPException(404, "没有找到这次检查记录。") from exc
    # Only a published result is a user-facing conclusion. Never expose failed
    # drafts, provider errors or raw tool receipts through the notification.
    result = check["result"] if check["publication_state"] == "accepted" else None
    return {
        **{key: check[key] for key in ("task_id", "run_id", "status", "created_at", "finished_at")},
        "hypotheses": check["spec"]["hypotheses"],
        "result": result,
    }
