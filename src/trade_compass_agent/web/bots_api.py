"""Bot HTTP surface: no business decisions duplicated in handlers."""
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from trade_compass_agent.bots import discovery_settings, discovery_work
from trade_compass_agent.bots.decisions import DecisionCreateInput, DecisionRemoveInput, DecisionUpdateInput
from trade_compass_agent.bots.discovery_review import Feedback, ResearchControl, control_research, inbox, react
from trade_compass_agent.bots.labs import read_labs
from trade_compass_agent.bots.models import (
    ControlInput,
    CreateBot,
    MemoryInput,
    MessageInput,
    PriceAlertChange,
    PriceAnalysisChange,
    ResolveAttentionInput,
    ResponsibilityInput,
    RevisionCommand,
    UpdateBot,
)
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import load_app_config
from trade_compass_agent.runtime.market_stack import MarketStack

router = APIRouter(prefix="/bots", tags=["bots"])


def service():
    config = load_app_config()
    return BotService(config.data_dir, config.memory_dir)


def call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except BotError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code, "message": str(exc)}) from exc


@router.get("")
def list_bots(request: Request, init_primary: bool = Query(True)):
    svc = service()
    primary_id = svc.ensure_primary_bot() if init_primary else svc.primary_bot_id()
    supervisor = getattr(request.app.state, "bot_supervisor", None)
    return {
        "bots": svc.list(),
        "primary_bot_id": primary_id,
        "runtime": supervisor.status() if supervisor else {"running": False, "model_configured": False, "automatic": False},
    }


@router.post("", status_code=201)
def create_bot(body: CreateBot):
    return call(service().create, body)


@router.get("/decisions")
def list_decisions():
    return {"decisions": service().decisions.list_records()}


@router.post("/decisions", status_code=201)
def add_decision(body: DecisionCreateInput):
    return call(service().create_decision, body, actor="web")


@router.patch("/decisions/{decision_id}")
def edit_decision(decision_id: str, body: DecisionUpdateInput):
    return call(service().update_decision, decision_id, body, actor="web")


@router.post("/decisions/{decision_id}/remove")
def remove_decision(decision_id: str, body: DecisionRemoveInput):
    return call(service().remove_decision, decision_id, body, actor="web")


@router.get("/{bot_id}")
def get_bot(bot_id: str, message_request_id: str | None = Query(None, min_length=8, max_length=128)):
    return call(service().snapshot, bot_id, config=load_app_config(), message_request_id=message_request_id)


@router.patch("/{bot_id}")
def update_bot(bot_id: str, body: UpdateBot):
    return call(service().update, bot_id, body)


@router.post("/{bot_id}/messages", status_code=202)
def send_message(bot_id: str, body: MessageInput):
    return call(service().send, bot_id, body)


@router.get("/{bot_id}/messages")
def messages(bot_id: str):
    return call(service().snapshot, bot_id)["messages"]


@router.get("/{bot_id}/discovery/settings")
def research_settings(bot_id: str, request: Request):
    supervisor = getattr(request.app.state, "bot_supervisor", None)
    status = supervisor.research_status(bot_id) if supervisor else dict(stage="offline")
    return dict(call(discovery_settings.view, service(), load_app_config(), bot_id), runtime=status)


@router.get("/{bot_id}/discovery/accounts")
def research_accounts(bot_id: str):
    return call(discovery_settings.accounts, service(), bot_id)


@router.get("/{bot_id}/discovery/work")
def research_destinations(bot_id: str):
    return call(discovery_work.destinations, service(), bot_id)


@router.post("/{bot_id}/discovery/work")
def assign_research(bot_id: str, body: discovery_work.Assignment):
    return call(discovery_work.assign, service(), bot_id, body)


@router.post("/{bot_id}/discovery/comparisons")
def local_research_comparisons(bot_id: str, body: discovery_settings.ComparisonRequest, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return call(discovery_settings.local_comparisons, service(), bot_id, body)


@router.post("/{bot_id}/discovery/settings")
def configure_research(bot_id: str, body: discovery_settings.Change, request: Request):
    supervisor = getattr(request.app.state, "bot_supervisor", None)
    if body.options.enabled and supervisor and supervisor.research_status(bot_id)["stage"] == "external":
        raise HTTPException(409, detail={"code": "external", "message": "已绑定独立研究计划，请在原入口管理。"})
    return call(discovery_settings.configure, service(), load_app_config(), bot_id, body)


@router.post("/{bot_id}/discovery/recovery")
def recover_research(bot_id: str, body: discovery_settings.Recovery):
    return call(discovery_settings.recover, service(), load_app_config(), bot_id, body)


@router.get("/{bot_id}/discovery")
def research_inbox(bot_id: str):
    return call(inbox, service(), bot_id)


@router.post("/{bot_id}/discovery/control")
def research_control(bot_id: str, body: ResearchControl):
    return call(control_research, service(), bot_id, body)


@router.post("/{bot_id}/discovery/feedback")
def research_feedback(bot_id: str, body: Feedback):
    return call(react, service(), bot_id, body)


@router.get("/{bot_id}/events")
def events(bot_id: str, after: int = Query(0, ge=0)):
    return call(service().events, bot_id, after)


@router.get("/{bot_id}/why")
def why(bot_id: str, event: str | None = Query(None, max_length=32), before: int | None = Query(None, ge=1),
        work: str | None = Query(None, max_length=32), date: str | None = Query(None, max_length=10), suppressed: bool = False,
        responsibility: str | None = Query(None, max_length=32)):
    return call(service().why, bot_id, event_id=event, before=before, work_id=work, day=date, suppressed=suppressed,
                responsibility_id=responsibility)


@router.post("/{bot_id}/control")
def control(bot_id: str, body: ControlInput):
    return call(service().control, bot_id, body, config=load_app_config())


@router.post("/{bot_id}/responsibilities", status_code=201, deprecated=True)
def responsibility(bot_id: str, body: ResponsibilityInput):
    return call(service().add_responsibility, bot_id, body)


@router.post("/{bot_id}/responsibilities/{responsibility_id}/alerts")
def price_alerts(bot_id: str, responsibility_id: str, body: PriceAlertChange):
    return call(service().change_observation_alerts, bot_id, responsibility_id, body)


@router.post("/{bot_id}/responsibilities/{responsibility_id}/price-analysis")
def price_analysis(bot_id: str, responsibility_id: str, body: PriceAnalysisChange):
    return call(service().change_price_analysis, bot_id, responsibility_id, body)


@router.post("/{bot_id}/attentions/{attention_id}/resolve")
def resolve_attention(bot_id: str, attention_id: str, body: ResolveAttentionInput):
    return call(service().resolve, bot_id, attention_id, body, actor="web")


@router.get("/{bot_id}/attentions/{attention_id}/quote")
def attention_quote(bot_id: str, attention_id: str):
    return call(service().order_quote, bot_id, attention_id)


@router.get("/{bot_id}/labs")
def bot_labs(bot_id: str, refresh_quotes: bool = Query(False)):
    cfg = load_app_config()
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    stack = MarketStack.from_config(cfg) if refresh_quotes else None
    return call(read_labs, svc, bot_id, stack=stack)


@router.get("/{bot_id}/labs/{lab_id}")
def bot_lab_detail(bot_id: str, lab_id: str):
    cfg = load_app_config()
    svc = BotService(cfg.data_dir, cfg.memory_dir)
    return call(read_labs, svc, bot_id, stack=MarketStack.from_config(cfg), lab_id=lab_id)


@router.get("/{bot_id}/sources/{source_id}")
def source(bot_id: str, source_id: str):
    return call(service().read_source, bot_id, source_id)


@router.get("/{bot_id}/artifacts/{artifact_id}")
def artifact(bot_id: str, artifact_id: str):
    return call(service().read_artifact, bot_id, artifact_id)


@router.get("/{bot_id}/sources/{source_id}/original")
def original_source(bot_id: str, source_id: str):
    raw, media_type, name = call(service().source_original, bot_id, source_id)
    return Response(raw, media_type=media_type, headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(Path(name).name), "Cache-Control": "no-store"})


@router.post("/{bot_id}/memory")
def add_memory(bot_id: str, body: MemoryInput):
    return call(service().save_memory, bot_id, body)


@router.patch("/{bot_id}/memory/{memory_id}")
def edit_memory(bot_id: str, memory_id: str, body: MemoryInput):
    return call(service().save_memory, bot_id, body, memory_id)


@router.get("/{bot_id}/experiments/{experiment_id}")
def experiment(bot_id: str, experiment_id: str):
    return call(service().read_experiment, bot_id, experiment_id)


@router.post("/{bot_id}/memory/{memory_id}/remove")
def remove_memory(bot_id: str, memory_id: str, body: RevisionCommand):
    return call(service().remove_memory, bot_id, memory_id, body)


@router.get("/{bot_id}/{collection}")
def collection(bot_id: str, collection: str):
    if collection not in {"work", "artifacts", "memory", "responsibilities", "attentions"}:
        raise HTTPException(404)
    return call(service().snapshot, bot_id)[collection]
