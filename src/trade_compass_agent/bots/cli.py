"""CLI consumer of the same BotService used by Web and paired mobile."""
from datetime import date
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
    for name in ("list", "show", "create", "update", "message", "control", "responsibility", "resolve", "decisions", "labs", "why", "discover", "discovery", "discovery-settings", "discovery-work", "discovery-recovery", "discovery-feedback", "discovery-control"):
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
        if name == "discovery":
            view = action.add_mutually_exclusive_group()
            view.add_argument("--destinations", action="store_true", help="List this Bot's eligible read-only work")
            view.add_argument("--settings", action="store_true", help="Read the owner-approved daily research settings")
            view.add_argument("--accounts", action="store_true", help="List eligible local simulated accounts and ledger version")
            view.add_argument("--account", help="Read this local paper account against the latest frozen market pair")
            action.add_argument("--relative-growth-range", nargs=2, type=float, metavar=("LOW", "HIGH"),
                                help="Local sensitivity only. Candidate / held EPS growth factors over the same "
                                     "horizon (not percentages). Requires --account and --switch-cost-bps.")
            action.add_argument("--comparison-criteria", metavar="FILE",
                                help="Optional local JSON conditions (horizon_months, max_scenario_loss_pct, "
                                     "min_median_amount_wan). Requires --account.")
            action.add_argument("--switch-cost-bps", type=float,
                                help="Local --account scenario only. Total switching cost deducted from capital "
                                     "before reinvesting, in basis points. Omit if unknown.")
            view.add_argument("--reviews", action="store_true", help="Show local research previews and feedback")
        if name == "discover":
            for field in ("start", "end", "period"):
                action.add_argument("--" + field, type=date.fromisoformat, required=True)
            action.add_argument("--native-research", action="store_true",
                                help="Let Codex investigate public markets and explicitly authorized benchmarks with optional "
                                     "sandboxed Python on macOS. Local history by default. Use --local-updates for current local alerts.")
            action.add_argument("--independent-review", action="store_true",
                                help="Allow the native researcher to request additional independent public research when needed")
            action.add_argument("--native-web", action="store_true",
                                help="Allow current public web searches for the latest completed session only. "
                                     "Requires --native-research, incompatible with historical replay.")
            action.add_argument("--resume-native", action="store_true",
                                help="Continue interrupted native work from committed evidence on the same day.")
            action.add_argument("--comparison-symbol", action="append", metavar="CODE",
                                help="Explicitly send this public benchmark to Codex during this run (repeatable). "
                                     "It may be retained in research history. No account is required.")
            action.add_argument("--share-position-symbols", action="store_true",
                                help="With --research-account, send matched position codes to Codex as public benchmarks "
                                     "for this process. This can reveal holdings and remain in research history.")
            action.add_argument("--research-account", metavar="ACCOUNT",
                                help="For this process only, allow Codex to see relevant industry names and research public peers")
            action.add_argument("--continuous", action="store_true",
                                help="With --watch, continue after the initial window and follow new reporting periods")
            action.add_argument("--extend-window", action="store_true",
                                help="Continue the same Bot from its settled final session with a later end date and optionally a newer reporting quarter")
            action.add_argument("--review-lessons", action="store_true",
                                help="Compare verified prior public hypotheses when selecting research")
            action.add_argument("--method-memory", choices=("cases", "reflect", "transfer"),
                                help="Review prior public cases during evidence selection, optionally compare methods")
            action.add_argument("--brief-at", help="Combine local reminders at HH:MM Shanghai time during --watch")
            action.add_argument("--local-updates", action="store_true",
                                help="Publish eligible live studies to this Bot's conversation and local inbox")
            mode = action.add_mutually_exclusive_group()
            mode.add_argument("--watch", action="store_true", help="Stay active for the configured post-close window")
            mode.add_argument("--as-of", type=date.fromisoformat, help="Explicit historical observation date")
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
        if name in {"create", "update", "message", "control", "responsibility", "resolve", "discovery-settings", "discovery-work", "discovery-recovery", "discovery-feedback", "discovery-control"}:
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
        elif action in {"discover", "discovery", "discovery-settings", "discovery-work", "discovery-recovery", "discovery-feedback", "discovery-control"}:
            from trade_compass_agent.bots import discovery, discovery_review, discovery_settings, discovery_work
            if action == "discover":
                result = discovery.run(service, config, args)
            elif action == "discovery-work":
                request = discovery_work.Assignment.model_validate_json(Path(args.file).read_text(encoding="utf-8"))
                result = discovery_work.assign(service, args.bot_id, request)
            elif action == "discovery-recovery":
                request = discovery_settings.Recovery.model_validate_json(Path(args.file).read_text(encoding="utf-8"))
                result = discovery_settings.recover(service, config, args.bot_id, request)
            elif action == "discovery-settings":
                request = discovery_settings.Change.model_validate_json(Path(args.file).read_text(encoding="utf-8"))
                result = discovery_settings.configure(service, config, args.bot_id, request)
            elif action == "discovery-control":
                request = discovery_review.ResearchControl.model_validate_json(Path(args.file).read_text(encoding="utf-8"))
                result = discovery_review.control_research(service, args.bot_id, request)
            elif action == "discovery-feedback":
                feedback = discovery_review.Feedback.model_validate_json(Path(args.file).read_text(encoding="utf-8"))
                result = discovery_review.react(service, args.bot_id, feedback)
            elif not args.account and getattr(args, "comparison_criteria", None) is not None:
                raise ValueError("比较条件仅用于本机账户对照。")
            elif not args.account and (getattr(args, "switch_cost_bps", None) is not None
                                       or getattr(args, "relative_growth_range", None) is not None):
                raise ValueError("换仓成本仅用于本机账户对照。")
            elif getattr(args, "destinations", False):
                result = discovery_work.destinations(service, args.bot_id)
            elif getattr(args, "settings", False):
                result = discovery_settings.view(service, config, args.bot_id)
            elif getattr(args, "accounts", False):
                result = discovery_settings.accounts(service, args.bot_id)
            elif args.reviews:
                result = discovery_review.inbox(service, args.bot_id)
            elif args.account:
                criteria = None
                if getattr(args, "comparison_criteria", None) is not None:
                    try:
                        data = Path(args.comparison_criteria).read_text(encoding="utf-8")
                        criteria = discovery_settings.Criteria.model_validate_json(data)
                    except (OSError, ValueError):
                        raise ValueError("无法核对本机比较条件。请检查文件及期限、风险和成交额格式。") from None
                result = discovery.portfolio_history(service, args.bot_id, args.account, criteria=criteria,
                                                     cost_bps=getattr(args, "switch_cost_bps", None),
                                                     growth_range=getattr(args, "relative_growth_range", None))
            else:
                result = discovery.history(service, args.bot_id)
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
