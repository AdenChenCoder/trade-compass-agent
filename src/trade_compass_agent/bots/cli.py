"""CLI consumer of the same BotService used by Web and paired mobile."""
import json
import sys
from pathlib import Path

from trade_compass_agent.bots.decisions import DecisionCreateInput, DecisionRemoveInput, DecisionUpdateInput
from trade_compass_agent.bots.models import (
    ControlInput,
    CreateBot,
    MessageInput,
    ResolveAttentionInput,
    ResponsibilityInput,
    UpdateBot,
)
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.command_catalog import command_help
from trade_compass_agent.config import load_app_config


def configure_parser(parser):
    actions = parser.add_subparsers(dest="bot_action", required=True)
    for name in ("list", "show", "create", "update", "message", "control", "responsibility", "resolve", "decisions", "labs", "why"):
        action = actions.add_parser(name, help=command_help("bot", name))
        action.add_argument("--json", action="store_true", help="Emit JSON (the default)")
        if name == "list":
            action.add_argument("--init-primary", action="store_true", help="Provision the primary Chief Bot if not yet initialized")
        elif name == "decisions":
            changes = action.add_mutually_exclusive_group()
            changes.add_argument("--add", metavar="FILE", help="Save a human decision from JSON")
            changes.add_argument("--edit", nargs=2, metavar=("ID", "FILE"), help="Edit a decision from JSON")
            changes.add_argument("--remove", nargs=2, metavar=("ID", "FILE"), help="Archive a decision using a revisioned JSON request")
        elif name not in {"create"}:
            action.add_argument("bot_id")
        if name == "labs":
            action.add_argument("--lab-id")
        if name == "why":
            selection = action.add_mutually_exclusive_group()
            selection.add_argument("--event", help="Trace an event and its recorded outcome")
            selection.add_argument("--work", help="Trace the recorded history for a work item")
            selection.add_argument("--date", help="List events on a Shanghai date (YYYY-MM-DD)")
            selection.add_argument("--suppressed", action="store_true", help="List proposals skipped by your decisions over the last seven days")
            action.add_argument("--before", type=int, help="Continue from the previous page's next_before cursor")
        if name == "resolve":
            action.add_argument("attention_id")
        if name in {"create", "update", "message", "control", "responsibility", "resolve"}:
            action.add_argument("file", help="JSON request with a stable request_id")


def run(args):
    try:
        config = load_app_config()
        service = BotService(config.data_dir, config.memory_dir)
        action = args.bot_action
        if action == "list":
            if getattr(args, "init_primary", False):
                service.ensure_primary_bot()
            result = {"primary_bot_id": service.primary_bot_id(), "bots": service.list()}
        elif action == "show":
            result = service.snapshot(args.bot_id, config=config)
        elif action == "decisions":
            if args.add:
                request = DecisionCreateInput.model_validate_json(Path(args.add).read_text(encoding="utf-8"))
                result = service.create_decision(request, actor="cli")
            elif args.edit or args.remove:
                record_id, file = args.edit or args.remove
                model, handler = (DecisionUpdateInput, service.update_decision) if args.edit else (DecisionRemoveInput, service.remove_decision)
                request = model.model_validate_json(Path(file).read_text(encoding="utf-8"))
                result = handler(record_id, request, actor="cli")
            else:
                result = {"decisions": service.decisions.list_records()}
        elif action == "labs":
            result = service.labs(args.bot_id, args.lab_id, config=config)
        elif action == "why":
            result = service.why(args.bot_id, event_id=args.event, before=args.before, work_id=args.work, day=args.date,
                                 suppressed=args.suppressed)
        elif action == "resolve":
            request = ResolveAttentionInput.model_validate_json(Path(args.file).read_text(encoding="utf-8"))
            result = service.resolve(args.bot_id, args.attention_id, request, actor="cli", config=config)
        else:
            model = {"create": CreateBot, "update": UpdateBot, "message": MessageInput, "control": ControlInput, "responsibility": ResponsibilityInput}[action]
            request = model.model_validate_json(Path(args.file).read_text(encoding="utf-8"))
            handler = {"create": service.create, "update": service.update, "message": service.send, "control": service.control, "responsibility": service.add_responsibility}[action]
            if action == "control":
                result = handler(args.bot_id, request, config=config)
            elif action == "message":
                result = handler(args.bot_id, request, actor="cli")
            else:
                result = handler(request) if action == "create" else handler(args.bot_id, request)
    except (BotError, PermissionError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
