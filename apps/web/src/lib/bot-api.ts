import type { BotSpecialist } from '../../../shared/bot-specialist';
import type { conversationWarnings, IntradayWatchStatus, ResearchSeries } from '../../../shared/bot-attention';
import type { Attention, CloseReviewWork, DecisionRecord, DelegationReceipt, Lab, ResponsibilityTrigger } from '../../../shared/bot-attention';
import type { ModelProbe } from '../../../shared/BotModelCooldown';
import { executionLabels } from "../../../shared/execution-labels";
export type BotSpec = {
  schema_version: 1; name: string; instructions: string; autonomy_enabled: boolean;
  capabilities: { market_data: boolean; web_research: boolean; quantitative_research: boolean; private_memory: boolean; experimental_lab?: boolean; portfolio_readonly?: boolean; watchlists_and_catalysts?: boolean; signal_evaluations?: boolean; pdf_filing_evidence?: boolean };
  budget: { runs_per_day: number; run_seconds: number; tool_calls: number; continuation_limit: number };
};
export type Bot = { is_primary?: boolean; activity?: { content: string; created_at: string } | null; work_counts?: Record<string, number>; id: string; revision: number; lifecycle: 'active' | 'paused' | 'archived'; spec: BotSpec; created_at: string; main_session_id: string };
export type TaskContext = { job_id: string; run_id: string; step_id: string };
export type DiscoveryLink = { report_id: string; study_id: string; day: string; revision: number; pending: boolean };
export type Work = { discovery_links?: DiscoveryLink[]; intraday_watch_status?: IntradayWatchStatus; id: string; title: string; objective: string; state: string; revision: number; outcome: string; created_at?: string; responsibility_id?: string | null; updated_at: string; task_context?: TaskContext; evidence_state?: string; cascade_stopped?: boolean; has_followup_history?: boolean; close_review?: CloseReviewWork; delegation_state?: string; next_review_at?: string };
export type Message = { message_id: string; role: string; content: string; timestamp: string; metadata?: { discovery_study?: string; research_series?: ResearchSeries; previous_study?: string; specialist?: BotSpecialist; attention_id?: string; work_id?: string; artifact_id?: string; source_ids?: string[]; task_context?: TaskContext; announcement_review_id?: string; observation_event_id?: string; risk_alert_event?: string; suspension_alert_event?: string; premarket_run_id?: string; premarket_issuer_links?: string[]; close_review_day?: string; weekly_run_id?: string; delegation_receipt?: DelegationReceipt } };
export type MessageReceipt = { request_id: string; message_id: string };
export type Memory = { id: string; content: string; revision: number; pinned: boolean; state: string };
export type Artifact = { id: string; title: string; revision: number; work_id: string; evidence_state: string; created_at: string };
export type Source = { id: string; name: string; collection: string; created_at: string };
export type Responsibility = { id: string; state: string; spec: { objective: string; trigger: ResponsibilityTrigger }; revision: number; created_at?: string; subscription_problem?: 'lab_ledger_unavailable' };
export type Run = { activity?: import("../../../shared/turn-activity").TurnActivity | null; run_id: string; work_id: string | null; purpose: string; status: string; error: string | null; created_at: string };
export type Snapshot = { conversation_issue?: keyof typeof conversationWarnings; has_discovery?: boolean; execution?: { runs_used: number; daily_limit: number; budget_exhausted: boolean; reset_at: string; retry_after: string | null; limited_until?: string | null; model_probe?: ModelProbe | null }; bot: Bot; messages: Message[]; message_receipt?: MessageReceipt | null; work: Work[]; attentions: Attention[]; labs: Lab[]; unavailable_labs?: { id: string; name: string; work_id?: string | null }[]; decisions: DecisionRecord[]; artifacts: Artifact[]; sources: Source[]; memory: Memory[]; responsibilities: Responsibility[]; runs: Run[]; cursor: number };
export type Runtime = { running: boolean; automatic: boolean; research_automatic?: boolean; model_configured: boolean; error?: string };
export type BotList = { bots: Bot[]; primary_bot_id: string | null; runtime: Runtime };
export const stateName = (value: string) => ({ ...executionLabels, active: '进行中', waiting_input: '等你回复', waiting_source: '等待后续资料', waiting_specialist: '等待专员研究', paused: '已暂停', cancelled: '已停止', archived: '已归档', ended: '已结束' } as Record<string, string>)[value] ?? value;
export class BotApiError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}
export async function botApi<T>(path = '', method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(`/api/bots${path}`, { method, signal, headers: { 'Content-Type': 'application/json' }, ...(body ? { body: JSON.stringify(body) } : {}) });
  const data = await response.json();
  if (!response.ok) throw new BotApiError(response.status, data.detail?.message ?? (response.status === 422 ? '内容未保存，请检查必填项和输入范围。' : '请求未完成，请重试。'));
  return data;
}
export const defaultSpec: BotSpec = { schema_version: 1, name: '策略研究员', instructions: '研究我提供的投资笔记，提炼观点、适用条件和风险；对可量化部分做验证，解释哪些值得参考、哪些证据不足，以及原因。', autonomy_enabled: true,
  capabilities: { market_data: true, web_research: true, quantitative_research: true, private_memory: true },
  budget: { runs_per_day: 24, run_seconds: 900, tool_calls: 20, continuation_limit: 4 } };
