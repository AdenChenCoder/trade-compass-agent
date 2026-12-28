import { MemoryRouter } from "react-router-dom";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { JobsPage } from "./JobsPage";
import * as api from "@/lib/workbench-api";
vi.mock("@/lib/workbench-api", () => ({ createCustomJob: vi.fn(), deleteCustomJob: vi.fn(), fetchCustomJobs: vi.fn(), fetchJobRunDetail: vi.fn(), fetchJobRuns: vi.fn(), fetchJobs: vi.fn(), fetchSchedulerConfig: vi.fn(), fetchCalendarWarnings: vi.fn(), runCustomJob: vi.fn(), runJob: vi.fn(), updateBuiltinJob: vi.fn(), updateCustomJob: vi.fn(), updateSchedulerConfig: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let view: HTMLDivElement; let root: Root; let client: QueryClient;
const settle = async () => { await act(async () => { await new Promise(resolve => setTimeout(resolve, 15)); }); };
async function click(selector: string) { await act(async () => view.querySelector<HTMLButtonElement>(selector)!.click()); await settle(); }
beforeEach(() => { vi.mocked(api.fetchCalendarWarnings).mockResolvedValue([]); });
afterEach(async () => { await act(async () => root?.unmount()); view?.remove(); client?.clear(); vi.resetAllMocks(); });
it.each([
  { status: "not_reviewed", stepStatus: "completed" as const, expected: "报告已生成。" },
  { status: "complete", stepStatus: "completed" as const, expected: "报告已完成核验。" },
  { status: "not_reviewed", stepStatus: "completed" as const, analysis: "本轮未交易，继续观察。", expected: "本轮未交易，继续观察。" },
  { status: "incomplete", stepStatus: "degraded" as const, finding: "K线数据暂不可用", expected: "K线数据暂不可用" },
  { status: "incomplete", stepStatus: "failed" as const, finding: "交易结果尚未确认，请核对账本", error: "连接中断", expected: "交易结果尚未确认，请核对账本" },
])("renders $status/$stepStatus step results without internal metadata", async ({ status, stepStatus, analysis, finding, error, expected }) => {
  const run = { id: "status-display", job_id: "close", status: stepStatus, started_at: "2026-11-18T15:10:00Z", ok: stepStatus === "completed", message: "运行结果" };
  vi.mocked(api.fetchJobs).mockResolvedValue([]);
  vi.mocked(api.fetchCustomJobs).mockResolvedValue([]);
  vi.mocked(api.fetchJobRuns).mockResolvedValue([run]);
  vi.mocked(api.fetchSchedulerConfig).mockResolvedValue({ enabled: false, timezone: "Asia/Shanghai", premarket_time: "08:50", morning_plan_time: "09:15", close_time: "15:10", eod_review_time: "15:30", postmarket_time: "16:30", weekly_day: "sat", weekly_time: "10:00" });
  vi.mocked(api.fetchJobRunDetail).mockResolvedValue({ ...run, step_runs: [{
    id: "trace-step", step_id: "report", status: stepStatus, error,
    data: {
      type: "agent", uses: "agent_close_analysis", ...(analysis ? { analysis } : {}),
      verification: {
        status, review_status: status === "complete" ? "completed" : "not_requested",
        execution: stepStatus === "failed" ? "unknown" : "completed",
        artifact_id: "private-reference", artifact_sha256: "private-digest",
        findings: finding ? [{ code: "private-finding-code", message: finding }] : [],
      },
    },
  }] });
  view = document.createElement("div"); document.body.append(view); root = createRoot(view);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter><JobsPage /></MemoryRouter></QueryClientProvider>)); await settle();
  await click('[role="tab"][id$="-history"]');
  await click('.run-disclosure');
  await click('[aria-label="步骤 report"]');
  expect(view.textContent).toContain(expected);
  if (error) expect(view.textContent).toContain(error);
  for (const internal of ["private-reference", "private-digest", "private-finding-code", "review_status", "not_reviewed"]) {
    expect(view.textContent).not.toContain(internal);
  }
  if (status !== "complete") expect(view.textContent).not.toContain("报告已完成核验");
  expect(api.runJob).not.toHaveBeenCalled();
  expect(api.runCustomJob).not.toHaveBeenCalled();
});
it("shows a partial report's concrete gap without exposing verification internals", async () => {
  const run = { id: "partial", job_id: "close", status: "degraded" as const, started_at: "2026-11-10T15:10:00Z", ok: false, message: "部分分析未完成", error: "持仓逻辑尚未评估" };
  vi.mocked(api.fetchJobs).mockResolvedValue([]);
  vi.mocked(api.fetchCustomJobs).mockResolvedValue([]);
  vi.mocked(api.fetchJobRuns).mockResolvedValue([run]);
  vi.mocked(api.fetchSchedulerConfig).mockResolvedValue({ enabled: false, timezone: "Asia/Shanghai", premarket_time: "08:50", morning_plan_time: "09:15", close_time: "15:10", eod_review_time: "15:30", postmarket_time: "16:30", weekly_day: "sat", weekly_time: "10:00" });
  vi.mocked(api.fetchJobRunDetail).mockResolvedValue({ ...run, step_runs: [{ id: "s", step_id: "report", status: "degraded", data: {
    verification: { status: "incomplete", execution: "completed", report: "partial", artifact_id: "private-reference", findings: [{ code: "required_content_missing", message: "持仓逻辑尚未评估" }] },
  } }] });
  view = document.createElement("div"); document.body.append(view); root = createRoot(view);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter><JobsPage /></MemoryRouter></QueryClientProvider>)); await settle();
  await click('[role="tab"][id$="-history"]');
  await click('.run-disclosure');
  await click('[aria-label="步骤 report"]');
  expect(view.textContent).toContain('执行完成 · 报告部分完成');
  expect(view.textContent).toContain('未完成原因');
  expect(view.textContent).toContain('持仓逻辑尚未评估');
  expect(view.textContent).not.toContain('private-reference');
  expect(view.textContent).not.toContain('required_content_missing');
  expect(view.textContent).not.toContain('Agent 执行失败');
  expect(api.runJob).not.toHaveBeenCalled();
});
it("opens run and step details without executing a job, and retries a failed detail read", async () => {
  const run = { id: "run-1", job_id: "premarket", status: "failed" as const, started_at: "2026-10-20T08:00:00Z", ok: false, message: "研究未完成", error: "数据不完整" };
  vi.mocked(api.fetchJobs).mockResolvedValue([{ id: "premarket", name: "盘前扫描", cadence: "trading_day 08:50", enabled: true, delivery_channels: ["web_log"] }]);
  vi.mocked(api.fetchCustomJobs).mockResolvedValue([]);
  vi.mocked(api.fetchJobRuns).mockResolvedValue([run]);
  vi.mocked(api.fetchSchedulerConfig).mockResolvedValue({ enabled: false, timezone: "Asia/Shanghai", premarket_time: "08:50", morning_plan_time: "09:15", close_time: "15:10", eod_review_time: "15:30", postmarket_time: "16:30", weekly_day: "sat", weekly_time: "10:00" });
  vi.mocked(api.fetchJobRunDetail).mockRejectedValueOnce(new Error("读取中断"));
  view = document.createElement("div"); document.body.append(view); root = createRoot(view);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter><JobsPage /></MemoryRouter></QueryClientProvider>)); await settle();
  expect(api.fetchJobRunDetail).not.toHaveBeenCalled();
  const channels = view.querySelector<HTMLButtonElement>(".delivery-trigger")!;
  expect(channels.getAttribute('aria-expanded')).toBe('false');
  await click('.delivery-trigger');
  expect(channels.getAttribute('aria-expanded')).toBe('true');
  expect(api.updateBuiltinJob).not.toHaveBeenCalled();
  await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="关闭渠道设置"]')!.click()); await settle();
  await click('[role="tab"][id$="-history"]');
  await click('.run-disclosure');
  expect(view.querySelector('.run-disclosure')?.getAttribute('aria-expanded')).toBe('true');
  expect(view.querySelector('[role="alert"]')?.textContent).toContain('无法加载运行详情');
  vi.mocked(api.fetchJobRunDetail).mockResolvedValue({ ...run, step_runs: [{ id: "s1", step_id: "check", status: "failed", error: "缺少日期证据" }] });
  await click('[role="alert"] button');
  await click('[aria-label="步骤 check"]');
  expect(view.textContent).toContain('缺少日期证据');
  expect(api.runJob).not.toHaveBeenCalled();
  expect(api.runCustomJob).not.toHaveBeenCalled();
  expect(api.updateSchedulerConfig).not.toHaveBeenCalled();
});

it("saves channels through the matching job API, retains a channel, and keeps failed saves visibly unchanged", async () => {
  let builtinChannels = ['web_log'];
  let customChannels = ['web_log'];
  vi.mocked(api.fetchJobs).mockImplementation(async () => [{ id: 'premarket', name: '盘前扫描', cadence: 'trading_day 08:50', enabled: true, delivery_channels: builtinChannels }]);
  vi.mocked(api.fetchCustomJobs).mockImplementation(async () => [{ id: 'custom-1', name: '自建观察', prompt: '观察市场', schedule: 'trading_day 10:30', enabled: true, delivery_channels: customChannels, trading_day_only: true, created_by: 'user', created_at: null }]);
  vi.mocked(api.fetchJobRuns).mockResolvedValue([]);
  vi.mocked(api.fetchSchedulerConfig).mockResolvedValue({ enabled: false, timezone: 'Asia/Shanghai', premarket_time: '08:50', morning_plan_time: '09:15', close_time: '15:10', eod_review_time: '15:30', postmarket_time: '16:30', weekly_day: 'sat', weekly_time: '10:00' });
  vi.mocked(api.updateBuiltinJob).mockImplementation(async (id, patch) => { builtinChannels = patch.delivery_channels; return { id, delivery_channels: builtinChannels }; });
  vi.mocked(api.updateCustomJob).mockImplementation(async (id, patch) => { customChannels = patch.delivery_channels!; return { id, name: '自建观察', enabled: true, delivery_channels: customChannels }; });
  view = document.createElement('div'); document.body.append(view); root = createRoot(view);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter><JobsPage /></MemoryRouter></QueryClientProvider>)); await settle();
  const option = (label: string) => [...document.querySelectorAll<HTMLLabelElement>('.delivery-option')].find(el => el.textContent === label)!.querySelector<HTMLInputElement>('input')!;
  const change = async (label: string) => { await act(async () => option(label).click()); await settle(); };
  await click('[aria-label="调整 盘前扫描 的推送渠道"]');
  await change('Web 通知');
  expect(document.querySelector('.delivery-error')?.textContent).toBe('至少保留一个推送渠道');
  expect(api.updateBuiltinJob).not.toHaveBeenCalled();
  let finishSave!: () => void;
  vi.mocked(api.updateBuiltinJob).mockImplementationOnce(async (id, patch) => {
    await new Promise<void>(resolve => { finishSave = resolve; });
    builtinChannels = patch.delivery_channels;
    return { id, delivery_channels: builtinChannels };
  });
  await change('飞书');
  expect(option('企业微信').matches(':disabled')).toBe(true);
  expect(document.querySelector('.delivery-popover [role="status"]')?.textContent).toBe('正在保存…');
  await change('企业微信');
  expect(api.updateBuiltinJob).toHaveBeenCalledTimes(1);
  await act(async () => finishSave()); await settle();
  expect(api.updateBuiltinJob).toHaveBeenLastCalledWith('premarket', { delivery_channels: ['web_log', 'feishu'] });
  expect(option('飞书').checked).toBe(true);
  expect(document.querySelector('.delivery-popover [role="status"]')?.textContent).toBe('已保存');
  vi.mocked(api.updateBuiltinJob).mockRejectedValueOnce(new Error('保存失败，请重试'));
  await change('飞书');
  expect(option('飞书').checked).toBe(true);
  expect(document.querySelector('.delivery-error')?.textContent).toBe('保存失败，请重试');
  await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="关闭渠道设置"]')!.click()); await settle();
  await click('[aria-label="调整 自建观察 的推送渠道"]');
  await change('企业微信');
  expect(api.updateCustomJob).toHaveBeenLastCalledWith('custom-1', { delivery_channels: ['web_log', 'wecom'] });
  expect(option('企业微信').checked).toBe(true);
  expect(api.runJob).not.toHaveBeenCalled();
  expect(api.runCustomJob).not.toHaveBeenCalled();
});

it("keeps the time draft and the saved board across calendar warnings, errors and recovery", async () => {
  const warning = "2028 年休市安排尚未核实，暂按周一至周五安排交易日任务，节假日可能误执行。";
  vi.mocked(api.fetchCalendarWarnings).mockResolvedValueOnce([warning]).mockRejectedValueOnce(new Error("读取失败"));
  vi.mocked(api.fetchJobs).mockResolvedValue([]);
  vi.mocked(api.fetchCustomJobs).mockResolvedValue([]);
  vi.mocked(api.fetchJobRuns).mockResolvedValue([]);
  vi.mocked(api.fetchSchedulerConfig).mockResolvedValue({ enabled: false, timezone: "Asia/Shanghai", premarket_time: "08:50", morning_plan_time: "09:15", close_time: "15:10", eod_review_time: "15:30", postmarket_time: "16:30", weekly_day: "sat", weekly_time: "10:00" });
  view = document.createElement("div"); document.body.append(view); root = createRoot(view);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter><JobsPage /></MemoryRouter></QueryClientProvider>)); await settle();
  expect(view.querySelector('[role="alert"]')?.textContent).toBe(warning);
  await click('[aria-label="修改晨间计划时间 09:15"]');
  const time = view.querySelector<HTMLInputElement>('#morning_plan_time')!;
  expect(document.activeElement).toBe(time);
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(time, "09:20");
    time.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await click('[role="tab"][id$="-tasks"]');
  expect(view.querySelector('.schedule-board')?.textContent).toContain('09:15');
  expect(view.querySelector('.schedule-board')?.textContent).not.toContain('09:20');
  await click('[role="tab"][id$="-schedule"]');
  await act(async () => { await client.refetchQueries({ queryKey: ["scheduler-calendar"] }); });
  await settle();
  expect(view.textContent).toContain("暂时无法核对交易日历");
  expect(view.textContent).toContain(warning);
  await click('.query-notice button');
  expect(view.textContent).not.toContain(warning);
  expect(view.querySelector('[role="alert"]')).toBeNull();
  expect(api.fetchSchedulerConfig).toHaveBeenCalledTimes(1);
  expect(time.value).toBe('09:20');
  expect(view.querySelector('[role="status"]')?.textContent).toBe('有未保存的更改');
  expect(api.updateSchedulerConfig).not.toHaveBeenCalled();
  expect(api.runJob).not.toHaveBeenCalled();
});

it("renders run status badges and custom job source labels without falling back to unknown status", async () => {
  vi.mocked(api.fetchJobs).mockResolvedValue([]);
  vi.mocked(api.fetchCustomJobs).mockResolvedValue([
    { id: "c1", name: "收盘题材巡检", prompt: "复盘题材", schedule: "trading_day 15:20", enabled: true, delivery_channels: ["web_log"], trading_day_only: true, created_by: "agent", created_at: null },
  ]);
  vi.mocked(api.fetchJobRuns).mockResolvedValue([
    { id: "r-ok", job_id: "custom:c1", status: "completed", started_at: "2026-11-10T15:20:00Z", ok: true, message: "巡检完成" },
    { id: "r-int", job_id: "premarket", status: "interrupted", started_at: "2026-11-10T08:50:00Z", ok: false, message: "调度中断" },
  ]);
  vi.mocked(api.fetchSchedulerConfig).mockResolvedValue({ enabled: true, timezone: "Asia/Shanghai", premarket_time: "08:50", morning_plan_time: "09:15", close_time: "15:10", eod_review_time: "15:30", postmarket_time: "16:30", weekly_day: "sat", weekly_time: "10:00" });
  view = document.createElement("div"); document.body.append(view); root = createRoot(view);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => root.render(<QueryClientProvider client={client}><MemoryRouter><JobsPage /></MemoryRouter></QueryClientProvider>)); await settle();
  expect(view.querySelector('#custom-jobs')?.textContent).toContain('Agent 创建');
  await click('[role="tab"][id$="-history"]');
  const recentRunsText = view.querySelector('#recent-runs')?.textContent ?? '';
  expect(recentRunsText).toContain('收盘题材巡检（自建）');
  expect(recentRunsText).toContain('已完成');
  expect(recentRunsText).toContain('已中断');
  expect(recentRunsText).not.toContain('状态未知');
});
