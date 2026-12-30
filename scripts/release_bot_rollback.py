"""Exercise two installed wheels on a fresh synthetic Bot history, never on a user root."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent


def seed():
    import pytest

    from trade_compass_agent.bots import discovery_delivery
    from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore

    root = Path.cwd()
    store = SessionStore(root / "data" / "agent_sessions")
    session = store.create()
    store.append(session, SessionMessageRecord(role="user", content="ordinary conversation"))
    # Reuse the frozen market, model and publication fixture. No service is started.
    sys.path.insert(0, str(HERE.parent / "tests"))
    from test_discovery_settings import change, daily, prepare_native_reminders

    with pytest.MonkeyPatch.context() as patch:
        svc, config, bot_id, _ = prepare_native_reminders(root, patch, "end_of_turn")
        discovery_delivery.drain(svc, bot_id, notify=True)
        daily.configure(svc, config, bot_id, change(version=1, enabled=False))
    Path("ids.json").write_text(json.dumps([session.session_id, bot_id]))


def check_chat(config, bot_id, messages):
    """Claim a synthetic user turn on a disposable fork without invoking a model."""
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.discovery_chat import classify
    from trade_compass_agent.bots.models import MessageInput
    from trade_compass_agent.bots.runtime import build_prompt
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.config import AppConfig, LLMConfig

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cfg = AppConfig(data_dir=root / "data", memory_dir=root / "memory",
                        llm=LLMConfig(provider="codex", model="test"))
        shutil.copytree(config.data_dir, cfg.data_dir)
        service = BotService(cfg.data_dir, cfg.memory_dir)
        question = "今天有哪些待办？"
        service.send(bot_id, MessageInput(request_id="rollback-chat", content=question))
        claim = service.claim("coordinate", config=cfg)
        prompt = build_prompt(BotRuntimeContext(service, claim))
        if question not in prompt or any(
            m["metadata"]["discovery_study"] in prompt or m["content"] in prompt for m in messages
        ):
            raise RuntimeError("Bot research isolation failed in ordinary chat")
    # An older classifier might silently substitute the only study on a security.
    target = dict(subject="000001.SZ", hypothesis="盈利分歧")

    def review(_, value, *args, **kwargs):
        if value != {"用户本轮": question}:
            raise RuntimeError("Bot target disclosed to classifier")
        return dict(kind="takeover", hypothesis=topic)

    for topic, allowed in (("库存风险", False), ("盈利分歧", True)):
        question = f"接管 000001.SZ 的{topic}跟踪"
        payload = dict(content=question, followup_target=target)
        action = classify(review, config, payload, lambda: False)
        if (allowed and action != "takeover") or (not allowed and action in ("takeover", "pause", "resume", None)):
            raise RuntimeError("Bot control does not distinguish conflicting hypotheses")


def projection(config):
    from fastapi import HTTPException

    from trade_compass_agent.runtime.session import SessionStore
    from trade_compass_agent.web.agent_api import list_sessions_payload, session_messages_payload
    from trade_compass_agent.web.api import notifications_payload

    ordinary, bot_id = json.loads(Path("ids.json").read_text())
    session = "bot-" + bot_id
    store = SessionStore(config.data_dir / "agent_sessions")
    listed = {item.session_id for item in list_sessions_payload(store, 100).sessions}
    if ordinary not in listed or "ordinary conversation" not in session_messages_payload(
        store, ordinary, 10, None
    ).model_dump_json():
        raise RuntimeError("ordinary history unavailable")
    if session in listed:
        raise RuntimeError("Bot transcript exposed as an ordinary session")
    try:
        session_messages_payload(store, session, 10, None)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    else:
        raise RuntimeError("Bot transcript readable through ordinary messages")

    from trade_compass_agent.bots.discovery_settings import view
    from trade_compass_agent.web import bots_api

    settings = view(bots_api.service(), config, bot_id)
    if settings["revision"] != 2 or settings["options"]["enabled"]:
        raise RuntimeError("revocation lost")
    messages = bots_api.messages(bot_id)
    review, = bots_api.research_inbox(bot_id)["native_reviews"]
    decisions = review["decisions"]
    notice, = notifications_payload(config, 100)
    links = [item.model_dump() for item in notice.bot_research]
    if (len(decisions) != 2 or len(messages) != 2 or not all(m["content"] for m in messages)
            or notice.bot_id != bot_id or len(links) != 2
            or len({link["id"] for link in links}) != 2
            or {link["id"] for link in links} != {row["id"] for row in decisions}
            or any(row["delivery"] != "delivered" for row in decisions)):
        raise RuntimeError("missing or mismatched Bot history, links or receipts")
    check_chat(config, bot_id, messages)
    return dict(messages=messages, links=links, decisions=decisions, options=settings["options"])


async def exercise_service(step, config):
    """Reproduce an unavailable research runtime, then recover under the same fault."""
    from unittest.mock import patch

    from fastapi import FastAPI
    from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore
    from trade_compass_agent.web.agent_api import create_session_payload, session_messages_payload
    from trade_compass_agent.web.app import _lifespan

    module = "trade_compass_agent.bots.discovery_resident"
    env = dict(TRADE_COMPASS_NO_SCHEDULER="true", TRADE_COMPASS_BOT_RESEARCH_SCHEDULER="true",
               TRADE_COMPASS_NATIVE_DISCOVERY="{}")
    app = FastAPI()
    recovery = step in ("fallback", "restart")
    fault = step != "return"
    if not fault:
        env.pop("TRADE_COMPASS_NATIVE_DISCOVERY")
    # Each probe runs in a fresh interpreter. Exercise the installed entry point
    # without fetching a live holiday calendar during the synthetic test.
    if fault:
        sys.modules[module] = None
    with patch.dict(os.environ, env), patch("trade_compass_agent.ops.trading_calendar.CalendarSync.poll"):
        try:
            async with _lifespan(app):
                if step == "candidate":
                    raise RuntimeError("startup fault was not reproduced")
                supervisor = app.state.bot_supervisor
                async with asyncio.timeout(20):
                    while not supervisor.last_tick and not supervisor.error:
                        await asyncio.sleep(0.05)
                status = supervisor.status()
                if not status["running"] or status["error"] or status["research_automatic"] == recovery:
                    raise RuntimeError("unexpected supervisor state")
                store = SessionStore(config.data_dir / "agent_sessions")
                marker = Path("during-recovery.txt")
                if step == "fallback":
                    sid = create_session_payload(store).session_id
                    store.append(store.get(sid), SessionMessageRecord(role="user", content="during recovery"))
                    marker.write_text(sid)
                if "during recovery" not in session_messages_payload(store, marker.read_text(), 10, None).model_dump_json():
                    raise RuntimeError("history written during recovery unavailable")
        except ModuleNotFoundError as exc:
            if step != "candidate" or exc.name != module:
                raise
            return "research_import_failed"
    return "ordinary_service_recovered" if recovery else "full_service_restored"


def probe(step, wheel):
    from trade_compass_agent.config import load_app_config

    verify = runpy.run_path(str(HERE / "release_acceptance.py"))["verify_installed_wheel"]
    artifact = verify(Path(wheel))
    config = load_app_config()
    if (config.data_dir != Path.cwd() / "data" or config.memory_dir != Path.cwd() / "memory"
            or sys.flags.optimize or not sys.flags.isolated):
        raise RuntimeError("requires isolated Python and disposable roots")
    if step == "candidate":
        seed()
    startup = asyncio.run(exercise_service(step, config))
    body = json.dumps(projection(config), sort_keys=True, ensure_ascii=False).encode()
    return dict(step=step, startup=startup, artifact=artifact, history_sha256=hashlib.sha256(body).hexdigest())


def run(candidate, fallback_python, fallback, output):
    with candidate.open("rb") as first, fallback.open("rb") as second:
        identical = hashlib.file_digest(first, "sha256").digest() == hashlib.file_digest(second, "sha256").digest()
    if identical:
        raise ValueError("a second installation of the same wheel cannot demonstrate rollback")
    if output.is_relative_to(HERE.parent):
        raise ValueError("choose a new directory outside the checkout")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    result = dict(passed=False, steps=[])
    try:
        with tempfile.TemporaryDirectory(dir=output) as folder:
            root = Path(folder)
            (root / "config.yaml").write_text("llm:\n  provider: disabled\ndata_provider: sample\n")
            (root / ".env").touch()
            env = dict(PATH=os.defpath, HOME=folder, TMPDIR=folder, CODEX_HOME=str(root / "codex"),
                       TRADE_COMPASS_HOME=folder, TRADE_COMPASS_ENV_FILE=str(root / ".env"),
                       TRADE_COMPASS_CONFIG=str(root / "config.yaml"),
                       TRADE_COMPASS_DATA_DIR=str(root / "data"),
                       TRADE_COMPASS_MEMORY_DIR=str(root / "memory"))
            for step, python, wheel in (
                ("candidate", sys.executable, candidate),
                ("fallback", fallback_python, fallback),
                ("restart", fallback_python, fallback),
                ("return", sys.executable, candidate),
            ):
                command = [
                    python, "-IB", "-c",
                    "import json,runpy,sys; "
                    "print(json.dumps(runpy.run_path(sys.argv[1])['probe'](*sys.argv[2:])))",
                    str(Path(__file__).resolve()), step, str(wheel),
                ]
                with (output / f"{step}.log").open("w") as log:
                    raw = subprocess.check_output(command, cwd=root, env=env, stderr=log, timeout=180)
                row = json.loads(raw)
                result["steps"].append(row)
                first = result["steps"][0]
                if step == "fallback" and row["artifact"]["package"] == first["artifact"]["package"]:
                    raise RuntimeError("rollback must load a separate installation")
                if row["history_sha256"] != first["history_sha256"]:
                    raise RuntimeError(f"{step} changed the visible history or permissions")
            result["passed"] = True
    finally:
        (output / "acceptance.json").write_text(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--fallback-python", type=Path, required=True)
    parser.add_argument("--fallback-wheel", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    # Preserve the venv interpreter symlink.
    run(args.wheel.resolve(), args.fallback_python.absolute(), args.fallback_wheel.resolve(),
        args.output.resolve())
