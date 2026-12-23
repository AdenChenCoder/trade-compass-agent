# CLI reference

The command line is organized around user journeys and resource/action pairs:

```text
trade-compass <resource> <action>
```

Run `trade-compass commands` for the canonical catalog or
`trade-compass commands --json` for machine-readable metadata. The same catalog
is available from `GET /api/agent/commands`.

## First-run commands

```bash
trade-compass setup
trade-compass configure
trade-compass doctor
trade-compass serve --open
trade-compass agent "今天 A 股市场怎么样？"
```

`setup` launches the guided wizard for installed applications. `configure` is
an alias for rerunning it. Use `setup --non-interactive` for template-only
automation, or `setup --wizard` to opt into the wizard from a source checkout.
In the wizard, use `↑/↓` to navigate, `Space` to toggle multi-select choices,
and `Enter` to confirm the current item.

## Development

From a source checkout, start the hot-reloading API and Web UI together:

```bash
TRADE_COMPASS_DATA_DIR="$PWD/temp/development/data" \
TRADE_COMPASS_MEMORY_DIR="$PWD/temp/development/memory_vault" \
uv run trade-compass dev --port 19706 --no-scheduler --open
```

This starts the API on `127.0.0.1:19706` and Vite on `127.0.0.1:3000`, with
separate development data and memory and no scheduled jobs. Both stop together
on `Ctrl+C`. Keep production channels and mobile access disabled in development
configuration. The installed production service can continue on `19704` with
its own state; do not run source `service` commands against it.

## Research and automation

```bash
trade-compass market-pulse
trade-compass data check 600519 510300
trade-compass jobs list
trade-compass jobs run close
trade-compass audit recent --limit 20
trade-compass evaluate --limit 100
```

`evaluate` reads local daily bars without fetching prices. The entry is the
session after the signal's first trading session. Returns require consecutive
closed sessions after entry. `waiting_for_session_count` counts signals whose
next required close is still ahead. `missing_daily_bar_count` counts signals
missing a required close already due in readable history. `unavailable_count`
counts signals that could not be evaluated, including unreadable or absent
cache files. Rerun after the cache refreshes to include new closes.

## Memory

```bash
trade-compass memory reindex
trade-compass memory bootstrap --dry-run
trade-compass memory contradictions
```

## Recovery and services

```bash
trade-compass backup create
trade-compass backup inspect path/to/backup.zip
trade-compass restore path/to/backup.zip
trade-compass service status --json
trade-compass service verify --json
```

Restore and import commands preview changes unless `--force` is supplied.
When an archive replaces the active rules in a different format, the preview
lists the superseded rules files that will be removed. Applying the archive
first creates a backup of current state.

## Compatibility aliases

Earlier flat commands such as `data-check`, `run-job`, `memory-reindex`, and
the `scheduler` group remain accepted. New documentation uses canonical grouped
commands. Scripts can discover aliases through `trade-compass commands --json`.

Shell commands and Web chat commands are different surfaces. In Web chat,
`/skill <name>` selects an application Skill; it does not invoke a shell
command.
