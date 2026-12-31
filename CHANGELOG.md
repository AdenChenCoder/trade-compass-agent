# Changelog

This project follows [Semantic Versioning](https://semver.org/) and records user-visible changes here.

## [Unreleased]

## [0.6.1] - 2027-01-01

- Intraday paper trading can use valid quotes collected after a task starts.
  An unfinished minute bar still cannot establish a closing price.
- Scheduled note checks leave Skill instructions out of the evidence budget.
  Morning plans can record proposed actions while factual claims still need evidence.
- Daily and weekly reviews distinguish unsupported statistics from timing and
  ledger conflicts. Signal evaluation uses closed daily bars and separates
  pending sessions, missing bars and unavailable data.
- Update the Web and mobile development dependencies ws and glob to fix
  security advisories.

## [0.6.0] - 2026-12-30

- Opt into daily research for individual Bots. They can investigate market
  developments while you work, revisit earlier findings and post updates or
  corrections in the main conversation. Pause or take over a follow-up.
- Compare holdings with alternatives after granting read-only access and
  approving symbol sharing. Optional account constraints stay on this device.
- Use the Shanghai Stock Exchange annual holiday schedule for trading-day
  jobs and Bot reviews. Missing years are checked automatically. The job list
  warns when the scheduler has to estimate trading days from weekdays.

## [0.5.24] - 2026-12-04

- Show live tool progress in Web Agent conversations and keep the final status
  alongside the saved reply. Refreshing or reconnecting restores the active turn.
- Preserve drafts and reading position during updates. Keep tool-round text in
  model context and show the same final answer in the live view and history.
- Label unavailable data and unconfirmed tool results separately. Stopping a
  turn retains completed tool results and prevents late results from updating it.
- Fix false workflow-schema errors in installed packages.

## [0.5.23] - 2026-12-04

- Remove the overall Agent task timeout so long-running work can finish. Model
  requests retain individual wait limits, and API Agent turns support up to
  60 model rounds.
- Preserve completed work when a task stops and prevent cancelled runs from
  publishing late results or committing paper trades. On restart, reconcile
  unconfirmed trades by their original IDs without sending them again.
- Preserve individual intraday stock assessments as they are submitted. When
  required assessments are missing, the original Agent can submit the rest and
  the run shows any unresolved items alongside verified fills.

## [0.5.22] - 2026-12-03

- Limit end-of-day review attribution to the report day and weekly performance
  to the current and previous seven-day periods in the simulation ledger.
- Show replayed corrections alongside their original reviews, retaining the
  original report and earlier correction revisions.

## [0.5.21] - 2026-12-03

- Include all morning short-stock candidates in each intraday round and
  review the highest L5 ratings first.
- Retrieve enough completed daily bars when a provider includes a partial
  current session. Retry the affected symbols when their history is missing.
- Recover individual intraday judgments already supported by the report and
  retain missing judgments as incomplete in the end-of-day review.

## [0.5.20] - 2026-12-02

- Restore short-stock candidate coverage from the morning screen through
  intraday evaluation and the end-of-day review. Keep complete ratings with
  zero buy signals distinct from missing assessments or market evidence.
- Recover signal tracking and its decision history after interrupted paper
  fills. Retain pending portfolio reviews when market evidence is unavailable.
- Label reported prices and units in scheduled reports and preserve explicit
  gaps when required inputs or conclusions are missing.

## [0.5.19] - 2026-12-02

- Show the latest knowledge assessment, its reason and earlier reviews inline.
  Keep assessment history accessible for merged entries and preserve separate
  assessments recorded in the same second.
- Restore Windows Gradle batch path resolution in the mobile build tooling.

## [0.5.18] - 2026-12-01

- Keep investment-rule identities and disabled states through edits, upgrades,
  Agent session continuation and concurrent changes. Show rule files that will
  be replaced during restore or import, and save a recovery backup before applying.
- Recover daily jobs within the scheduler's grace period after a brief interruption.
  Custom scheduled reports retain the original answer and show whether required
  content remains incomplete even when execution finishes.
- Clarify manual paper-trade quantities, preserve drafts across account changes,
  and improve workbench status labels, chart loading and recovery states.
- Let mobile PWA users reopen a deferred update, with a new prompt when another
  version becomes available. Preserve the active conversation and draft on update.
- Update React Router and the mobile build dependencies to patched versions.

## [0.5.17] - 2026-11-30

- Whitespace-only stream deltas no longer paint a blank assistant bubble or
  collapse the live tool trace into 「工具调用 (N)」. Visible reply text and
  the tool-call chip still appear as before.

## [0.5.16] - 2026-11-28

- Evaluate emitted `trading_signal` audit records alongside legacy
  `recommendation` events across `trade-compass evaluate`, rule attribution and
  daily/weekly post-market summaries. Validate historical bar-cache date
  coverage so missing early bars remain explicit gaps instead of shifting entry
  dates, and align signal audit timestamps to the `Asia/Shanghai` market clock.
- Link autonomous paper buys to tracked `TradingSignal` records atomically
  under the portfolio transaction lock when no prior `signal_id` is supplied,
  reclassify non-entry (`hold`/`sell`) signals as `observed`, and add preview-first
  `trade-compass signals reconcile [--apply]` to archive stale pending entries
  and link unambiguous historical fills with a recovery backup.
- Preserve `trade_rejected` on pre-flight paper-trade validation errors so
  rejected calls are not reported as unavailable tools, and reconcile
  interrupted `place_paper_trade` calls against the ledger without replaying
  orders.
- Verify scheduled `trade-log` and `market-notes` writes against full turn
  receipts while keeping planned stop-loss/target levels intact, and isolate
  daily-note validation failures, EastMoney sector-board failover to Sina, and
  channel delivery retries from marking completed scheduled runs as degraded.
- Filter recall echoes and raw tool key-value summaries before Dreaming
  promotion, judge knowledge candidates on refined rules, resolve deferred
  post-market reflections against held or closed positions, and silence normal
  WeChat long-poll idle timeouts.

## [0.5.15] - 2026-11-26

- Keep only vermilion, glacier cyan and berry palettes on desktop and mobile.
  Use glacier for first use, Restore Default and retired palette preferences,
  preserving existing supported choices, drafts and device pairings.
- Align mobile palette previews in one row and use glacier for startup surfaces.

## [0.5.14] - 2026-11-22

- Update the mobile connection SDK to Tailscale 1.104.7, retaining Go 1.27.4.
  Keep established encrypted sessions usable during discovery-key updates and
  catch network availability changes during connection startup. Retain the
  original public address, node identity, paired devices and application history.

## [0.5.13] - 2026-11-19

- Keep local LM Studio and Ollama sessions on a stable prompt prefix so later
  rounds reuse the cached prefix. Tool-round reasoning stays available on later
  rounds, and the closing answer keeps the same tool definitions.
- Run LM Studio and Ollama specialists one at a time, including debate research,
  so a single loaded local model handles one generation at a time. Every
  specialist still runs. Other providers keep parallel dispatch. Serial local
  specialists take longer on the clock.
- Research depth, conversation history, context budgets, summary and protection
  thresholds, and the tool-round limit remain at their previous settings.
  History and tool results keep their existing length.

## [0.5.12] - 2026-11-18

- Preserve packet-filter rejection categories in private mobile diagnostics so
  failures before TLS handling remain observable, without retaining packet
  contents or changing permissions, reconnect behavior, identity or pairing.
  This improves investigation and does not claim to resolve intermittent
  public-ingress failures.

## [0.5.11] - 2026-11-18

- Build the mobile connection helper with Go 1.27.4 to fix TLS ClientHello
  compatibility with network inspection devices. Retain normal certificate
  verification and default hybrid key exchange, without changing the Tailscale
  SDK, public address, node identity or paired devices.

## [0.5.10] - 2026-11-18

- Deliver ordinary task reports as the agent wrote them, without mandatory
  content review, structured rewriting or review-driven publication failures.
  Unreviewed reports are not labelled fact-checked. Actual data failures,
  execution limits and uncertain operation outcomes remain visible.
- Render current execution outcomes from original operation receipts, keeping
  confirmed trades distinct from rejections and unknown outcomes. Preserve the
  original answer, receipts and historical records without replaying operations.
- Review the quality of lessons learned from saved reports and records before
  adding them to searchable memory. Retain historical dates, conditions and
  uncertainty; unavailable or rejected learning does not retract the report.
  Keep existing direct memory, scheduled memory, knowledge and Skill rules at
  their previous scope, without the new blanket factual review of all writes.
- Present scheduled task reports as natural paragraphs with expandable sources on
  mobile. Keep original evidence, calculation results and incomplete-task status
  available.
- Preserve expanded sources and citation focus through mobile background refresh,
  while retaining full-message copy and new-content updates.
- Build memory extracts from complete selected records without rewriting them,
  and make truncated memory search results explicit.
- Show normal unreviewed task steps as generated reports rather than exposing
  internal verification JSON. Keep report text and actual error messages visible.
- Require Soup Sieve 4 or later to include its selector-performance security fix.
- Require dnspython 2.9.2 or later to include its zone parser resource-use fix.
- Temporarily except GHSA-fc5q-39xc-vjpf in the build/test-only picomatch
  dependency, with user authorization while no patched version is available.
  Remove the exception when a patched version becomes available; other dependency
  and signature checks remain enabled.

## 0.5.9

- Preserve full history when an interactive follow-up switches from a scheduled
  native execution. Resume cursors now describe the context actually supplied;
  narrower native history cannot silently stand in for the complete transcript.
- Includes the report recovery changes prepared in 0.5.8. That release workflow
  was stopped before publication when this native continuation case was found.

## 0.5.8

- Review model-declared gaps against the requested task and verified report
  content. Out-of-scope limitations and already-present information no longer
  create false incomplete reports; real gaps and unavailable reviews stay visible.

- Show the report composer one actual rendered fact so observation dates and
  units supplied by the renderer are not mistaken for missing evidence. Unknown
  observation times remain explicitly unknown; retrieval time is not promoted.

- Start each scheduled execution with fresh model context so earlier same-day
  answers and tool receipts cannot suppress current data acquisition. Preserve
  daily session IDs and all prior messages, including after restart.
- Apply the same execution boundary to native agent threads while retaining
  normal interactive conversation continuation.
- Complete the 0.5.6 recovery with the report transport and bounded repair fixes
  from 0.5.7. Production acceptance of 0.5.7 exposed the continued-execution
  defect; existing records remain readable without replaying business actions.

## [0.5.7] - 2026-11-12

### Fixed

- Keep large scheduled reports within the model input budget by losslessly
  encoding repeated evidence metadata and using temporary short references.
  Persist original fact IDs, values, scopes and receipts unchanged.
- Resolve judgments that cite report observations to their original evidence,
  with independent semantic review and rejection of unknown or recursive refs.
- Accept percentage-based observation plans using the evidence producer's type,
  while retaining unit checks and keeping plans distinct from executed trades.
  Give bounded repairs exact source context and calculation constraints.
- Preserve valid report items when another item has an invalid structure. Keep
  unresolved items incomplete and retain composition inputs and failed model
  responses for reproducible, read-only diagnosis and repair.
- Enforce the report schema during LM Studio generation while preserving
  Qwen's non-thinking formatting template. Bounded repairs replace unresolved
  items without rewriting verified content; invalid provider output is still rejected.

## [0.5.6] - 2026-11-11

### Fixed

- Allow report judgments to reference validated calculations with their original
  operand values, dates, units and tool receipts. Resolve references independently
  of report order while rejecting unknown, cyclic, ambiguous and incompatible
  evidence; semantic review still decides whether a calculation supports a claim.

## [0.5.5] - 2026-11-11

### Changed

- Rename the phone connection destination to Settings and redesign device status,
  appearance previews, conversations, task messages and bottom navigation. Keep
  all four palettes, existing pairing, history and notification preferences.
- Show submitted messages immediately and consolidate sending, waiting and
  recovery feedback beside the reply. Once accepted, let users prepare their next
  draft without sending it until the current reply finishes.
- Open long replies at their beginning, preserve the reading position in earlier
  history, and offer explicit navigation to new replies. Respect reduced motion,
  keyboard space and narrow screens.

### Fixed

- Preserve a new draft that repeats the previous question through status updates
  and reopening. Uncertain sends retain their original request ID for explicit
  retries, without adding duplicate messages to computer history.

## [0.5.4] - 2026-11-11

### Fixed

- Keep scheduled business requirements separate from execution and presentation
  instructions during report verification. Complete reports no longer degrade
  because scheduler formatting rules are counted as missing analysis; genuine
  evidence gaps still remain visible and incomplete.

## [0.5.3] - 2026-11-11

### Fixed

- Publish scheduled reports from verified tool receipts and typed facts,
  calculations, conditions and judgments. Report wording no longer determines
  whether an otherwise valid scheduled report fails verification.
- Preserve verified content alongside unresolved items, distinguish incomplete
  reports from execution failures, and retain those states in task history and
  workflow results. Incomplete runs remain excluded from automatic learning.
- Carry exact specialist receipts through report verification with isolated
  invocation scopes. Report correction remains read-only and shares the original
  execution deadline; existing account, session and device records are preserved.

## [0.5.2] - 2026-11-09

### Fixed

- Keep the macOS mobile connection proxy available during full application
  startup, when market-data imports have already set proxy exclusions. Explicit
  proxy overrides, including empty settings, remain authoritative. This fixes
  the startup path missed by 0.5.1's isolated proxy checks.

## [0.5.1] - 2026-11-09

### Fixed

- Restore mobile connection startup and reconnection on macOS networks using
  a local HTTPS proxy, including TUN proxies with synthetic DNS addresses. Pass
  the configured local proxy to the isolated connection component without
  forwarding unrelated credentials or changing system network settings.

### Compatibility

- Existing phone addresses, device identities, pairings, history, TLS certificate
  verification and Tailscale routing-loop protection remain unchanged.

## [0.5.0] - 2026-11-04

### Added

- Four selectable color palettes shared by the Web workbench and phone UI,
  including a dark appearance, matching logo colors and a browser-local preference.
- A responsive workspace shell, clearer module navigation and focused reading
  layouts for skills, audit events, settings, rules, memory and scheduled jobs.
- A full-width phone conversation view, bottom navigation, connection overview,
  palette previews and question suggestions that fill the composer without sending.
- Keyboard-operable tabs, channel popovers, exact skill-source reading and short
  interaction transitions that respect reduced-motion preferences.

### Fixed

- Preserve drafts when switching settings panels or choosing appearance; avoid
  replacing existing message text or attachments with a welcome suggestion.
- Distinguish initial loading, failed reads and confirmed empty phone collections,
  retaining cached history during connection recovery.
- Keep older Web preview chunks available across rebuilds so open tabs can still
  navigate; retain mainline route-load recovery without automatic reloads.
- Carry forward the published 0.3.1 report-validation fixes for verified issuer
  headings, sector labels and date/weekday consistency. Existing report evidence
  requirements and investment execution rules remain in force.

### Compatibility

- Existing strategy hypothesis and backtest controls remain available. This release
  does not include the separate in-progress continuous-research workflow.
- Appearance is stored per browser origin, independently of account data and phone
  pairing. Restoring the default does not modify sessions or investment records.

## [0.4.0] - 2026-11-01

### Added

- Optional native Codex connection for conversations, business tools, specialists
  and model-backed tasks. Application history and authorization remain in the
  workbench; native threads use a separate runtime directory. Validated with
  Codex CLI 0.165.0, file-based login and `gpt-6.1-sol`.
- PNG, JPEG and WebP inputs for Codex, retaining original images across process
  restart, application context compaction and native-thread reconstruction.
- Separate native tool-call and total-time budgets, with visible unfinished work
  and retained receipts when a task reaches its budget.

### Fixed

- Preserve application history while resuming native sessions, and avoid
  importing stale host history after an isolated native cache is lost.
- Keep failed or cancelled research incomplete through specialist dispatch and
  learning; retain committed operations without automatically replaying them.
- Persist background review counters per conversation across Web turns and
  restart, and index completed learning archives for subsequent searches.
- Distinguish completed fills, fees and order rejections from new investment
  advice while retaining evidence checks for recommendations and future plans.
- Preserve fetched versus returned data coverage, unknown volume units and
  partial failures when composing research evidence.
- Keep the active page, text and attachments when another page's resources fail
  to load. Recovery does not automatically refresh or resend a task.
- Exclude development dependencies from source distributions and keep the
  one-command installer pinned to the matching release version.

### Compatibility

- Existing API and local-model selections are retained on upgrade. Selecting
  Codex is explicit; its tool-call budget is distinct from API model rounds.
- Native support does not include Claude Code in this release. Bounded Sol
  checks do not establish identical model answers or long-term investment results.

## [0.3.0] - 2026-10-29

### Added

- Versioned strategy hypotheses and exploratory backtests shared by Web, CLI,
  and Agent tools, with explicit sample-data labels and fee-inclusive results.
- Model connection settings that retain per-provider choices and a recovery
  copy, plus local LM Studio context measurement and recorded model usage.

- Added a bundled mobile PWA for creating conversations, continuing the same
  Agent sessions as the desktop workbench, and reading paginated history.
- Added an in-app phone connection flow with managed Tailscale Funnel access,
  QR pairing, device-specific verification codes, and device revocation.
- Added opt-in task notifications with complete result details, notification
  navigation, offline recovery, and updates that preserve drafts and pairing.

- Optional autonomous paper trading in existing accounts, controlled by a
  persistent global switch during conversations and scheduled intraday analysis.

### Changed

- Prefer explicitly enabled paid data sources for supported data while retaining
  free defaults, source attribution, and failure fallbacks.
- Keep effective memory within the existing 3,000-character budget through
  candidate admission, merging, replacement, and retirement with preserved history.
- Support validated, versioned Skill changes in the writable vault, including
  overrides of packaged built-ins while preserving user pin protection.

### Fixed

- Refresh locked Python and frontend dependencies to pass the release security
  audit, including image, PDF, network and build-tool vulnerability fixes.

- Apply saved model choices to subsequent scheduled and channel tasks while
  preserving tasks already in progress.
- Bound timed-out or cancelled work and reject late trading and learning writes.
- Keep distinct background-review inputs and leave concurrent memory edits due
  for review rather than marking them reviewed against an older snapshot.
- Check current cash totals with their units and rounding while preserving dated
  historical statements and conditional plans.
- Preserve Chinese exact-phrase recall, focused conversation actions, mobile
  conversation controls with the keyboard open, and local health probes behind proxies.

- Review low-trust memory candidates against current rules and saved evidence,
  with independent verification before admission or retirement; retain
  inconclusive candidates and retry failed reviews without increasing capacity.
- Prevent direct revisions from bypassing candidate reassessment, and reject
  revision proposals evaluated against user rules that changed during review.
- Allow explicitly requested, audited reassessment of historical time-decay
  retirements, preserving prior versions and keeping review time separate from use.
- Recover legacy memory successor links from explicit migration records while
  leaving missing or ambiguous lineage unresolved.
- Keep temporary development documents under ignored `temp/` and exclude the
  entire directory from release archives; preserve application runtime data.
- Preserve memory revision history through confidence feedback and archival,
  including feedback on retained entries with identical historical copies.
- Distinguish exact memory deduplication from AI-reviewed merges and revisions,
  expose retained text and version history, and stop marking archived copies for review.
- Independently check explicit user orders against the complete request and actual
  execution before granting an autonomous-switch exemption.
- Keep scheduler polling responsive during long intraday runs, with atomic slot
  and same-job admission across concurrent executors.
- Preserve trading sessions from custom and other scheduled tasks, including
  rejected orders and autonomous hold decisions, for later review.
- Keep account limits, trade receipts, and final scheduled reports consistent
  across tools and workbench views.
- Apply the same asset and field validation to single and batch fundamentals.
- Preserve committed learning changes across partial failures and interrupted
  background-review retries.
- Exclude local diagnostic reports and runtime state from release archives.

## [0.2.2] - 2026-09-05

### Fixed

- Restored Agent conversation K-line charts after virtualized messages scroll
  off-screen and are later revisited, while retaining cached market data and
  avoiding duplicate requests.
- Updated locked Python and Web dependencies to versions that address newly
  disclosed vulnerabilities.

## [0.2.1] - 2026-08-04

### Fixed

- Kept the Web workbench usable when optional Kronos forecasting dependencies
  are unavailable: forecast requests now return structured errors, preserve the
  assistant response and historical K-line, and show an installed-user recovery
  command instead of crashing while reading a missing confidence band.
- Rejected malformed or inconsistent forecast payloads before rendering and
  labeled successful Kronos output as experimental research assistance rather
  than a trading signal.

### Changed

- Simplified the documented one-command install invocation to the familiar
  `curl -fsSL URL | sh` form while retaining the installer's pinned inner
  download and checksum verification.
- Kept the successful installer output focused on the three first-run steps
  and the `-h` / `--version` discovery commands, without exposing internal
  setup control flow.

## [0.2.0] - 2026-07-30

### Added

- Published the first stable package to PyPI with an isolated `uv tool`
  installation path and a version-pinned macOS/Linux installer attached to the
  GitHub Release.
- Documented installed command, package environment, configuration, secrets,
  data, memory, and backup locations.

### Changed

- Promoted the tested `0.2.0rc1`–`0.2.0rc7` release-candidate series to the
  first public stable release.

### Security

- Updated React Router to 7.18.2, which includes the upstream fix for
  `GHSA-qwww-vcr4-c8h2`.

## [0.2.0rc7] - 2026-07-29

### Added

- Added a macOS/Linux one-command installer that bootstraps `uv` when needed,
  installs Trade Compass in an isolated tool environment, and ends with a
  friendly welcome and explicit next steps without starting `setup`.
- Added installer regression tests and attached the audited installer to each
  production GitHub Release.

### Fixed

- Added the user-provided Trade Compass logo as SVG and multi-size ICO favicon
  assets so source and installed Web applications serve `/favicon.svg` and
  `/favicon.ico` instead of returning 404.
- Extended release checks to require both favicon assets in the wheel.

## [0.2.0rc6] - 2026-07-28

### Fixed

- Included Matplotlib and mplfinance in the default installation so built-in
  stock-analysis agents can render K-line charts without requiring users to
  discover and install an additional package extra.
- Extended installed-wheel smoke testing to render a real chart and prevent
  chart dependencies from accidentally becoming optional again.

## [0.2.0rc5] - 2026-07-28

### Changed

- Replaced the numbered setup questionnaire with a keyboard-driven TUI:
  arrow-key navigation, Space-based multi-select, masked secret input, visible
  progress, and one-step-at-a-time confirmation.

## [0.2.0rc4] - 2026-07-28

### Added

- Guided `trade-compass setup` / `trade-compass configure` onboarding for LLM
  credentials, storage, market data, schedules, messaging, search, and privacy,
  with masked secrets, rerun-safe defaults, and local recovery copies.
- Explicit `--non-interactive` setup for automation and `--wizard` opt-in for
  source checkouts.

## [0.2.0rc3] - 2026-07-27

### Added

- Goal-oriented documentation for installation, configuration, CLI usage,
  Skills, architecture, and release operations.
- Canonical resource/action CLI groups, a machine-readable command catalog, and
  the `/api/agent/commands` integration endpoint.
- Community support and conduct policies plus categorized GitHub release notes.
- Installed-wheel and post-publish acceptance checks for packaged Web, schema,
  workflow, specialist, configuration, and Skill assets.

### Changed

- Existing flat CLI commands remain available as compatibility aliases while
  documentation uses grouped commands such as `data check`, `jobs run`, and
  `memory reindex`.
- Skill discovery now parses YAML frontmatter correctly, blocks reference path
  traversal, and gives a same-named writable runtime Skill precedence over its
  built-in default.
- Repository agent instructions now document product contracts, extension
  boundaries, package/runtime state ownership, and installed-wheel validation.
- Logging now suppresses verbose Lark SDK connection messages and redacts URL
  query strings, credential-shaped key/value pairs, and bearer tokens.
- CI now declares a stable Ruff rule contract and uses Node 24-compatible
  GitHub Actions across verification and release workflows.

## [0.2.0rc2] - 2026-07-26

### Changed

- Removed the unused DuckDB runtime dependency, reducing a clean installation by
  roughly 44 MiB while preserving the default Web, market-data, search, and LLM
  feature set.
- Added compatible major-version bounds to base dependencies so fresh installs
  do not silently adopt untested breaking releases.
- Corrected the OpenAI-compatible provider error message: the OpenAI SDK is a
  required base dependency because it powers the default DeepSeek provider.

## [0.2.0rc1] - 2026-07-22

### Added

- Scriptable `trade-compass service verify` readiness gates with human and JSON
  output, definition-drift detection, and nonzero failure exits.
- Bounded macOS launchd stdout/stderr retention (10 MiB per file, five archives)
  without touching audit, session, memory, or job history.

- Installed-app setup and readiness commands: `trade-compass setup`, `trade-compass doctor`, and `trade-compass --version`.
- Stable installed-app configuration and data root under `~/.trade-compass`.
- Production wheel verification for bundled UI, schemas, workflows, specialists, and safe defaults.
- Local-only bind enforcement, DNS-rebinding/CSRF defenses, request-size limits, and sensitive-file permission checks.
- Versioned, checksummed local backups with safe restore previews, automatic pre-restore rollback archives, and merge-only recovery.
- Private portable migration archives with normalized paths, known-credential exclusions, config redaction, dry-run imports, and automatic rollback backups.
- Linux systemd user-service lifecycle support with journal logging, linger diagnostics, and combined manager/TCP/HTTP health status.
- Initial public alpha release candidate.

### Changed

- Release builds now fail when the production web UI cannot be built instead of packaging a placeholder page.
- OpenAI-compatible client support is installed with the base package because the default DeepSeek provider requires it.
- Unverified inbound HTTP callbacks now fail closed; authenticated gateway connections remain available.
- User MCP configuration now follows `TRADE_COMPASS_HOME` consistently.
- Service definitions preserve non-secret custom runtime locations across login/reboot while leaving API keys in the protected `.env`.
