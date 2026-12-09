import { useBreadcrumb } from "@/components/layout/useBreadcrumb";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { ArrowLeft, ChevronRight, GitBranch, Play, Workflow } from "lucide-react";
import { PageHeading } from "@/components/layout/PageHeading";
import { EmptyState, QueryNotice } from "@/components/layout/WorkspaceState";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { MarkdownRenderer } from "@/components/ui/MarkdownRenderer";
import { fetchJobRuns, runJob } from "@/lib/workbench-api";
import { fetchTaskWorkspace, workflowStatus, type WorkflowNode } from "@/lib/task-workspace-api";
import { WorkflowGraph } from "./WorkflowGraph";
import { TaskBotDiscussion } from "./TaskBotDiscussion";
import { TaskBotAssignment } from "./TaskBotAssignment";
import "./tasks.css";

function formatTime(value: string | null) {
  return value ? new Date(value).toLocaleString("zh-CN") : "尚未开始";
}

function StepDetails({ node, onSelect }: { node: WorkflowNode; onSelect: (id: string) => void }) {
  return (
    <>
      <header className="task-detail-heading">
        <h2>{node.name}</h2>
        <span className="task-state" data-status={node.status}>
          {workflowStatus(node.status)}
        </span>
      </header>
      <p className="task-secondary">{node.participant.name}</p>
      {node.participant.bot_id ? (
        <Link
          className="task-text-link"
          to={`/bots/${node.participant.bot_id}?work=${encodeURIComponent(node.participant.work_id ?? "")}`}
        >
          打开 Bot 工作台 <ChevronRight size={14} />
        </Link>
      ) : null}
      {node.error ? (
        <p className="task-error" role="alert">
          {node.error}
        </p>
      ) : null}
      {node.summary ? (
        <div className="task-output">
          <MarkdownRenderer>{node.summary}</MarkdownRenderer>
        </div>
      ) : (
        <p className="task-secondary task-output">
          {["waiting", "not_started", "queued"].includes(node.status)
            ? "开始后可在这里查看工作进展与结果。"
            : node.result === null
              ? "这次运行没有保存本环节的详细结果。"
              : "本环节结果已保存。"}
        </p>
      )}
      {node.children?.length ? (
        <section className="task-subflow">
          <h3>内部协作</h3>
          {node.children.map((child) => (
            <button type="button" key={child.id} onClick={() => onSelect(child.id)}>
              <span>{child.name}</span>
              <span className="task-state" data-status={child.status}>
                {workflowStatus(child.status)}
              </span>
            </button>
          ))}
        </section>
      ) : null}
      <dl className="task-detail-times">
        <div>
          <dt>开始</dt>
          <dd>{formatTime(node.started_at)}</dd>
        </div>
        <div>
          <dt>结束</dt>
          <dd>{node.finished_at ? formatTime(node.finished_at) : "—"}</dd>
        </div>
      </dl>
      {node.result !== null ? (
        <details className="task-raw">
          <summary>查看原始结果</summary>
          <pre>
            {typeof node.result === "string" ? node.result : JSON.stringify(node.result, null, 2)}
          </pre>
        </details>
      ) : null}
    </>
  );
}

export function TaskWorkspacePage() {
  const { jobId = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const runId = params.get("run");
  const client = useQueryClient();
  const query = useQuery({
    queryKey: ["task-workspace", jobId, runId],
    queryFn: ({ signal }) => fetchTaskWorkspace(jobId, runId, signal),
    refetchInterval: 3000,
  });
  const runs = useQuery({
    queryKey: ["task-workspace-runs", jobId],
    queryFn: () => fetchJobRuns(50, jobId),
    refetchInterval: 15000,
  });
  const launch = useMutation({
    mutationFn: () => runJob(jobId),
    onSuccess: async (run) => {
      if (run.status !== "skipped") setParams({ run: run.id });
      else if (query.data?.run) setParams({ run: query.data.run.id });
      await client.invalidateQueries({ queryKey: ["task-workspace", jobId] });
      await client.invalidateQueries({ queryKey: ["task-workspace-runs", jobId] });
    },
  });
  const data = query.data;
  const skippedBeforeStart = data?.run?.status === "skipped" && data.run.started_at === null;
  useBreadcrumb(data?.name);
  if (!data)
    return (
      <div className="workspace-page">
        <div className="page-container">
          <Link className="task-text-link" to="/jobs">
            <ArrowLeft size={15} />
            日常任务
          </Link>
          {query.isPending ? (
            <Skeleton className="mt-6 h-80 w-full" />
          ) : (
            <QueryNotice
              title="无法读取任务工作区"
              error={query.error}
              retry={() => void query.refetch()}
            />
          )}
        </div>
      </div>
    );

  const selected =
    data.nodes.find((node) => node.id === params.get("step")) ??
    data.nodes.find((node) => node.status === "running") ??
    data.nodes[0];
  const childPath = params.get("child")?.split("/").filter(Boolean) ?? [];
  let selectedChild: WorkflowNode | undefined;
  let children = selected?.children;
  for (const id of childPath) {
    selectedChild = children?.find((node) => node.id === id);
    children = selectedChild?.children;
  }
  function selectStep(id: string) {
    const next = new URLSearchParams(params);
    next.set("step", id);
    next.delete("child");
    if (!next.has("run") && data?.run) next.set("run", data.run.id);
    setParams(next, { replace: true });
  }
  const participants = data.nodes.filter((node) => node.participant.kind !== "tool");
  const selectedNames = new Map(data.nodes.map((node) => [node.id, node.name]));
  return (
    <div className="workspace-page task-workspace-page">
      <div className="page-container">
        <Link className="task-text-link task-back" to="/jobs">
          <ArrowLeft size={15} />
          日常任务
        </Link>
        <PageHeading
          icon={Workflow}
          title={data.name}
          actions={
            <Button
              disabled={
                data.enabled === false ||
                launch.isPending ||
                ["running", "queued"].includes(data.run?.status ?? "")
              }
              onClick={() => launch.mutate()}
            >
              <Play size={15} />
              {launch.isPending ? "正在提交" : "运行任务"}
            </Button>
          }
        />
        <div className="task-workspace-meta">
          <span className="task-state" data-status={data.run?.status ?? "not_started"}>
            {workflowStatus(data.run?.status ?? "not_started")}
          </span>
          <span>{skippedBeforeStart ? "未启动" : formatTime(data.run?.started_at ?? null)}</span>
          <label>
            运行
            <select
              aria-label="选择任务运行"
              value={runId ?? ""}
              onChange={(event) => setParams(event.target.value ? { run: event.target.value } : {})}
            >
              <option value="">最近一次</option>
              {runs.data?.map((run) => (
                <option key={run.id} value={run.id}>
                  {formatTime(run.status === "skipped" && run.execution_started_at === null ? run.finished_at ?? null : run.started_at)} · {workflowStatus(run.status)}
                </option>
              ))}
            </select>
          </label>
        </div>
        {launch.error ? (
          <div className="query-notice" role="alert">
            <div>
              <strong>未确认任务是否已启动</strong>
              <p>{launch.error.message} 请先更新运行记录，确认后再提交。</p>
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                void query.refetch();
                void runs.refetch();
              }}
            >
              更新记录
            </Button>
          </div>
        ) : null}
        {launch.data?.status === "skipped" ? (
          <p className="task-record-notice" role="status">
            本次请求已跳过，请查看最新运行状态。
          </p>
        ) : null}
        {query.error ? (
          <QueryNotice
            title="更新未成功，当前显示上次读取的记录"
            error={query.error}
            retry={() => void query.refetch()}
          />
        ) : null}
        {runs.error ? (
          <QueryNotice
            title="无法读取运行列表"
            error={runs.error}
            retry={() => void runs.refetch()}
          />
        ) : null}
        {data.definition_source === "trace" ? (
          <p className="task-record-notice">这次运行未保存流程版本，当前按已有执行记录展示。</p>
        ) : null}
        {data.record_incomplete ? (
          <p role="status" className="task-record-notice">
            部分运行记录无法读取，当前流程可能不完整。
          </p>
        ) : null}
        {data.run?.error ? <p className="task-error">{data.run.error}</p> : null}
        {skippedBeforeStart && data.run?.message ? <p className="task-record-notice">{data.run.message}</p> : null}
        <div className="task-participants" aria-label="参与环节">
          {participants.map((node) => (
            <button
              key={node.id}
              type="button"
              aria-pressed={selected?.id === node.id}
              onClick={() => selectStep(node.id)}
            >
              {node.participant.name}
              <span className="task-state" data-status={node.status}>
                {workflowStatus(node.status)}
              </span>
            </button>
          ))}
        </div>
        <section aria-label="工作流程">
          <h2 className="task-section-title">工作流程</h2>
          {data.nodes.length ? (
            <WorkflowGraph nodes={data.nodes} selected={selected?.id ?? ""} onSelect={selectStep} />
          ) : (
            <EmptyState
              icon={GitBranch}
              title="暂无步骤记录"
              description="这次任务尚未留下可读取的执行步骤。"
            />
          )}
        </section>
        <div className="task-workspace-bottom">
          <section aria-label="协作动态">
            <h2 className="task-section-title">协作动态</h2>
            {data.events.length ? (
              <ol className="task-event-list">
                {data.events
                  .slice()
                  .reverse()
                  .map((event, index) => (
                    <li key={event.id ?? `${event.step_id}-${index}`}>
                      <time>{new Date(event.at).toLocaleTimeString("zh-CN")}</time>
                      <button type="button" onClick={() => selectStep(event.step_id)}>
                        <span>
                          {selectedNames.get(event.step_id)} ·{" "}
                          {event.kind === "started" ? "开始工作" : workflowStatus(event.status)}
                        </span>
                        {event.input_steps.length ? (
                          <small>
                            接收
                            {event.input_steps.map((id) => selectedNames.get(id) ?? id).join("、")}
                            的结果
                          </small>
                        ) : null}
                      </button>
                    </li>
                  ))}
              </ol>
            ) : (
              <p className="task-secondary">任务开始后会记录各环节的工作与交接。</p>
            )}
          </section>
          <section className="task-step-detail" aria-label="环节详情">
            {selected ? (
              <>
                {selectedChild ? (
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => {
                      const next = new URLSearchParams(params);
                      const parentPath = childPath.slice(0, -1).join("/");
                      if (parentPath) next.set("child", parentPath);
                      else next.delete("child");
                      setParams(next, { replace: true });
                    }}
                  >
                    <ArrowLeft size={14} />
                    返回 {selected.name}
                  </Button>
                ) : null}
                <StepDetails
                  node={selectedChild ?? selected}
                  onSelect={(id) => {
                    const next = new URLSearchParams(params);
                    next.set("child", [...childPath, id].join("/"));
                    next.set("step", selected.id);
                    if (data.run) next.set("run", data.run.id);
                    setParams(next, { replace: true });
                  }}
                />
                {data.run && !selectedChild ? (
                  <TaskBotDiscussion
                    context={{ job_id: jobId, run_id: data.run.id, step_id: selected.id }}
                  />
                ) : null}
                <TaskBotAssignment workspace={data} node={selected} />
              </>
            ) : null}
          </section>
        </div>
      </div>
    </div>
  );
}
