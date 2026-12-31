import { ApiError, type ApiErrorMetadata } from "@/lib/agent-api";
import { researchLinks, type ResearchNotice } from "../../../shared/research-notice";
import type { ResearchRun, StrategyDefinition, StrategyVersion } from "@/lib/research-types";
import {
  isForecastPayload,
  type ForecastPayload,
} from "@/lib/forecast";
export type {
  ForecastBar,
  ForecastPayload as ForecastResponse,
} from "@/lib/forecast";
import type {
  Account,
  AutonomousTradingSettings,
  AuditEvent,
  BarsResponse,
  CustomJob,
  DecisionEntry,
  DecisionStats,
  JobRun,
  JobRunDetail,
  MemoryResponse,
  PaperTradeCreate,
  PortfolioResponse,
  RulesResponse,
  ScheduledJob,
  SchedulerConfig,
  SchedulerConfigUpdateResponse,
  SkillDetail,
  SkillsResponse,
} from "@/lib/types";

async function parseJson<T>(res: Response): Promise<T> {
  const text = await res.text();
  if (!res.ok) {
    let detail = res.statusText || `HTTP ${res.status}`;
    let metadata: ApiErrorMetadata = {};
    try {
      const body = JSON.parse(text) as {
        detail?:
          | string
          | { msg?: string }[]
          | {
              code?: string;
              message?: string;
              recovery?: { command?: string; restart_required?: boolean };
            };
        error?: string;
      };
      if (typeof body.error === "string") detail = body.error;
      else if (typeof body.detail === "string") detail = body.detail;
      else if (Array.isArray(body.detail)) {
        detail = body.detail.map((item) => item.msg).filter(Boolean).join("；") || detail;
      }
      else if (body.detail && typeof body.detail === "object") {
        if (typeof body.detail.message === "string") detail = body.detail.message;
        metadata = {
          code:
            typeof body.detail.code === "string" ? body.detail.code : undefined,
          recoveryCommand:
            typeof body.detail.recovery?.command === "string"
              ? body.detail.recovery.command
              : undefined,
          restartRequired:
            typeof body.detail.recovery?.restart_required === "boolean"
              ? body.detail.recovery.restart_required
              : undefined,
        };
      }
    } catch {
      const trimmed = text.trim();
      if (trimmed) detail = trimmed.slice(0, 500);
    }
    throw new ApiError(detail, res.status, metadata);
  }
  return JSON.parse(text) as T;
}

export async function fetchPortfolio(): Promise<PortfolioResponse> {
  const res = await fetch("/api/portfolio");
  return parseJson<PortfolioResponse>(res);
}

export async function fetchResearchStrategies(): Promise<StrategyVersion[]> {
  return (await parseJson<{ strategies: StrategyVersion[] }>(await fetch("/api/research/strategies"))).strategies;
}

export async function saveResearchStrategy(definition: StrategyDefinition): Promise<StrategyVersion> {
  return parseJson<StrategyVersion>(await fetch("/api/research/strategies", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(definition),
  }));
}

export async function fetchResearchRuns(): Promise<ResearchRun[]> {
  return (await parseJson<{ runs: ResearchRun[] }>(await fetch("/api/research/runs"))).runs;
}

export async function fetchResearchRun(runId: string): Promise<ResearchRun> {
  return parseJson<ResearchRun>(await fetch(`/api/research/runs/${encodeURIComponent(runId)}`));
}

export async function runResearchBacktest(request: {
  strategy_id: string; version: string; symbol: string; limit: number;
}): Promise<ResearchRun> {
  return parseJson<ResearchRun>(await fetch("/api/research/runs", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request),
  }));
}

export async function fetchAutonomousTrading(): Promise<AutonomousTradingSettings> {
  return parseJson<AutonomousTradingSettings>(await fetch("/api/portfolio/autonomous-trading"));
}

export async function updateAutonomousTrading(enabled: boolean): Promise<AutonomousTradingSettings> {
  return parseJson<AutonomousTradingSettings>(await fetch("/api/portfolio/autonomous-trading", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  }));
}

export async function fetchBuyQuantityStep(symbol: string, signal?: AbortSignal) {
  const params = new URLSearchParams({ symbol });
  const res = await fetch(`/api/portfolio/buy-quantity-step?${params}`, { signal });
  return parseJson<{ minimum: number; step: number }>(res);
}

export async function postTrade(body: PaperTradeCreate): Promise<PortfolioResponse> {
  const res = await fetch("/api/portfolio/trades", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parseJson<PortfolioResponse>(res);
}

// --- Account CRUD ---

export async function fetchAccounts(): Promise<Account[]> {
  const res = await fetch("/api/accounts");
  return parseJson<Account[]>(res);
}

export async function createAccount(body: {
  kind: string;
  name: string;
  description?: string;
  capital: number;
}): Promise<Account> {
  const res = await fetch("/api/accounts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parseJson<Account>(res);
}

export async function updateAccount(
  accountId: string,
  body: { name?: string; description?: string; capital?: number; kind?: string },
): Promise<Account> {
  const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parseJson<Account>(res);
}

export async function deleteAccount(accountId: string): Promise<void> {
  const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new ApiError(body.error || `HTTP ${res.status}`, res.status);
  }
}

export async function fetchAudit(limit = 50): Promise<AuditEvent[]> {
  const params = new URLSearchParams({ limit: String(limit) });
  const res = await fetch(`/api/audit?${params.toString()}`);
  return parseJson<AuditEvent[]>(res);
}

export async function fetchAuditEvent(eventId: string): Promise<AuditEvent> {
  const res = await fetch(`/api/audit/${encodeURIComponent(eventId)}`);
  return parseJson<AuditEvent>(res);
}

export async function fetchBars(
  symbol: string,
  timeframe = "1d",
  limit = 120,
  signal?: AbortSignal,
): Promise<BarsResponse> {
  const params = new URLSearchParams({
    symbol,
    timeframe,
    limit: String(limit),
  });
  const res = await fetch(`/api/bars?${params.toString()}`, { signal });
  return parseJson<BarsResponse>(res);
}

export async function fetchForecast(
  symbol: string,
  horizon = 10,
  modelSize = "small",
): Promise<ForecastPayload> {
  const params = new URLSearchParams({
    symbol,
    horizon: String(horizon),
    model_size: modelSize,
  });
  const res = await fetch(`/api/forecast?${params.toString()}`);
  const body = await parseJson<unknown>(res);
  if (!isForecastPayload(body)) {
    throw new ApiError("预测服务返回了无效数据。", 502, {
      code: "invalid_forecast_response",
    });
  }
  return body;
}

export async function fetchRules(): Promise<RulesResponse> {
  const res = await fetch("/api/rules");
  return parseJson<RulesResponse>(res);
}

export async function addRuleEntry(text: string, version?: string): Promise<RulesResponse> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (version) headers["If-Match"] = version;
  const res = await fetch("/api/rules/entries", {
    method: "POST",
    headers,
    body: JSON.stringify({ text }),
  });
  return parseJson<RulesResponse>(res);
}

export async function updateRuleEntry(
  id: string,
  change: { text: string } | { enabled: boolean },
  version?: string,
): Promise<RulesResponse> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (version) headers["If-Match"] = version;
  const res = await fetch(`/api/rules/entries/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers,
    body: JSON.stringify(change),
  });
  return parseJson<RulesResponse>(res);
}

export async function deleteRuleEntry(id: string, version?: string): Promise<RulesResponse> {
  const headers: Record<string, string> = {};
  if (version) headers["If-Match"] = version;
  const res = await fetch(`/api/rules/entries/${encodeURIComponent(id)}`, {
    method: "DELETE",
    headers,
  });
  return parseJson<RulesResponse>(res);
}

// --- Skills & Memory ----------------------------------------------------------

export async function fetchSkills(includeStale = true): Promise<SkillsResponse> {
  const params = new URLSearchParams({ include_stale: String(includeStale) });
  const res = await fetch(`/api/skills?${params.toString()}`);
  return parseJson<SkillsResponse>(res);
}

export async function fetchSkillDetail(name: string): Promise<SkillDetail> {
  const res = await fetch(`/api/skills/${encodeURIComponent(name)}`);
  return parseJson<SkillDetail>(res);
}

export async function pinSkill(name: string, pinned: boolean): Promise<void> {
  await fetch(`/api/skills/${encodeURIComponent(name)}/pin`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ pinned }),
  });
}

export async function fetchMemory(target: "memory" | "user" = "memory"): Promise<MemoryResponse> {
  const res = await fetch(`/api/memory/${target}`);
  return parseJson<MemoryResponse>(res);
}

export async function fetchDecisions(params?: { symbol?: string; status?: string; limit?: number }) {
  const qs = new URLSearchParams();
  if (params?.symbol) qs.set("symbol", params.symbol);
  if (params?.status) qs.set("status", params.status);
  if (params?.limit) qs.set("limit", String(params.limit));
  const res = await fetch(`/api/decisions?${qs}`);
  return parseJson<{ decisions: DecisionEntry[]; stats: DecisionStats }>(res);
}

export async function curateDecisions(maxReflect = 20) {
  const res = await fetch("/api/decisions/curate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ max_reflect: maxReflect }),
  });
  return parseJson<{ ok: boolean; reflected_count: number; reflected_ids: string[]; stats: DecisionStats }>(res);
}

export async function reflectDecision(decisionId: string, reflection?: string) {
  const res = await fetch(`/api/decisions/${encodeURIComponent(decisionId)}/reflect`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(reflection ? { reflection } : {}),
  });
  return parseJson<{ ok: boolean; decision: DecisionEntry; stats: DecisionStats }>(res);
}

export async function fetchInstruments(): Promise<{
  instruments: string[];
  created_at: Record<string, string>;
}> {
  const res = await fetch("/api/instruments");
  return parseJson<{ instruments: string[]; created_at: Record<string, string> }>(res);
}

export async function fetchInstrumentPage(symbol: string): Promise<{ symbol: string; content: string }> {
  const res = await fetch(`/api/instruments/${symbol}`);
  return parseJson<{ symbol: string; content: string }>(res);
}

export async function fetchJobs(): Promise<ScheduledJob[]> {
  const res = await fetch("/api/jobs");
  return parseJson<ScheduledJob[]>(res);
}

export async function fetchJobRuns(limit = 20, jobId?: string): Promise<JobRun[]> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (jobId) params.set("job_id", jobId);
  const res = await fetch(`/api/jobs/runs?${params.toString()}`);
  return parseJson<JobRun[]>(res);
}

export async function runJob(jobId: string): Promise<JobRun> {
  const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/run`, {
    method: "POST",
  });
  return parseJson<JobRun>(res);
}

export async function updateBuiltinJob(
  jobId: string,
  patch: { delivery_channels: string[] },
): Promise<{ id: string; delivery_channels: string[] }> {
  const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return parseJson(res);
}

export async function fetchJobRunDetail(runId: string): Promise<JobRunDetail> {
  const res = await fetch(`/api/jobs/runs/${encodeURIComponent(runId)}`);
  return parseJson<JobRunDetail>(res);
}

// --- Custom Prompt Jobs ---

export async function fetchCustomJobs(): Promise<CustomJob[]> {
  const res = await fetch("/api/jobs/custom");
  return parseJson<CustomJob[]>(res);
}

export async function createCustomJob(body: {
  name: string;
  prompt: string;
  schedule: string;
  trading_day_only?: boolean;
  delivery_channels?: string[];
}): Promise<{ id: string; name: string; schedule: string; delivery_channels: string[] }> {
  const res = await fetch("/api/jobs/custom", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parseJson(res);
}

export async function updateCustomJob(
  jobId: string,
  patch: Partial<CustomJob>,
): Promise<Pick<CustomJob, "id" | "name" | "enabled" | "delivery_channels">> {
  const res = await fetch(`/api/jobs/custom/${encodeURIComponent(jobId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return parseJson(res);
}

export async function deleteCustomJob(jobId: string): Promise<{ ok: boolean }> {
  const res = await fetch(`/api/jobs/custom/${encodeURIComponent(jobId)}`, {
    method: "DELETE",
  });
  return parseJson(res);
}

export async function runCustomJob(jobId: string): Promise<JobRun> {
  const res = await fetch(`/api/jobs/custom/${encodeURIComponent(jobId)}/run`, {
    method: "POST",
  });
  return parseJson<JobRun>(res);
}

export async function fetchCalendarWarnings(): Promise<string[]> {
  const response = await fetch("/api/scheduler/status");
  const status = await parseJson<{ calendar?: { warnings?: unknown } }>(response);
  const warnings = status.calendar?.warnings;
  if (!Array.isArray(warnings) || !warnings.every((message) => typeof message === "string")) {
    throw new Error("未取得休市安排的核对结果。");
  }
  return warnings;
}

export async function fetchSchedulerConfig(): Promise<SchedulerConfig> {
  const res = await fetch("/api/config/scheduler");
  return parseJson<SchedulerConfig>(res);
}

export async function updateSchedulerConfig(
  patch: Partial<SchedulerConfig>,
): Promise<SchedulerConfigUpdateResponse> {
  const res = await fetch("/api/config/scheduler", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return parseJson<SchedulerConfigUpdateResponse>(res);
}

export type ResearchTask = {
  id: string;
  title: string;
  status: "active" | "paused" | "cancelled" | "ended";
  deadline_passed: boolean;
  spec: {
    symbols: string[];
    hypotheses: { id: string; statement: string; evidence_requirements: string[] }[];
    schedule: { time: string; timezone: string };
    ends_at: string;
  };
  execution: { state: string; next_check_at: string | null; last_check_at: string | null; checks_used: number };
};

const taskId = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

export async function fetchResearchNotices(signal: AbortSignal) {
  type Notice = ResearchNotice & { title: string; message: string; research_task_id: string | null; research_check_id: string | null };
  const rows = await parseJson<Notice[]>(await fetch("/api/notifications", { signal }));
  return rows.flatMap(row => {
    const { research_task_id: task, research_check_id: check } = row;
    const links = researchLinks(row).map(link => ({ key: link.key, label: link.name, url: `/bots/${row.bot_id}?${link.query}` }));
    if (task && check && taskId.test(task) && taskId.test(check)) {
      links.push({ key: check, label: "", url: `?task=${task}&check=${check}` });
    }
    return links.length ? [{ links, title: row.title, message: row.message }] : [];
  }).reverse();
}

type ResearchCheck = {
  task_id: string;
  run_id: string;
  status: string;
  created_at: string;
  finished_at: string | null;
  hypotheses: ResearchTask["spec"]["hypotheses"];
  result: null | {
    summary: string;
    gaps: string[];
    assessments: {
      symbol: string;
      hypothesis_id: string;
      explanation: string;
      evidence: { requirement: number; provider: string; observed_on: string; value: string | number | boolean }[];
    }[];
  };
};

export async function fetchResearchCheck(task: string, check: string, signal: AbortSignal) {
  if (!taskId.test(task) || !taskId.test(check)) throw new ApiError("检查链接无效。", 400);
  return parseJson<ResearchCheck>(await fetch(`/api/research/tasks/${task}/checks/${check}`, { signal }));
}

export async function fetchResearchTask(id: string, signal: AbortSignal) {
  if (!taskId.test(id)) throw new ApiError("任务链接无效。", 400);
  return parseJson<ResearchTask>(await fetch(`/api/research/tasks/${id}`, { signal }));
}

export async function fetchResearchTasks(after: number, signal: AbortSignal) {
  return parseJson<{ tasks: ResearchTask[]; next_cursor: number | null }>(
    await fetch(`/api/research/tasks?after=${after}`, { signal }),
  );
}
