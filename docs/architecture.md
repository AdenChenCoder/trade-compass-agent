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
