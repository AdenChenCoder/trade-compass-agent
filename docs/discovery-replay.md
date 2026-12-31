# Offline discovery replay

Use this developer evaluator to ask what a model would investigate from a
frozen set of observations. It runs independently of user activity. No prompt,
watchlist or target is required. It does not schedule work, notify users, trade
or update Bot memory. The caller determines coverage by supplying receipts.
A short list of companies cannot establish market-wide discovery.

Save the following synthetic example as `case.json`.

```json
{
  "as_of": "2025-04-09T15:00:00+08:00",
  "receipts": [
    {"id":"a","kind":"market","subject":"A","tool":"sample","source":"synthetic","observed_at":"2025-04-08T15:00:00+08:00","available_at":"2025-04-08T16:00:00+08:00","payload":{"orders_yoy_pct":20}},
    {"id":"b","kind":"market","subject":"B","tool":"sample","source":"synthetic","observed_at":"2025-04-08T15:00:00+08:00","available_at":"2025-04-08T16:00:00+08:00","payload":{"orders_yoy_pct":2}},
    {"id":"c","kind":"document","subject":"A","tool":"sample","source":"contract note","observed_at":"2025-04-08T15:00:00+08:00","available_at":"2025-04-09T09:00:00+08:00","payload":{"terms":"Buyer may cancel until shipment."}}
  ]
}
```

From a directory outside the checkout with the wheel installed, preview first.
For discovery development and validation use the native Codex adapter only.
Use a signed-in Codex CLI and a separate file named `codex.yaml` containing
`llm: {provider: codex, model: gpt-6.3-astra, timeout: 180, max_retries: 0}`.
The model ID is the current experiment setting. Record any change.
The live command sends visible inputs to Codex and requires a new output path. Use only authorized data. Keep outputs private as
they include the visible overview, requested documents and model responses.

```sh
python -I -m trade_compass_agent.evaluation.discovery_replay case.json
export TRADE_COMPASS_CONFIG="$PWD/codex.yaml"
python -I -c 'from trade_compass_agent.config import load_app_config; import sys; sys.exit(load_app_config().llm.provider != "codex")' || exit 1
python -I -m trade_compass_agent.evaluation.discovery_replay case.json --run-models --output run-01.json
```

## Evidence boundary

- Supply timezone-aware observation and earliest usable timestamps. Use unique
  receipt IDs. A correction sets `supersedes` to an earlier ID of the same
  kind and subject. Branching corrections are rejected. A correction becomes
  effective at its own availability time, including equality with the cutoff.
- The first call sees active market and optional portfolio payloads plus document
  metadata. Missing portfolio data says nothing about ownership. Keep document
  IDs, source labels and summaries free of hindsight. Check source dates, point-in-time
  constituents, permissions and free text upstream. The evaluator checks
  recognized nested date fields but cannot verify arbitrary prose or eliminate
  model recall. No live business tools are supplied.
- The model can decline or select one subject, cite its overview, explain a
  competing interpretation and request up to four documents across subjects.
  Only those bodies enter the second call. A finding must cite a requested
  document. Reference checks cannot establish relevance or accuracy.
- The two decisions share a 180-second default deadline. Check the
  provider and model in every call record. Stop on unavailable Codex or
  mismatched identity. Do not fall back to local inference. Local generation
  limits and continuation behavior do not apply to Codex. Completed answers
  are never resampled. Compare snapshot and call input
  hashes across independent runs. Outputs can vary. A crash may leave an empty
  or partial file. Preserve it and choose a new path for the next run.

## Reading the result

`preview` does not call a model. `no_overview`, `no_topic` and
`no_evidence_requested` distinguish missing inputs, deliberate abstention and
selection without a document request. `execution_failed`, `incomplete` and
`invalid_reference` exit with code 1. Retain the stage and any reads for review.
Only `evaluated` has a structurally valid finding. Its `wait`, `close` or
`review` disposition is a model suggestion. All runs remain `not_reviewed`.
Examine the actual question, evidence, alternative explanation and next check
before crediting a discovery. No disposition triggers delivery.

## Optional holding comparison

After the Codex configuration check above, use a fresh output path.

```sh
python -I -m trade_compass_agent.evaluation.discovery_replay case.json --run-models --explore --output exploration.json
```

The initial selection receives the same inputs as the baseline. If it chooses
a subject with a visible portfolio receipt and requests evidence, the second
decision must cite that holding and a document for the same subject. It can
stop with a rationale or propose one independent question about up to three
other visible subjects. The baseline and unrelated market research retain
their two-decision limit. Exploration shares the same deadline and allows at
most three Codex decisions. A named Codex model is required.

The comparison reuses the original reads plus up to four newly requested
candidate documents. It receives the question and original evidence, without
the parent's conclusion. Every proposed candidate must be covered once.
An aligned or opposed direction requires a document for that candidate.
Overview-only evidence can support an uncertain assessment. Directions are
model interpretations relative to the holding thesis. They establish neither
relative valuation nor a ranking. A candidate outside the comparison remains
unexamined. Check dates, terms, and the sign of the exposure manually.

Read the top-level status first. If comparison fails, the parent finding may
still be present. Its disposition applies only to the original question.
Inspect `follow_up`, `additional_reads`, and `comparison` separately. A null
follow-up records a deliberate stop. An absent follow-up on a market-only
evaluation means no holding branch was requested. No question is scheduled
or sent to the user.

## Following a comparison across cutoffs

Use an existing, trusted Codex exploration with a completed comparison. Keep
the original case receipts and append later ones, advancing `as_of` in each
input file. Run the commands below with the isolated Codex configuration above
and a private writable journal outside the installation. A preview reads the
journal without reserving a call. The caller advances the clock. This command
does not install a scheduler.

```sh
python -I -m trade_compass_agent.evaluation.discovery_watch later.json exploration.json journal
python -I -m trade_compass_agent.evaluation.discovery_watch later.json exploration.json journal --run-models
```

Each aligned peer gets its own history. The first assessment sees original
reads, visible overviews and subsequent evidence for the pair. Old unrequested
bodies stay hidden. New documents for the pair enter the next packet directly.
Use only authorized, bounded, frozen inputs. All peer material in this packet
may be sent to Codex. Keep the journal, seed and case together for recovery.
The seed's original snapshot is checked against the supplied history. Treat
seed and journal files as trusted local evaluation artifacts, not signed records.

### Optional valuation input

For each side, supply one active document with tool `valuation_scenario`.
Update it with `supersedes`. This synthetic example is the document payload.

```json
{
  "driver": "same demand recovery versus contraction",
  "horizon": "2025-10-09T15:00:00+08:00",
  "currency": "CNY",
  "spot": "10",
  "favorable": "12",
  "stress": "8",
  "probability": "0.6",
  "basis": "Synthetic per-share terminal values under two mutually exclusive states"
}
```

Use consistent per-share units and price adjustment conventions. The caller
supplies the scenario assumptions and their basis. The evaluator does not
estimate fair value or calibrate probabilities. It compares identical observation
instants, driver labels, currencies and future horizons. Missing, ambiguous,
expired or mismatched inputs prevent a weighted comparison. Missing or unequal
probabilities still allow individual scenario returns. Each return is
`100 × (terminal / spot − 1)`, excluding dividends and costs. The weighted
return uses the favorable probability and its complement. Differences subtract
holding from peer in percentage points using the displayed four-decimal legs.
A positive weighted difference and citations for both calculated legs are
necessary for a model suggestion of human review. This does not establish the
assumptions, suitability or validity of the explanation.

### Progress and recovery

Each topic permits three calls total, one per qualifying invocation, with a
180-second deadline per call. A waiting topic wakes on changes to its visible
receipts or valuation availability, including expiry. It does not parse free-text
`next_check` as a trigger. Unchanged evidence costs no model call. A changed
holding receipt requires reselection. Earlier recorded snapshots must remain
reproducible. The journal contains numbered JSON records for attempts.
The output array is empty when no peer is aligned.

Use one writer and one model configuration per experiment. A reserved
`pending` attempt blocks automatic repetition after interruption. Preserve
partial files or failures for inspection. Invalid history is rejected. A
completed `close` or `review` stops only that topic. Reopening a terminal or
failed topic requires a deliberate separate experiment with a fresh journal.
Never remove a reservation to trigger an implicit retry. Review suggestions
remain unreviewed and do not send messages or change portfolio state.

## Building a valuation hypothesis from historical data

Run this separate experiment with the isolated Codex configuration above.
No target, per-share terminal value, probability or desired return is supplied.
The first call can decline. Otherwise Codex chooses one company and proposes
three 12-month scenarios. The evaluator calculates the results. A fresh Codex
call sees the chosen pair, assumptions, calculation and withheld core earnings
growth and looks for counterevidence. Both calls share a 180-second deadline.

```sh
python -I -m trade_compass_agent.evaluation.discovery_valuation panel.json
python -I -m trade_compass_agent.evaluation.discovery_valuation panel.json --run-models --output hypothesis.json
```

Use the same receipt envelope and timestamp rules as discovery replay. Each
subject requires one active receipt of each type below. Use distinct IDs and
reciprocal peer labels. No account data is needed.

| Kind and tool | Required payload |
|---|---|
| market, quote | industry, peer, close, pe, ps, history |
| document, filing | period, revenue_yoy_pct, profit_yoy_pct, core_yoy_pct, ytd_core_yoy_pct, net_margin_pct |
| document, scope_check | window_start, through, unresolved_events |

The upstream source must review changes to shares and reporting scope before
using the constant-share approximation. Record the inclusive start and end
dates of the review and a list of unresolved event IDs. The end date must be
the day before the cutoff in Shanghai and precede the receipt's availability
date. Missing or stale checks and unresolved events exclude the subject and
make the corresponding peer anchor unavailable. An empty list records only
the supplied screen's findings. It cannot prove the absence of changes.
Check same-day announcements separately. The evaluator does not fetch or
interpret corporate actions, or normalize financial statements automatically.

Supply same-instant positive closing prices and trailing P/E and P/S multiples
from a consistent share base and currency. The quote observation date must
match the cutoff date in Shanghai. History maps ISO dates strictly before the
quote date to positive trailing P/E multiples, with 20 or more observations.
Use one comparable sample window and supply the same quarter end (period)
within a pair. All filing percentages are single-quarter values except
ytd_core_yoy_pct. Profit is attributable to owners of the parent, core profit
excludes non-recurring gains and losses, and margin is attributable profit
divided by revenue. Percent units use 5 for five percent.

With constant shares, the evaluator divides spot by P/S to approximate trailing
sales per share. It applies the proposed sales growth and margin, then multiplies
the resulting earnings per share by either the peer's P/E or the nearest-rank
10th, 50th or 90th percentile of the subject's history. Scenario prices must
strictly increase from stress through base to favorable. Returns exclude
dividends, transaction costs and taxes. The comparison holds today's P/E fixed.
The required margin divides spot by projected sales per share and the assumed
multiple. It is conditional on those assumptions, not a measure of consensus.

Inspect gaps, the proposed driver and every assumption, the calculated table,
and the challenge together. Missing or unmatched pairs cannot be selected.
No usable pair yields insufficient_data. Malformed data is rejected. A failed
challenge leaves the proposal and table available for inspection. Only the four
selected receipt IDs can satisfy the challenge reference check. An evaluated
result remains unreviewed. A short historical multiple window can reflect
the same mispricing under examination. Screen for earnings quality, dilution,
cyclical distortions and peer differences before using a hypothesis. There is
no automatic conversion to a probability-weighted watch or a notification.

## Following the valuation question into source documents

Use a trusted, completed, non-rejected valuation run, the exact panel supplied
to it and an incremental case in the replay envelope. Configure the Codex CLI
as above. Supply one cutoff per process in chronological order and keep the
same private journal across invocations.

```sh
python -I -m trade_compass_agent.evaluation.discovery_inquiry panel.json hypothesis.json step.json journal
python -I -m trade_compass_agent.evaluation.discovery_inquiry panel.json hypothesis.json step.json journal --run-models
```

- Include one active market receipt with tool `mark` for the selected subject.
  Set observed_at to the evaluation instant. Supply positive spot, pe, ps and
  shares, a scope description and a history mapping prior Shanghai dates to
  positive observed P/E values. The initial mark at the panel cutoff must
  match the panel. Refresh the mark with supersedes. A change in share count
  between recorded decisions requires reselection. The caller must check
  reporting comparability, filing availability and any corporate actions.
- Add document receipts with tool `excerpt` and distinct IDs. Use a descriptive
  source label free of hindsight. Supply authorized text or typed facts in
  payload. Retain all rows, including prior versions. Do not reuse panel IDs.
  Preview does not create journal entries or run a model.
- The model sees an unread catalog and the original hypothesis. It can read
  one or two excerpts and ask a second question for up to two more. A separate
  decision follows assumption revision and deterministic calculation. Each
  stage receives active reads only. Previous conclusions are hypotheses.
  Both revision and decision must cite at least one newly read excerpt.
  The original subject's quote and filing and the current mark may also be
  cited. References alone cannot certify that prose follows from the data.
- The horizon rolls forward 12 months at each step. With flat shares the
  implied sales per share equal spot divided by P/S. Apply proposed growth
  and net margin to estimate earnings per share. Break-even P/E equals spot
  divided by that estimate. Price-only returns hold P/E fixed or reduce it
  by 20% and 40%. These shocks have no associated probabilities.
- For historical stress, compare P/E observations 252 records apart spanning
  330–410 calendar days. With at least 252 such overlapping windows, use
  their nearest-rank 10th percentile end/start ratio capped at one.
  Otherwise retain the explicit history gap. The series must exclude
  incompatible reporting periods. These scenarios hold projected earnings
  fixed and cannot bound combined earnings and valuation shocks.
- At most three recorded cutoffs per seed, four requests and 240 seconds per
  cutoff. Each process can return wait, reject, or review. Review requires
  positive price-only return at the current multiple and means manual review
  only. No automatic delivery occurs. Waiting is the only decision that
  continues. A repeated cutoff or no new document costs no model call.
  A later cutoff may revisit unread documents. No scheduler runs here.
- Use one writer and retain the seed, inputs, output and journal together.
  A pending reservation, invalid reference, unsupported review, incomplete
  answer or execution error blocks automatic retries. Inspect the evidence
  and preserve it. Use a fresh journal for explicitly separate experiments.
  Keep this local evidence private. It includes read text and model responses.

### Auditing missed evidence and early stops

Run the same chronological commands with `--audit` to create a separate
journal namespace for a controlled comparison. The model chooses the
questions and order of reading. All currently visible new excerpts are
mandatory in this mode. More than four new documents, or a request sequence
that fails to cover all of them, yields `coverage_gap`. The caller must stop
on any failure. The mode does not infer document relevance or retrieve missing
documents. It evaluates the supplied packet.

After a rejection or review, later decisions in this separate audit are marked
`shadow: true`. They cannot reopen the original work or authorize delivery.
Compare the two paths without treating a shadow decision as an actual alert.
Changed share counts require reselection. This check cannot establish that
the full accounting perimeter stayed comparable. Never mix case histories or
count the two modes as independent samples of market performance.

### Search complete filings in a sealed inquiry

Pass `--fulltext` to the inquiry CLI instead of `--audit`. Supply document
receipts with tool `fulltext` and payload `{"pages":["first page","second page"]}`.
Preserve original PDF order and empty pages. The caller supplies trustworthy
availability times, extraction and page coverage. Use IDs without #. This mode
does not fetch URLs, process images or guarantee table extraction fidelity.

Only the active subject's visible catalog goes into the first request. Up to
four actions can search, open pages or stop. Search ignores whitespace and
case, reports the total and returns at most twelve matching page previews.
Previews cannot be cited. Each open reads up to two pages by one-based ID
such as `report#3`. A missing-evidence stop or no newly readable page yields
`evidence_gap`. Otherwise revision and challenge each require a newly opened
page reference. This establishes provenance only. Inspect the actual PDF for
support before acting on any inference. The same 240-second deadline includes
both final calls. The separate search journal follows the normal terminal
and restart rules. Nothing is sent.

### Track one hypothesis across disclosures

Use `--track-until 2025-12-31T15:00:00+08:00` with the inquiry CLI and
full-text receipts. Supply your own exclusive deadline in the same format.
This opt-in replay has a separate journal. Provide the same seed, deadline,
cumulative receipts and a current mark each time you advance the virtual clock.
For filings use the reporting period end for observed_at, and the first usable
instant for available_at. Identify corrections with supersedes.

An assessed record stores three decisions. The original hypothesis may be
supported, unresolved or refuted. Attention is silent or a suggestion for
human review. Follow-up can close, await a newer reporting period, or await
any new filing. A refuted thesis must close silently. Review requires support
and a positive constant-multiple scenario. Either attention outcome can
coexist with waiting. Neither sends a message. New evidence must come from
a trigger page in both revision and assessment. Reposts with the same text
ignoring whitespace do not wake a topic. Material corrections can wake either
waiting policy. The program does not detect paraphrased duplicates.

A missing filing or an explicit evidence gap stays unresolved and silent,
eligible for new material. The CLI retains its nonzero gap exit. Execution
failures, incomplete output and interrupted writes block automatic retries.
Inspect the journal before any new experiment. At most three recorded steps
per seed are allowed, including gaps. Each has the full-text call and time
limits above. A changed deadline cannot renew an existing journal. The input
clock drives eligibility checks. There is no background poller, real delivery,
cross-topic capacity allocation or live Bot state change.

### Multi-topic schedule replay

Use `python -m trade_compass_agent.evaluation.discovery_schedule plan.json frames.json book.db`.
Preview validates the session prefix without creating the book. Add
`--run-models` for a named Codex configuration and an isolated SQLite file.
Give each experiment its own writable path. Reuse it only with the same plan
and an identical or extended input prefix. The last planned close seals the
book. The JSON result contains the topic ledger, events, evidence and raw
model responses. Keep it private.

The plan supplies a strictly ordered trading calendar including the baseline,
a mapping of topic IDs to subject, question and reserved calls, the total
and daily call ceilings and the protected exploration allowance. A filing
topic can have due session indices. A price window instead specifies benchmarks,
segment width in sessions, number of segments and minimum simultaneous wins.
Frames contain day, closes by subject and optional dated filings with id,
subject, available date, text and optional supersedes. Only feed close-visible
material, comparable prices and trusted dates. Missing boundary prices block
the test. The return comparison excludes dividends. It is a research predicate,
not a forecast. First support is provisional. Impossibility and window end are
terminal. A new subject can consume exploration capacity for one screening
decision. Subsequent filings need remaining capacity. Same-close filings should
be batched with the schedule before claiming.

Each tick claims at most one read-only request. Charges occur on start.
Expired unstarted leases can be reclaimed. Uncertain started requests remain
charged and require inspection. No automatic retries. Pauses, foreground
occupancy, retry deadlines and irreversible book revocation come from the
caller through Supervisor.control. Review output never authorizes delivery.
This single-slot evaluator measures model requests only. It does not connect
to the live Bot queue, chat activity, actual billing or production grants.

For an isolated integration test, call `observe_supervisor(bot_supervisor)`
from the owner thread after the existing supervisor has claimed user work and
before dispatching background research. Active runs or a model probe occupy
the shared slot. A shutdown pauses the book. A worker must not block the owner
thread. This opt-in bridge samples activity only when called. It does not add
a production timer or infer foreground state from application inactivity.

### Isolated Bot work integration

For a frozen, public-data exercise, bind a single plan explicitly with
`BotDiscovery(service, bot_id, plan)` from `evaluation.discovery_bot`.
Pass the binding as `discovery=` to a BotSupervisor using the same isolated
data root and owner, enable research automation, and call `advance(frame)`
only after the preceding close has settled. Use `snapshot()` to inspect
pending triggers and review records. Reopen the same plan on restart.
`seal()` ends the last session and `revoke()` permanently stops that book.
No default supervisor is registered. A plan mismatch requires a separate
experiment. No provider other than a named Codex profile is accepted.

The service claims work using its normal run limits, lease and model cooldown.
A discovery run has purpose work and a discovery checkpoint, without a user
event or work item. It uses at most one work slot and leaves the last daily
run for other activity. Explicit work gets the first claim opportunity and
can still start during a review. Active coordination or a model probe blocks
new review starts. Bot autonomy, lifecycle, saved market, quantitative and
filing permissions, plus the Bot revision, are checked before committing.
The scheduler database holds one additive bot_discovery_books row per
registered Bot. A successful review and its run status commit together.
There is no automatic publication, broker action or agent tool access.
Confirmed model limits share the Bot cooldown and allow one deferred attempt
per topic. An interrupted request already sent remains charged and uncertain.
Unstarted abandoned claims can be reclaimed after the Bot lease expires.
Keep the book private. To stop the experiment, drain the supervisor and
detach the binding, retaining its database with the other Bot records.

### Isolated incremental market observations

Use a dedicated BotDiscovery with empty topics and explicit consecutive
trading sessions. Call `evaluation.discovery_shadow.advance_shadow(lane,
baseline, period, day)` after 19:00 Shanghai time, then drain the isolated
BotSupervisor before advancing. Supply the preceding trading date and one
fixed financial reporting period. This evaluator does not infer holidays,
roll reporting periods or enable a production service. Stop on gaps or a
failed review. To resume, reopen the same binding, dates and data root.
A repeated close checks the immutable receipts and leaves pending work
available. Keep the scheduler database and data_dir/discovery together.

The Eastmoney capture reads dated valuation, financial and A-share notice
pages. It archives the first complete observation, including its acquisition
time. Missing pages or ambiguous identities block the day. Late changes are
not silently merged. Historical downloads may contain revisions and cannot
prove what was known at the close. A notice title is not full filing evidence.
The screen samples up to three distinct industries per signal (sector moves,
relative weakness with growth, PB declines, notices and financial updates).
It omits small peer groups, unpaired names and subjects already studied in
this book. Codex may decline or choose one question. Only a valid choice
opens a review. Open questions receive the next available daily packet,
including previous evidence. Screening, new reviews and follow-ups all use
the same execution limits. Results stay in the book, without delivery.

In a dedicated shadow worker call `supplement_pending(lane)` between settled
ticks before requesting the next claim. For selected subjects only, this
reads up to three PDFs from that day's frozen article IDs, in ID order.
Only the first 1,200 characters of page one with a matching issuer code
are eligible. The book records the article ID, hash when available, excerpt
or explicit gap. A restart skips a committed supplement. This bounded
sample cannot establish absence of further disclosures. Run the owner
outside the interactive scheduler thread.

### Isolated earnings and price response screen

Use `evaluation.discovery_pricing.pricing_screen` for a single observation in
a fresh, empty-topic BotDiscovery book. Supply complete Eastmoney row lists
for three ordered valuation closes (early, pre, now), adjacent same-year
cumulative reports (h, q), and the matching guidance feed (guide). Feed
completeness and release timestamps are the caller’s responsibility.
Advance the returned ScreenFrame through the normal isolated supervisor.
Keep the returned counts and per-security diagnostics separately. A frame
without candidates may reflect unusable vintages. Inspect the exclusions.

This experiment compares growth against its preceding pace, and, when
available, actual parent earnings against a prior positive guidance ceiling
(default minimum beat 5%, a sensitivity parameter). Neither proxy establishes
market consensus. Require positive EPS and operating cash per share, joint
sales and earnings acceleration, a discount to the median positive peer PE
and no peer outperformance in either interval. Peer groups exclude the
subject and require at least five profitable peers. Compare raw closes only
for unchanged share counts and boards. This does not adjust for dividends,
mergers, restatements or prior earnings releases. Rank qualifying guidance
beats first, then the smaller acceleration, retaining up to three industries.
Codex can pick one or abstain. Use separate books for different thresholds
or cutoffs. No default scheduler, notification or investment action changes.

### Balanced ranking and waiting for financial reports

In a new isolated book, pass `balanced=True` to `pricing_screen` to
get an EarningsScreen. Keep the original frame class when deserializing.
This does not change the default price screen. Qualification and industry
limits stay fixed. Within the guidance priority tiers the score averages
four pool-wide percentile ranks with ties at their midpoint. Inputs are the
smaller acceleration, operating cash per share divided by positive EPS
(capped at one), relative PE discount and relative performance through
the release (closer to zero ranks higher). Diagnostics retain all eligible
names and individual factor orders. A score is not a return estimate.

The review packet includes conditional 12-month EPS changes. For price
return r and constant share count the required growth is
`(1+r) * current_PE / exit_PE - 1`. Check zero and ten percent returns
under unchanged, 20% lower and peer median multiples. These are scenarios
excluding dividends, not market forecasts or proof of mispricing.

Plan enough observation sessions and model budget before starting. An open
review can request next_report. The book keeps waiting_for, the previous
question and the latest reviewed period. For each later cutoff, call
`report_frame(day, rows, lane.snapshot())` with a complete dated financial
table, then advance that ReportFrame and drain the isolated supervisor.
Use identical persisted frames for retries. A later available period for
the same issuer can resume the question once. Day-only ingestion waits
until the next day. Ordinary prices, headlines, same-period repeats and
unrelated reports cannot wake it. Use explicit superseding disclosures
for corrections. A later period can skip missing quarters. Missing feeds
are not empty observations. No new calendar, subscription or live data
poller is installed. Revocation and sealing terminate pending waits.

### Allocation and dated feedback in one isolated book

Supply the current book snapshot as `state` and a later planned price
check as `allocation_due` to `pricing_screen`. Use distinct observation,
report and feedback dates in a dedicated plan. Keep the returned
AllocationScreen for idempotent replay. Use a new book for a changed
protocol. Ordinary screens and the default Bot service do not opt in.

The strict earnings lane gets first classification. Additional hypotheses
require a positive surprise, a reversal of negative parent profit growth
or improved operating cash coverage. Positive earnings and cash, source
dates, industry comparability and guidance safeguards still apply.
Each issuer enters the pool once per period. Existing research subjects
stay with their own topics. The ledger keeps the entire classified pool.
Up to 16 summaries rotate across hypotheses. One Codex decision orders
zero to two reviews within the remaining daily and unreserved plan limits.
Each accepted review reserves one call. Drain the supervisor before advancing.
A blocked decision is not a decision to pass.

At the planned close use `discovery_allocation.outcome_frame` with the
original date, original and subsequent complete valuation tables and book
snapshot. The initial table digest must match. The ledger separates allocated,
shown but skipped, and unshown names. It records missing observations
separately from the unadjusted price change less the industry median
(excluding self, at least five comparable peers). This describes relative
performance only. For open questions use report_frame as above. The first
subsequent report checks a preselected necessary condition using cumulative
figures. A missing intervening quarter is a gap. The condition alone cannot
validate the whole thesis. The last eight settled feedback records are
available to later allocations in this book. They must reference evidence
when present. No automatic writes to personal memory, rules or rankings.

### Adaptive evidence collection

Set `explore=True` with `allocation_due` in a fresh isolated book.
The allocation decision registers an operating or pricing hypothesis and a
competing explanation. Each subsequent Codex call can stop, propose one
numeric test, cite a failed necessary condition, or defer a numeric check
to the next quarterly filing. The first research packet contains the
selected summary. The scheduler keeps raw inputs private during exploration
and returns only requested calculations and their provenance on later turns.

The allowed calculations cover single-quarter margin versus prior year-to-date
margin, incremental operating cash per share versus incremental EPS, industry
gaps in revenue growth and margin, and the change in trailing PE. Industry
samples exclude the subject and require five valid peers with the same
reporting period and availability no later than the observation date.
A missing value or calculation error cannot refute a hypothesis. Each
threshold tests one condition. Assess its relevance separately.

One model turn costs one plan unit. A probe commits a further turn to interpret
its receipt, with at most three distinct probes per topic. Other reserved
first reviews precede continuations. Daily and total limits apply independently.
Drain before advancing the observation date. An in-flight disclosure correction
invalidates the study. For a deferred test the next report packet includes
the measured comparison or gap and resumes the regular earnings review.
No native model tools, external search, trading or delivery are enabled.

### Open evidence in an isolated Bot

Build an exploration frame as above and pass
`OpenScreen(**frame.model_dump(), archives=archives)` to the dedicated
BotDiscovery book. The producer verifies the document hash, issuer and
page order against the original file before admission. Each Archive holds
the subject, id, notice and ingestion dates, title, PDF SHA-256 digest
and extracted page texts in order. Ingestion must predate the observation
day. Never use a present-day download as proof of historical availability.
An empty catalog means coverage is unknown. Keep these bounded snapshots
separate from the ordinary Bot and the existing shadow book.

Codex sees the catalog, then requests one calculation, a snapshot of two
cumulative statements, three valuation dates, industry distributions, a
full-text keyword search or one page. Search returns locators. Reading
returns at most the first 6,000 characters with a truncation indicator.
All requests consume the same limited continuation slots. The runtime
does not open model-provided URLs or filesystem paths.

After a report the model can register a revised question and numeric check,
close, or pause until the condition is met. While paused, a failed condition
rolls forward without inference. Gaps wake the study for assessment.
The event log retains older versions and their measured outcomes.

The model's decision and the runtime's attention result are recorded
separately. Internal review needs a quote from an opened, cited page and a
met comparison, with no conflicting probe. A new report must meet the
registered condition. This checks provenance and necessary conditions only.
It neither verifies the economic argument nor creates an outbound message.

### On-demand network shadow

Use a separate, empty-topic BotDiscovery plan. Set `online=True` on
`advance_shadow` for every date, including retrying a committed date.
Between supervisor ticks, call `discovery_online.fulfill(lane)` from a
single owner instead of supplement_pending. A fetch decision reserves
one interpretation call and blocks other claims until the receipt is
committed. The owner verifies the Bot grant and revision around public
I/O. An unstarted request may resume. A started request with unknown
outcome requires inspection and cannot be fetched again automatically.
Retain the book and snapshots when stopping.

The model can ask only for the selected issuer's dated financials,
trailing PE distribution or the first page of a listed announcement.
At most two distinct requests per subject and close share the model
budget. A provider error, an unavailable version, and an observed
receipt remain distinct. Later downloads do not prove earlier availability.
The reverse PE scenarios are conditional, with constant shares and no
dividends, taxes or fees. No analyst consensus is inferred. The review
flag remains internal. No automatic delivery, trading or personal memory.

### Adaptive online research

Start a fresh empty-topic book and use both `online=True` and
`adaptive=True` on every call to advance_shadow. Keep the same
single-owner fulfillment and recovery procedure as above. A different
protocol cannot resume that book. This mode preserves the daily and total
call limits, grants at most one new request at a time, and withholds tools
already tried on that date, including failures. Each request spends one
additional interpretation call. After reserving pending reviews and new
selection capacity, remaining calls and distinct tools determine the
upper bound. A model can also stop immediately.

The quality tool returns up to four disclosed indicator records including
recurring profit, cash flows and turnover days. Missing ingestion dates
limit historical reconstruction. Require both publication and update dates
before the close and record the assumption. The filing reader returns up
to 4,200 characters with page labels and a truncation indicator. Do not
infer the absence of clauses outside the excerpt.

Each turn records its method, competing explanation, falsifier and
reason to spend attention. The final assessment checks method-specific
receipts and a new, cited primary quote or exact dated financial field.
A risk can qualify for internal review without an EPS forecast. A potential
opportunity also needs positive conditional price return at unchanged PE.
Neither route authorizes delivery or verifies economic causality.

### Batched online evidence

Use a fresh isolated Bot with `BatchPlan` from `discovery_schedule`, the
same fields as `Plan`, empty topics, and explicit integer `tool_daily`,
`tool_total` and `batch_seconds`. Use online adaptive observations only.
Keep the same plan on restart. Existing plans retain single-tool turns.

A fetch contains one primary tool and question, with optional independent
`additional` tool/question pairs. The entire set must fit the offered
keys and `online.remaining`. A batch reserves one subsequent interpretation
from the model budget. Leave dependent questions for a later turn.
Call `discovery_online.fulfill(lane)` between supervisor ticks under one
owner. For controlled interruptions, `fulfill_one(lane)` commits one item.
Reopening a settled item will not issue it again. Uncertain dispatch
blocks automatic continuation. Preserve the book for inspection.

Read `tool_usage` as started tools per observation day and plan, plus
unstarted reservations. Each item has its own receipt. Distinguish
`not_started`, `execution_failed`, `unavailable` and `observed`.
See [scope and outstanding gaps](bot-discovery-history.md#alignment).

### Market-first exploration

Use a fresh isolated Bot with `MarketPlan` in place of `BatchPlan` and
the same budget fields. Call `advance_shadow` with `online=True` and
`adaptive=True`. Leave at least three model calls available after other
commitments. Use the Bot worker for expansion and the same between-tick
tool owner as batched evidence. Never change an existing book's plan.

Check the initial `market` packet for group statistics only. A
`direction` event may decline or select a group. After selection the
next packet contains the original hypothesis and eligible members.
A `screened` event may decline or open a company investigation.
A failed archive read produces `market_evidence_failed`, distinct from
an evidence-based decision to stop. Inspect the original files and
preserve the book. Do not replay a charged decision to repair history.

### Same-session redirection

Use a fresh dedicated Bot with `RotationPlan` and the same settings
and runner as market-first exploration. Keep the plan fixed across
restarts. The initial direction request is unchanged. Inspect
`rotation.calls_left`, `rotation.tools_left`, `rotation.history`
and `rotation.options` in member and same-day company packets.
Only a declined member selection or a closed company can include a
`redirect` with subject, question and reason. A successful redirect
records both the original result and a `redirected` event pointing to
the new pending topic. Restart after that commit to verify continuation
without repeating the original decision. An empty options map can
indicate insufficient resources or exhausted scope. Do not interpret it
as a market conclusion.

### Evidence-driven exploration

Create a fresh dedicated Bot and use `ProgressPlan(sessions=dates, topics={}, batch_seconds=120)` with the market-first runner. Keep the parent Bot's authorization and service limits. Do not supply a research call quota. Drain between-tick receipts and claim eligible work until the supervisor yields. Check outstanding work separately from normal completion. Preserve the same plan and roots on resume.

The first direction and each redirect carry a typed contrast specification. Inspect `calculations` in member packets. Each receipt contains the frozen input digest, test, medians, eligible population, groups, unranked members and a partition digest. A separate `probe` can add a new contrast. Repeated effective partitions or empty filtered samples close that branch with a recorded cause. A company may be selected even when its industry hypothesis failed. Its direction links to the originating partition. Inspect tool and decision records separately; a calculation is local and does not count as a public fetch.

### Evidence value and follow-up proposals

Use a fresh isolated Bot with `ValuePlan` and the same arguments as
`ProgressPlan`. Preserve existing plans and their ledgers. Follow the
market-first runner with both online and adaptive observation enabled.
The company packet exposes `online.targets` and `evidence_log`.
Supply one field and a decision impact per requested tool in `needs`.
The `prev1:`, `prev2:` and `prev3:` prefixes identify earlier report
ends on the rolling statement tools. A year-over-year comparison binds
two dates. An unobserved field is not evidence against a hypothesis.

Inspect the stored decision's `gain` alongside the raw receipts, verdict
and change reason. A `next_observation` decision can include a [watch
proposal](bot-discovery-tracking.md). It is not a registered job.
