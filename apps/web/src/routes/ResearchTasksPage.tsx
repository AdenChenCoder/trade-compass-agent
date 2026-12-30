import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { FileSearch } from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { PageHeading } from "@/components/layout/PageHeading";
import { EmptyState, QueryNotice } from "@/components/layout/WorkspaceState";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ApiError } from "@/lib/agent-api";
import { fetchResearchCheck, fetchResearchNotices, fetchResearchTask, fetchResearchTasks, type ResearchTask } from "@/lib/workbench-api";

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

function ResearchNotices() {
  const query = useQuery({
    queryKey: ["research-notices"], queryFn: ({ signal }) => fetchResearchNotices(signal), retry: false,
  });
  if (query.isError) return <QueryNotice title="无法读取研究通知" error={query.error} retry={() => void query.refetch()} />;
  if (!query.data?.length) return null;
  return <section className="space-y-2">
    <h2 className="font-medium">最近的研究通知</h2>
    <Card className="divide-y">
      {query.data.map(row => row.links.length === 1
        ? <Link key={row.links[0].key} to={row.links[0].url}
            className="block p-4 [overflow-wrap:anywhere] hover:bg-muted">
            <span>{row.title}</span>
            <p className="line-clamp-2 text-sm text-muted-foreground">{row.message}</p>
          </Link>
        : <div key={row.links[0].key} className="p-4 [overflow-wrap:anywhere]">
            <span>{row.title}</span>
            <p className="whitespace-pre-wrap text-sm text-muted-foreground">{row.message}</p>
            {row.links.map(link => <Link key={link.key} to={link.url}
              className="mt-2 block text-sm underline">查看依据 · {link.label}</Link>)}
          </div>)}
    </Card>
  </section>;
}

const checkStates: Record<string, string> = {
  completed: "检查完成", degraded: "检查存在资料缺口", failed: "检查失败", timed_out: "检查超时",
  queued: "等待检查", running: "检查中", cancelled: "检查已取消", interrupted: "检查中断",
};

function CheckDetail({ task, run }: { task: string; run: string }) {
  const query = useQuery({
    queryKey: ["research-check", task, run],
    queryFn: ({ signal }) => fetchResearchCheck(task, run, signal), retry: false,
  });
  if (query.error instanceof ApiError && [400, 404].includes(query.error.status)) {
    return <EmptyState icon={FileSearch} title={query.error.message} />;
  }
  if (query.isError) return <QueryNotice title="无法读取检查记录" error={query.error} retry={() => void query.refetch()} />;
  if (!query.data) return <p role="status">正在读取检查记录…</p>;
  const { status, created_at, finished_at, result, hypotheses } = query.data;
  return <Card className="[overflow-wrap:anywhere]">
    <CardHeader>
      <CardTitle>{checkStates[status] ?? "检查状态待确认"}</CardTitle>
      <p className="text-sm text-muted-foreground">{date(finished_at ?? created_at)}</p>
      <Link to={'?task=' + task} className="text-sm underline">查看所属任务</Link>
    </CardHeader>
    <CardContent className="space-y-4">
      {result ? <>
        <p>{result.summary}</p>
        {result.gaps.length > 0 && <ul className="list-disc space-y-1 pl-5 text-sm">
          {result.gaps.map((gap, i) => <li key={i}>{gap}</li>)}
        </ul>}
        {result.assessments.map(item => {
          const hypothesis = hypotheses.find(h => h.id === item.hypothesis_id);
          return <section key={item.symbol + item.hypothesis_id} className="space-y-2 border-t pt-4">
            <h2 className="font-medium">{item.symbol} · {hypothesis?.statement ?? item.hypothesis_id}</h2>
            <p className="whitespace-pre-wrap">{item.explanation}</p>
            <ul className="space-y-1 text-sm text-muted-foreground">
              {item.evidence.map((entry, i) => <li key={i}>
                {hypothesis?.evidence_requirements[entry.requirement]} {String(entry.value)} · {entry.provider} · {entry.observed_on}
              </li>)}
            </ul>
          </section>;
        })}
      </> : <p>本次检查暂无可用结论。</p>}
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
  const run = params.get("check");
  return <div className="workspace-page">
    <div className="page-container">
      <PageHeading icon={FileSearch} title={run !== null ? "检查记录" : "研究任务"} actions={(id !== null || run !== null) && <Link to="/research-tasks">全部任务</Link>} />
      {run !== null ? <CheckDetail task={id ?? ""} run={run} />
        : id === null ? <><ResearchNotices /><TaskList /></> : <TaskDetail id={id} />}
    </div>
  </div>;
}
