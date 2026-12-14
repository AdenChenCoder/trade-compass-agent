import { getPnlClassName, positivePrefix } from "@/lib/market-presentation";
import { accountKindLabel } from "@/lib/account-labels";
import { sortByRecency } from "@/lib/recency";
import { EmptyState, QueryNotice } from "@/components/layout/WorkspaceState";
import { PageHeading } from "@/components/layout/PageHeading";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Brain, Database, FileText, TrendingUp, TrendingDown, Clock, Target, Search, Sparkles } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { NewBadge } from "@/components/ui/new-badge";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { fetchDecisions, curateDecisions, reflectDecision, fetchInstruments, fetchInstrumentPage, fetchMemory } from "@/lib/workbench-api";
import type { DecisionEntry, DecisionStats, MemoryEntry, MemoryResponse } from "@/lib/types";
import { cn } from "@/lib/utils";
import { MemoryReviewPanel, reviewOutcomeLabel } from "./MemoryReviewPanel";

function CapacityBar({ used, limit }: { used: number; limit: number }) {
  const pct = Math.min(Math.round((used / limit) * 100), 100);
  return (
    <div className="flex items-center gap-3">
      <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted">
        <div
          className={cn(
            "h-full rounded-full",
            pct > 95 ? "bg-destructive" : pct > 80 ? "bg-orange-500" : "bg-primary",
          )}
          style={{ width: `${pct}%` }}
        />
      </div>
      <span className={cn("shrink-0 text-xs tabular-nums", pct > 80 && "text-orange-500")}>
        {used}/{limit}
      </span>
    </div>
  );
}

function changeLabel(entry: MemoryEntry): string {
  if (entry.change_kind === "deduplicated") return "完全重复，已保留一条";
  if (entry.change_kind === "merged") return entry.review_method === "ai" ? "经 AI 审查后合并" : "已合并";
  if (entry.change_kind === "replaced") return entry.review_method === "ai" ? "经 AI 审查后修订" : "已更新";
  return "";
}

function MemoryChangeDetails({ entry }: { entry: MemoryEntry }) {
  if (entry.status !== "archived" || (!entry.change_kind && !entry.successors?.length &&
      (!entry.lineage_status || entry.lineage_status === "complete"))) return null;
  const deduplicated = entry.change_kind === "deduplicated";
  const summary = deduplicated ? "查看去重结果" : entry.change_kind === "merged" ? "查看合并结果" : "查看替代记录";
  const states: Record<string, string> = { active: "有效", candidate: "候选", archived: "历史" };
  const problems: Record<string, string> = {
    unavailable: "保留或替代记录缺失，无法完整展示去向。",
    ambiguous: "旧记录未注明替代版本，无法确定完整去向。",
    cycle: "历史关联存在循环，无法确定最终去向。",
  };
  return (
    <details className="pt-1 text-xs">
      <summary className="cursor-pointer text-primary">{summary}</summary>
      <div className="memory-lineage mt-3 space-y-3">
        <p className="text-muted-foreground">
          {deduplicated ? "完全重复的副本去重，未调用 AI 重写正文。" : entry.review_method === "ai"
            ? "修订方案经过 AI 审查后保存。" : "历史记录未注明是否经过 AI 审查。"}
        </p>
        {!deduplicated && entry.reason && <p className="whitespace-pre-wrap break-words">变更原因：{entry.reason}</p>}
        {entry.successors?.map((successor, index) => (
          <div key={`${successor.entry_id}:${successor.version}`} className="space-y-1">
            <p className="text-muted-foreground">
              {index === 0 ? (deduplicated ? "保留记录" : "替代记录") : "后续版本"}
              {` · ${states[successor.status] ?? successor.status} · v${successor.version}`}
            </p>
            <p className="whitespace-pre-wrap break-words leading-relaxed">{successor.text}</p>
            <p className="break-all text-muted-foreground">记录 ID：{successor.entry_id}</p>
          </div>
        ))}
        {entry.lineage_status && problems[entry.lineage_status] && <p role="status" className="text-muted-foreground">
          {problems[entry.lineage_status]}
        </p>}
      </div>
    </details>
  );
}

function MemoryEntries({ target }: { target: "memory" | "user" }) {
  const { data, isLoading, error, refetch } = useQuery<MemoryResponse>({
    queryKey: ["memory", target],
    queryFn: () => fetchMemory(target),
  });
  const [filter, setFilter] = useState("");
  const [memoryStatus, setMemoryStatus] = useState("active");

  if (isLoading) return <Skeleton className="h-40 w-full" />;
  if (error) return <QueryNotice title="记忆读取失败" error={error} retry={() => void refetch()} />;
  if (!data || data.entries.length === 0) {
    return (
      <EmptyState icon={target === "memory" ? Database : Target} title="还没有记忆记录" description="研究与对话会逐步积累记忆。" />
    );
  }

  const filtered = sortByRecency(
    data.entries.filter((entry) =>
      (memoryStatus === "all" || entry.status === memoryStatus) &&
      (!filter || entry.text.toLowerCase().includes(filter.toLowerCase()))),
    (entry) => entry.created_at,
    { tieBreak: "reverse-index" },
  );
  const stateLabels = { active: "有效", candidate: "候选", archived: "历史", all: "全部" };
  const sourceLabels: Record<string, string> = {
    agent: "Agent 记录",
    user: "用户记录",
    user_pin: "用户固定",
    curator: "记忆整理",
    promotion: "经验提炼",
    reflection: "交易复盘",
    dream: "后台归纳",
    dreaming: "后台归纳",
    legacy: "历史迁移",
  };
  const reasons: Record<string, string> = {
    admitted: "已采纳", legacy_admitted: "此前已采纳", awaiting_evidence: "等待更多证据", unverified_provenance: "来源待核实",
    capacity_review_required: "等待容量整理与价值比较", legacy_archived: "此前已停用",
    user_forgotten: "用户已停用", legacy_superseded: "已被新版本替代", insufficient_confidence: "依据不足，已退出",
    provenance_recovered: "来源已核实并更正", recovered_capacity_rejection: "此前因满额保存失败，已补回待评估",
  };

  return (
    <div className="space-y-4">
      <div className="memory-capacity">
        <p className="text-xs text-muted-foreground">有效记忆 · 候选和历史不占额度</p>
        <CapacityBar used={data.chars_used} limit={data.char_limit} />
      </div>
      <div className="memory-filters flex flex-wrap gap-2" aria-label="记忆状态">
        {Object.entries(stateLabels).map(([status, label]) => (
          <Button key={status} size="sm" variant={memoryStatus === status ? "default" : "outline"}
            aria-pressed={memoryStatus === status} onClick={() => setMemoryStatus(status)}>
            {label} {status === "all" ? data.entries.length : data.entries.filter((entry) => entry.status === status).length}
          </Button>
        ))}
      </div>
      <div className="relative">
        <Search className="absolute left-2.5 top-2.5 h-3.5 w-3.5 text-muted-foreground" />
        <Input
          placeholder="搜索记忆内容"
          aria-label="搜索记忆"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          className="h-8 pl-8 text-xs"
        />
      </div>
      <div className="space-y-2">
        {filtered.map((entry) => {
          const reviews = entry.reviews ?? [];
          const currentReview = reviews.find((review) => review.version === entry.version);
          const reason = changeLabel(entry) || (currentReview && reviewOutcomeLabel(currentReview.outcome)) ||
            (entry.reason && (reasons[entry.reason] ?? entry.reason));
          return (
            <div
              key={`${entry.entry_id}:${entry.version}:${entry.index}`}
              className="memory-entry group"
            >
              <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                <div className="min-w-0 flex-1 space-y-1">
                  <p className="leading-relaxed">{entry.text}</p>
                  <p className="text-xs text-muted-foreground">
                    {entry.pinned && (sourceLabels[entry.source] ?? entry.source) !== "用户固定" ? "用户固定 · " : ""}{sourceLabels[entry.source] ?? entry.source} · v{entry.version}
                    {reason ? ` · ${reason}` : ""}
                    {entry.status !== "archived" && entry.needs_review ? " · 待复评" : ""}
                  </p>
                  <MemoryChangeDetails entry={entry} />
                  {reviews.length === 0 && entry.status === "candidate" && (
                    <p className="text-xs text-muted-foreground">暂无可展示的评估记录</p>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  {entry.status !== "archived" && <NewBadge createdAt={entry.created_at} />}
                  <div className="flex items-center gap-2">
                    <span
                      className={cn(
                        "rounded px-1.5 py-0.5 text-[11px] font-medium tabular-nums",
                        entry.confidence > 0.7
                          ? "bg-green-50 text-green-700 dark:bg-green-950 dark:text-green-400"
                          : "bg-orange-50 text-orange-700 dark:bg-orange-950 dark:text-orange-400",
                      )}
                      title={`置信度：${entry.confidence.toFixed(3)}`}
                    >
                      置信度 {Math.round(entry.confidence * 100)}%
                    </span>
                    <span className="text-[11px] text-muted-foreground" title="访问次数">
                      访问 {entry.access_count} 次
                    </span>
                  </div>
                </div>
              </div>
              {reviews.length > 0 && <MemoryReviewPanel reviews={reviews} />}
            </div>
          );
        })}
        {filtered.length === 0 && (
          <p className="py-4 text-center text-xs text-muted-foreground">无匹配结果</p>
        )}
      </div>
      <p className="text-xs text-muted-foreground">
        共 {data.entries.length} 条 · 显示 {filtered.length} 条
      </p>
    </div>
  );
}

function StatsCards({ stats }: { stats: DecisionStats }) {
  return (
    <div className="decision-stats">
      <div className="decision-stat">
        <p className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">总决策</p>
        <p className="mt-1 text-2xl font-bold tabular-nums">{stats.total}</p>
      </div>
      <div className="decision-stat">
        <p className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">待结算</p>
        <p className="mt-1 text-2xl font-bold tabular-nums text-yellow-600 dark:text-yellow-400">
          {stats.pending}
          {(stats.partial ?? 0) > 0 && (
            <span className="ml-1 text-xs font-medium">+{stats.partial} 部分</span>
          )}
        </p>
      </div>
      <div className="decision-stat">
        <p className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">待复盘</p>
        <p className="mt-1 text-2xl font-bold tabular-nums text-blue-600 dark:text-blue-400">{stats.awaiting_reflection ?? 0}</p>
      </div>
      <div className="decision-stat">
        <p className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">已复盘</p>
        <p className="mt-1 text-2xl font-bold tabular-nums text-green-600 dark:text-green-400">{stats.reflected ?? 0}</p>
      </div>
      <div className="decision-stat">
        <p className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">胜率</p>
        <p className="mt-1 text-2xl font-bold tabular-nums">
          {stats.win_rate != null ? `${stats.win_rate}%` : "—"}
        </p>
      </div>
      <div className="decision-stat">
        <p className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">均盈亏</p>
        <p className={cn(
          "mt-1 text-2xl font-bold tabular-nums",
          getPnlClassName(stats.avg_pnl),
        )}>
          {stats.avg_pnl != null ? `${positivePrefix(stats.avg_pnl)}${stats.avg_pnl}%` : "—"}
        </p>
      </div>
    </div>
  );
}

function DecisionList() {
  const queryClient = useQueryClient();
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["decisions"],
    queryFn: () => fetchDecisions({ limit: 50 }),
  });
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [reflectingId, setReflectingId] = useState<string | null>(null);

  const curateMutation = useMutation({
    mutationFn: () => curateDecisions(20),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["decisions"] }),
  });

  const reflectMutation = useMutation({
    mutationFn: ({ id, reflection }: { id: string; reflection?: string }) => reflectDecision(id, reflection),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["decisions"] }),
    onSettled: () => setReflectingId(null),
  });

  if (isLoading) return <Skeleton className="h-40 w-full" />;
  if (error) return <QueryNotice title="无法加载决策记录" error={error} retry={() => void refetch()} />;
  if (!data) return null;

  const statusLabels: Record<string, string> = {
    all: "全部",
    pending: "待结算",
    partial: "部分结算",
    resolved: "待复盘",
    reflected: "已复盘",
  };

  const statusColor: Record<string, string> = {
    pending: "bg-yellow-100 text-yellow-800 dark:bg-yellow-900/30 dark:text-yellow-400",
    partial: "bg-orange-100 text-orange-800 dark:bg-orange-900/30 dark:text-orange-400",
    resolved: "bg-blue-100 text-blue-800 dark:bg-blue-900/30 dark:text-blue-400",
    reflected: "bg-green-100 text-green-800 dark:bg-green-900/30 dark:text-green-400",
  };

  const filtered = sortByRecency(
    statusFilter === "all"
      ? data.decisions
      : data.decisions.filter((d) => d.status === statusFilter),
    (d) => d.decided_at,
    { tieBreak: "reverse-index" },
  );

  const awaitingCount = data.stats.awaiting_reflection ?? 0;

  return (
    <div className="space-y-4">
      <StatsCards stats={data.stats} />
      {[curateMutation.error, reflectMutation.error].map((error, index) => error ? <p key={index} className="text-sm text-destructive" role="alert">复盘失败：{error.message}</p> : null)}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap gap-1.5">
          {Object.entries(statusLabels).map(([key, label]) => (
            <Button key={key} size="sm" variant={statusFilter === key ? "default" : "outline"}
              aria-pressed={statusFilter === key} onClick={() => setStatusFilter(key)}>
              {label} {key === "all" ? data.decisions.length : data.decisions.filter(d => d.status === key).length}
            </Button>
          ))}
        </div>
        {awaitingCount > 0 && (
          <Button
            size="sm"
            variant="outline"
            className="h-7 gap-1.5 text-xs"
            disabled={curateMutation.isPending}
            onClick={() => curateMutation.mutate()}
          >
            <Sparkles className="h-3.5 w-3.5" />
            {curateMutation.isPending ? "复盘中…" : `一键复盘 (${awaitingCount})`}
          </Button>
        )}
      </div>

      <div className="space-y-2">
        {filtered.map((d: DecisionEntry) => (
          <div key={d.id} className="rounded-lg border p-3 transition-colors hover:bg-muted/30">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                {d.side === "buy" ? (
                  <div className="flex h-6 w-6 items-center justify-center rounded-full bg-muted trade-buy">
                    <TrendingUp className="h-3.5 w-3.5 " aria-label="买入" />
                  </div>
                ) : (
                  <div className="flex h-6 w-6 items-center justify-center rounded-full bg-muted trade-sell">
                    <TrendingDown className="h-3.5 w-3.5 " aria-label="卖出" />
                  </div>
                )}
                <span className="font-mono text-sm font-semibold">{d.symbol}</span>
                <NewBadge createdAt={d.decided_at} />
                <span className="text-xs text-muted-foreground">
                  {d.quantity} 股 · ¥{d.price}
                </span>
              </div>
              <div className="flex items-center gap-2">
                {d.outcome_pnl_pct != null && (
                  <span className={cn(
                    "text-sm font-semibold tabular-nums",
                    getPnlClassName(d.outcome_pnl_pct),
                  )}>
                    {positivePrefix(d.outcome_pnl_pct)}{d.outcome_pnl_pct}%
                  </span>
                )}
                <Badge variant="secondary" className={cn("text-[11px]", statusColor[d.status] || "")}>
                  {statusLabels[d.status] ?? d.status}
                </Badge>
                {d.status === "resolved" && (
                  <Button
                    size="sm"
                    variant="ghost"
                    className="h-6 px-2 text-[11px]"
                    disabled={reflectingId === d.id || reflectMutation.isPending}
                    onClick={() => {
                      setReflectingId(d.id);
                      reflectMutation.mutate({ id: d.id });
                    }}
                  >
                    {reflectingId === d.id ? "生成中…" : "复盘"}
                  </Button>
                )}
              </div>
            </div>

            {d.reasoning && (
              <p className="mt-2 text-xs leading-relaxed text-muted-foreground">{d.reasoning}</p>
            )}
            {d.resolved_quantity > 0 && d.outcome_price != null && (
              <p className="mt-1.5 text-xs tabular-nums text-muted-foreground">
                已结算 {d.resolved_quantity}/{d.quantity} 股 · 加权卖出 ¥{d.outcome_price}
                {d.outcome_net_pnl != null && (
                  <span> · 净盈亏 ¥{d.outcome_net_pnl}</span>
                )}
              </p>
            )}
            {d.reconciliation_status === "unmatched" && (
              <p className="mt-1.5 rounded bg-orange-50 px-2 py-1 text-xs text-orange-700 dark:bg-orange-950 dark:text-orange-300">
                待核对：暂未匹配到对应的成交记录，实际盈亏待确认。
              </p>
            )}
            {d.reflection && (
              <p className="mt-1.5 rounded bg-blue-50 px-2 py-1 text-xs leading-relaxed text-blue-700 dark:bg-blue-950 dark:text-blue-300">
                复盘：{d.reflection}
              </p>
            )}

            <div className="mt-2 flex items-center gap-3 text-[11px] text-muted-foreground">
              <span>{d.decided_at?.slice(0, 10)}</span>
              {d.holding_days != null && <span>持有 {d.holding_days} 天</span>}
              <span className="rounded bg-muted px-1.5 py-0.5">{accountKindLabel(d.account)}</span>
            </div>
          </div>
        ))}
        {filtered.length === 0 && (
          <p className="py-8 text-center text-sm text-muted-foreground">
            {data.decisions.length === 0 ? "暂无交易决策记录" : "无匹配决策"}
          </p>
        )}
      </div>
    </div>
  );
}

function InstrumentsList() {
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["instruments"],
    queryFn: fetchInstruments,
  });
  const [selected, setSelected] = useState<string | null>(null);
  const { data: page, isLoading: pageLoading, error: pageError, refetch: refetchPage } = useQuery({
    queryKey: ["instrument", selected],
    queryFn: () => fetchInstrumentPage(selected!),
    enabled: !!selected,
  });

  if (isLoading) return <Skeleton className="h-40 w-full" />;

  if (error) return <QueryNotice title="无法加载个股档案" error={error} retry={() => void refetch()} />;
  if (!data?.instruments.length) {
    return (
      <EmptyState icon={FileText} title="还没有个股档案" description="交易已追踪的标的后，可以在这里查看相关记录。" />
    );
  }

  const orderedInstruments = sortByRecency(
    data.instruments,
    (sym) => data.created_at?.[sym],
    { tieBreak: (a, b) => a.localeCompare(b) },
  );

  return (
    <div className="space-y-4">
      <p className="text-xs text-muted-foreground">{data.instruments.length} 个标的 · 按建档时间倒序</p>
      <div className="flex flex-wrap gap-2">
        {orderedInstruments.map((sym) => (
          <div key={sym} className="flex items-center gap-1.5">
            <Button
              size="sm"
              aria-pressed={selected === sym}
              variant={selected === sym ? "default" : "outline"}
              className="cursor-pointer font-mono transition-colors"
              title={data.created_at?.[sym] ? `建档于 ${data.created_at[sym].slice(0, 10)}` : undefined}
              onClick={() => setSelected(sym === selected ? null : sym)}
            >
              {sym}
            </Button>
            <NewBadge createdAt={data.created_at?.[sym]} />
          </div>
        ))}
      </div>
      {selected && (
        <Card className="border-primary/20">
          <CardHeader className="pb-2">
            <CardTitle className="flex items-center gap-2 font-mono text-sm">
              <FileText className="h-3.5 w-3.5" />
              {selected}
            </CardTitle>
          </CardHeader>
          <CardContent>
            {pageLoading ? (
              <Skeleton className="h-20 w-full" />
            ) : pageError ? <QueryNotice title="无法读取档案" error={pageError} retry={() => void refetchPage()} /> : page ? (
              <pre className="max-h-96 overflow-auto whitespace-pre-wrap rounded-md bg-muted/50 p-3 text-xs leading-relaxed">
                {page.content}
              </pre>
            ) : null}
          </CardContent>
        </Card>
      )}
    </div>
  );
}

export function MemoryPage() {
  return (
    <div className="workspace-page memory-page">
      <div className="page-container">
        <PageHeading title="记忆" icon={Brain} />

        <Tabs defaultValue="knowledge">
          <TabsList className="module-tabs">
            <TabsTrigger value="knowledge" className="gap-1.5">
              <Database className="h-3.5 w-3.5" />
              知识库
            </TabsTrigger>
            <TabsTrigger value="user" className="gap-1.5">
              <Target className="h-3.5 w-3.5" />
              用户画像
            </TabsTrigger>
            <TabsTrigger value="decisions" className="gap-1.5">
              <Clock className="h-3.5 w-3.5" />
              决策日志
            </TabsTrigger>
            <TabsTrigger value="instruments" className="gap-1.5">
              <FileText className="h-3.5 w-3.5" />
              个股档案
            </TabsTrigger>
          </TabsList>

          <TabsContent value="knowledge" className="mt-4">
            <Card className="memory-surface">
              <CardHeader className="pb-3">
                <CardTitle className="text-base">研究知识</CardTitle>
                <CardDescription>经验规律、系统约束与验证过的教训</CardDescription>
              </CardHeader>
              <CardContent>
                <MemoryEntries target="memory" />
              </CardContent>
            </Card>
          </TabsContent>

          <TabsContent value="user" className="mt-4">
            <Card className="memory-surface">
              <CardHeader className="pb-3">
                <CardTitle className="text-base">交易偏好</CardTitle>
                <CardDescription>交易风格、风险偏好与板块偏好</CardDescription>
              </CardHeader>
              <CardContent>
                <MemoryEntries target="user" />
              </CardContent>
            </Card>
          </TabsContent>

          <TabsContent value="decisions" className="mt-4">
            <Card className="memory-surface">
              <CardHeader className="pb-3">
                <CardTitle className="text-base">决策与复盘</CardTitle>
                <CardDescription>
                  交易决策全生命周期追踪：待结算 → 待复盘 → 已复盘
                </CardDescription>
              </CardHeader>
              <CardContent>
                <DecisionList />
              </CardContent>
            </Card>
          </TabsContent>

          <TabsContent value="instruments" className="mt-4">
            <Card className="memory-surface">
              <CardHeader className="pb-3">
                <CardTitle className="text-base">个股研究档案</CardTitle>
                <CardDescription>关注理由、关键价位、交易历史与笔记</CardDescription>
              </CardHeader>
              <CardContent>
                <InstrumentsList />
              </CardContent>
            </Card>
          </TabsContent>
        </Tabs>
      </div>
    </div>
  );
}
