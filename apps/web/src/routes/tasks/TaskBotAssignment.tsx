import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { botApi, type Bot } from "@/lib/bot-api";
import {
  saveTaskAssignment,
  type WorkflowNode,
  type TaskWorkspace,
} from "@/lib/task-workspace-api";
import { Button } from "@/components/ui/button";
import { QueryNotice } from "@/components/layout/WorkspaceState";

export function TaskBotAssignment({
  workspace,
  node,
}: {
  workspace: TaskWorkspace;
  node: WorkflowNode;
}) {
  const [drafts, setDrafts] = useState<Record<string, { botId: string; revision: number }>>({});
  const client = useQueryClient();
  const request = useRef<{ fingerprint: string; id: string } | null>(null);
  const bots = useQuery({
    queryKey: ["bots", "list"],
    queryFn: ({ signal }) => botApi<{ bots: Bot[] }>("", "GET", undefined, signal),
    enabled: !!node.assignable,
  });
  const mutation = useMutation({
    mutationFn: async () => {
      const body = {
        bot_id: drafts[node.id]?.botId || null,
        expected_revision: drafts[node.id]?.revision ?? 0,
      };
      const fingerprint = JSON.stringify([workspace.job_id, node.id, body]);
      if (request.current?.fingerprint !== fingerprint)
        request.current = { fingerprint, id: crypto.randomUUID() };
      const receipt = await saveTaskAssignment(workspace.job_id, node.id, {
        ...body,
        request_id: request.current.id,
      });
      return { stepId: node.id, receipt };
    },
    onSuccess: async ({ stepId, receipt }) => {
      client.setQueriesData<TaskWorkspace>(
        { queryKey: ["task-workspace", workspace.job_id] },
        (old) => {
          if (!old || (old.assignment_revisions[stepId] ?? 0) > receipt.revision) return old;
          return {
            ...old,
            assignments: { ...old.assignments, [stepId]: receipt },
            assignment_revisions: { ...old.assignment_revisions, [stepId]: receipt.revision },
          };
        },
      );
      setDrafts((old) => {
        const next = { ...old };
        delete next[stepId];
        return next;
      });
      request.current = null;
      await client.invalidateQueries({ queryKey: ["task-workspace", workspace.job_id] });
    },
  });
  useEffect(() => {
    mutation.reset();
  }, [node.id]);
  if (!node.assignable) return null;
  if (bots.isPending)
    return (
      <p className="task-secondary" role="status">
        正在读取可分配的 Bot…
      </p>
    );
  if (bots.error)
    return (
      <QueryNotice title="无法读取 Bot" error={bots.error} retry={() => void bots.refetch()} />
    );
  const current = workspace.assignments[node.id]?.bot_id ?? "";
  const selected = drafts[node.id]?.botId ?? current;
  return (
    <section className="task-assignment">
      <h3>后续运行的分工</h3>
      <p className="task-secondary">选择 Bot 后，这一研究环节会使用它的权限、执行时限与记忆。</p>
      <div className="task-bot-discussion">
        <label>
          负责人
          <select
            aria-label="分配研究环节的 Bot"
            value={selected}
            onChange={(event) => {
              setDrafts((old) => ({
                ...old,
                [node.id]: {
                  botId: event.target.value,
                  revision: old[node.id]?.revision ?? workspace.assignment_revisions[node.id] ?? 0,
                },
              }));
              mutation.reset();
            }}
            disabled={mutation.isPending}
          >
            <option value="">内置研究 Agent</option>
            {bots.data?.bots.map((bot) => (
              <option
                key={bot.id}
                value={bot.id}
                disabled={bot.lifecycle !== "active" || !bot.spec.autonomy_enabled}
              >
                {bot.spec.name}
                {bot.lifecycle === "archived" ? "（已归档）" : bot.lifecycle === "paused" ? "（已暂停）" : !bot.spec.autonomy_enabled ? "（未开启主动跟进）" : ""}
              </option>
            ))}
          </select>
        </label>
        <Button
          variant="outline"
          size="sm"
          disabled={selected === current || mutation.isPending}
          onClick={() => mutation.mutate()}
        >
          {mutation.isPending ? "正在保存" : "保存分工"}
        </Button>
      </div>
      {mutation.error ? (
        <p role="alert" className="task-error">
          {mutation.error.message}
        </p>
      ) : null}
      {mutation.isSuccess ? (
        <p role="status" className="task-secondary">
          分工已保存，将用于后续运行。
        </p>
      ) : null}
    </section>
  );
}
