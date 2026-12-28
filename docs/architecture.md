# Architecture

Trade Compass is a local-first application with Web, CLI, API, and scheduled
workflow surfaces over the same Python runtime.

```mermaid
flowchart LR
    UI["Web / CLI / API"] --> Agent["Agent loop"]
    Agent --> Tools["Market and research tools"]
    Agent --> Skills["Skill summaries → on-demand body"]
    Agent --> Specialists["Specialist assets"]
    Tools --> Data["Runtime data"]
    Agent --> Memory["Memory vault"]
    Scheduler["Scheduled jobs"] --> Agent
```

## Bot runtime

[Bot work and approvals](bots.md) extend the existing execution ledger. The
computer owns durable work, observation history and approval decisions.
SessionStore retains user transcripts. Web and paired mobile clients use the
same records. Installed built-in Skills are read-only package assets. Runtime
Skills and private memory belong in the writable memory vault.

[Offline discovery replay](discovery-replay.md) evaluates autonomous topic selection
against frozen evidence. An explicitly bound isolated plan can also use the
[Bot work scheduler](discovery-replay.md#isolated-bot-work-integration).
An [incremental shadow run](discovery-replay.md#isolated-incremental-market-observations)
can supply dated public market observations to this binding. Immutable input
receipts live under the isolated data directory. Topic decisions, evidence
excerpts and the cursor share the Bot ledger. No background discovery
provider is enabled by default. The [daily service](bot-discovery-native-daily.md) takes the
owner's per-Bot settings from the Bot database. The earlier [opt-in resident
binding](bot-discovery-history.md#native-resident) retains ownership of existing research.
Both use the Web service observation pool and shared work queue. The [public observation worker](bot-discovery-architecture.md)
uses the configured Codex provider and Bot service admission. The
[local review interface](bot-discovery-delivery.md) reconstructs decisions from
that same ledger. Explicit feedback has its own append-only revisions.
The delivery worker can publish a current, evidence-backed decision to the
same Bot's conversation with permission. A local notification requires a
separate grant. A user can attach a decision to versioned read-only work.
Feedback, publication and research cannot place trades.

Daily observation and admission share the existing scheduler, ledger and
recovery protocol. Daily Codex research receives the current issuer inventory
directly. Replay-only ranking, sector selection and allocation stay on the
explicit plan path. Restart resumes rotation at the next ready Bot after the
owner's last committed discovery claim. A poll or rejected claim does not move
that position. Queue rotation cannot preempt an active turn.

A captured condition belongs to the latest open hypothesis under the current
grant. The observation transaction records its identifier, parent day and
reasons before model admission. The review and workspace projections fold
these facts together with completed reports, counting a given day once per
hypothesis. Only a new decision for that hypothesis clears the pending state.
Historical reports without separate observations remain readable as recorded.

The [research book](../src/trade_compass_agent/bots/discovery_book.py) owns
the SQLite representation of the book and its active workspace. The scheduler
opens or releases a workspace in the Bot job transaction. Owner actions load
the same snapshot and update the existing book. A run with a separate workspace
requires its matching progress row. Older runs with embedded checkpoints remain
readable. A missing workspace blocks continued execution and still permits
the owner to disable daily research. See [upgrade and recovery](development-production.md).

## Repository map

| Path | Responsibility |
| --- | --- |
| `src/trade_compass_agent/runtime/` | Agent loop, context, tools, Skills, specialists |
| `src/trade_compass_agent/web/` | FastAPI application and HTTP contracts |
| `apps/web/` | React workbench source |
| `.trade-compass/skills/` | Built-in Skill source |
| `src/trade_compass_agent/workflows/` | Packaged workflow assets |
| `config/` | Source and installed-package defaults |
| `schemas/` | Input/output validation contracts |
| `tests/` | Consumer and component verification |
| `scripts/` | CI, build, security, and release checks |

## State ownership

- Package files and built-in assets are read-only after installation.
- `data_dir` owns operational records, caches, runs, and audit data.
- `memory_dir` owns durable knowledge, rules, and runtime-created Skills.
- Backups and exports are recovery artifacts, not replacements for live state.

### A-share trading dates

The background scheduler, automatic Bot supervisor and live discovery watcher
share the [SSE annual closing notices](https://www.sse.com.cn/disclosure/dealinstruc/closed/list/).
They check the current Shanghai year and, in December, the next year as well.
Only missing years need a download. Each owner polls at startup, a change of
Shanghai day and hourly. A per-year file lock and a six-hour retry time shared
across restarts prevent duplicate requests. The public read is cancellable
and cannot commit a late result. No network request runs inside a job claim,
a database transaction or a calendar query.

An installed year takes precedence. Other years are validated as a whole
before atomic storage in `data_dir/trading-calendar/YYYY.json`. The cache records
the official URL, document hash, acquisition time, dated closures and
reopening days. Readers verify its digest and intervals after replacement
or a restart. If the cache is missing or invalid, readers consult the
XSHG calendar library and finally use weekday estimates. Estimates produce
an explicit warning in service logs, the job list and scheduler status.
A later successful check supersedes the estimate without a restart.
The cache is derived public data. Preserve it during upgrades. A damaged
file can be set aside for a fresh check without editing any Bot ledger.

## Package asset boundaries

- Source Skills under `.trade-compass/skills/` are packaged as
  `trade_compass_agent/builtin_skills/` in a wheel.
- Source and packaged configuration defaults are separate files; changes must
  preserve equivalent behavior through both supported entry points.
- Editable and release installations resolve frontend assets differently. Follow
  [development and production](development-production.md) when serving a preview
  or verifying the installed UI.
- Source distributions exclude workspace `node_modules` independently of Git
  ignore discovery. Check archive contents and rebuild the wheel from the source
  distribution before accepting package changes.

## Extension boundaries

- Add reusable workflow guidance as a Skill.
- Add deterministic data access or calculation as a runtime tool. Instrument
  research tools take the requested security as input. Keep individual tickers
  out of tool implementations, Bot routing and report processing.
- Add a focused reasoning role as a specialist asset.
- Add a repeatable multi-step scheduled product flow as a workflow.
- Add Web presentation behavior under `apps/web/` without duplicating backend
  business rules.
