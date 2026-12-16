import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { FileSearch } from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { PageHeading } from "@/components/layout/PageHeading";
import { EmptyState, QueryNotice } from "@/components/layout/WorkspaceState";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ApiError } from "@/lib/agent-api";
import { fetchResearchTask, fetchResearchTasks, type ResearchTask } from "@/lib/workbench-api";

const states: Record<string, string> = {
  paused: "已暂停", ended: "已结束", cancelled: "已取消", queued: "等待检查", running: "检查中",
  activation_required: "等待启用", configuration_required: "尚未完成检查配置",
  scheduler_stopped: "自动检查未运行", budget_exhausted: "检查次数已用完", waiting: "等待下次检查",
};

function status(task: ResearchTask) {
  if (task.status !== "active") return states[task.status] ?? "状态待确认";
  if (task.deadline_passed) return "已到截止时间";
  return states[task.execution.state] ?? "状态待确认";
}

const date = (value: string) => new Date(value).toLocaleString("zh-CN", { hour12: false });

function TaskDetail({ id }: { id: string }) {
  const query = useQuery({
    queryKey: ["research-task", id], queryFn: ({ signal }) => fetchResearchTask(id, signal), retry: false,
  });
  const task = query.data;
  if (query.error instanceof ApiError && [400, 404].includes(query.error.status)) {
    return <EmptyState icon={FileSearch} title={query.error.message} />;
  }
  if (query.isError) return <QueryNotice title="无法读取研究任务" error={query.error} retry={() => void query.refetch()} />;
  if (!task) return <p role="status">正在读取研究任务…</p>;
  const { execution, spec } = task;
  return <Card className="[overflow-wrap:anywhere]">
    <CardHeader>
      <CardTitle>{task.title}</CardTitle>
      <p className="text-sm text-muted-foreground">{spec.symbols.join("、")}</p>
    </CardHeader>
    <CardContent className="space-y-5">
      <div className="space-y-1 text-sm">
        <strong>{status(task)}</strong>
        <p>每个交易日 {spec.schedule.time}（{spec.schedule.timezone}）</p>
        <p>截止时间 {date(spec.ends_at)}</p>
        <p>已检查 {execution.checks_used} 次</p>
        {execution.last_check_at && <p>上次检查 {date(execution.last_check_at)}</p>}
        {execution.state === "waiting" && !task.deadline_passed && execution.next_check_at &&
          <p>下次检查 {date(execution.next_check_at)}</p>}
      </div>
      {spec.hypotheses.map(item => <section className="border-t pt-4" key={item.id}>
        <h2 className="whitespace-pre-wrap font-medium">{item.statement}</h2>
        <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-muted-foreground">
          {item.evidence_requirements.map((text, i) => <li key={i}>{text}</li>)}
        </ul>
      </section>)}
    </CardContent>
  </Card>;
}

function TaskList() {
  const query = useInfiniteQuery({
    queryKey: ["research-tasks"], initialPageParam: 0, retry: false,
    queryFn: ({ pageParam, signal }) => fetchResearchTasks(pageParam, signal),
    getNextPageParam: page => page.next_cursor,
  });
  if (query.isPending) return <p role="status">正在读取研究任务…</p>;
  if (query.isError && !query.isFetchNextPageError) {
    return <QueryNotice title="无法读取研究任务" error={query.error} retry={() => void query.refetch()} />;
  }
  const tasks = query.data?.pages.flatMap(page => page.tasks) ?? [];
  if (!tasks.length) return <EmptyState icon={FileSearch} title="暂无研究任务" />;
  return <>
    <Card className="divide-y">
      {tasks.map(task => <Link to={'?task=' + task.id} key={task.id}
        className="flex flex-wrap items-center justify-between gap-2 p-4 hover:bg-muted">
        <span className="min-w-0 [overflow-wrap:anywhere]">{task.title}</span>
        <span className="text-sm text-muted-foreground">{status(task)}</span>
      </Link>)}
    </Card>
    {query.isFetchNextPageError ? <QueryNotice title="无法加载更多任务" error={query.error} retry={() => void query.fetchNextPage()} />
      : query.hasNextPage && <Button variant="outline" disabled={query.isFetching} onClick={() => void query.fetchNextPage()}>加载更多</Button>}
  </>;
}

export function ResearchTasksPage() {
  const [params] = useSearchParams();
  const id = params.get("task");
  return <div className="workspace-page">
    <div className="page-container">
      <PageHeading icon={FileSearch} title="研究任务" actions={id !== null && <Link to="/research-tasks">全部任务</Link>} />
      {id === null ? <TaskList /> : <TaskDetail id={id} />}
    </div>
  </div>;
}
