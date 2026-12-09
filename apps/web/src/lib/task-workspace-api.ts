import { executionLabels } from "../../../shared/execution-labels";
export type WorkflowNode = {
  id: string;
  name: string;
  type: string;
  uses: string;
  assignable?: boolean;
  depends_on: string[];
  input_steps: string[];
  participant: {
    kind: "agent" | "workflow" | "tool" | "bot";
    name: string;
    bot_id?: string;
    work_id?: string;
  };
  status: string;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  summary: string;
  result: unknown;
  children?: WorkflowNode[];
};
export type WorkflowEvent = {
  id: string;
  step_id: string;
  at: string;
  kind: "started" | "finished";
  status: string;
  input_steps: string[];
};
export type TaskWorkspace = {
  enabled?: boolean;
  job_id: string;
  name: string;
  workflow_id: string;
  workflow_version: number | null;
  definition_source: "current" | "snapshot" | "trace";
  record_incomplete: boolean;
  run: {
    id: string;
    status: string;
    started_at: string | null;
    finished_at: string | null;
    message: string;
    error: string | null;
  } | null;
  nodes: WorkflowNode[];
  events: WorkflowEvent[];
  assignments: Record<string, { bot_id: string | null; revision: number }>;
  assignment_revisions: Record<string, number>;
};

export async function saveTaskAssignment(
  jobId: string,
  stepId: string,
  body: { request_id: string; expected_revision: number; bot_id: string | null },
) {
  const response = await fetch(
    `/api/jobs/${encodeURIComponent(jobId)}/assignments/${encodeURIComponent(stepId)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  const result = await response.json();
  if (!response.ok) throw new Error(result.detail?.message ?? "分工保存失败，请重试。");
  return result as { revision: number; bot_id: string | null };
}

export async function fetchTaskWorkspace(
  jobId: string,
  runId: string | null,
  signal?: AbortSignal,
): Promise<TaskWorkspace> {
  const params = new URLSearchParams();
  if (runId) params.set("run_id", runId);
  const response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/workspace?${params}`, {
    signal,
  });
  const result = await response.json();
  if (!response.ok)
    throw new Error(
      typeof result.detail === "string" ? result.detail : "任务工作区读取失败，请重试。",
    );
  return result;
}

export const workflowStatus = (status: string) =>
  (
    ({ ...executionLabels,
      not_started: "尚未开始",
      waiting: "等待执行",
      pending: "等待执行",
      cancelled: "已停止",
    }) as Record<string, string>
  )[status] ?? "状态未知";
