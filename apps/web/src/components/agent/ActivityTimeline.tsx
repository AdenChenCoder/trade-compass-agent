import { Check, ChevronRight, CircleAlert, Loader2 } from "lucide-react";

import { cn } from "@/lib/utils";
import type { ActivityEntry, TurnActivity } from "@/lib/types";

const statusLabels: Record<ActivityEntry["status"], string> = {
  running: "进行中",
  ok: "已完成",
  error: "失败",
  partial: "部分完成",
  stopped: "已停止",
  unknown: "结果待确认",
};

function ActivityItem({ entry }: { entry: ActivityEntry }) {
  const needsAttention = entry.status === "error" || entry.status === "unknown" || entry.status === "partial";
  const Icon = entry.status === "running" ? Loader2 : needsAttention || entry.status === "stopped" ? CircleAlert : Check;
  const itemClass = "grid grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-2 py-1";
  const row = (
    <>
      <Icon
        aria-hidden="true"
        className={cn("mt-0.5 h-3.5 w-3.5", entry.status === "running" ? "text-primary motion-safe:animate-spin" : "text-muted-foreground")}
      />
      <span className="flex min-w-0 items-start gap-1 [overflow-wrap:anywhere]">
        {entry.label}
        {entry.result_summary ? <ChevronRight aria-hidden="true" className="mt-1 h-3 w-3 shrink-0 text-muted-foreground group-open/result:rotate-90" /> : null}
      </span>
      <span className={cn("whitespace-nowrap text-xs leading-5 text-muted-foreground", (needsAttention || entry.status === "running") && "font-medium text-foreground")}>
        {statusLabels[entry.status]}
        {entry.duration_ms != null && entry.duration_ms >= 1000 ? (
          <span className="ml-2 hidden tabular-nums sm:inline">{(entry.duration_ms / 1000).toFixed(1)} 秒</span>
        ) : null}
      </span>
    </>
  );
  return entry.result_summary ? (
    <li>
      <details className="group/result">
        <summary className={cn(itemClass, "cursor-pointer list-none rounded px-1 -mx-1 hover:bg-muted/50 focus-visible:outline focus-visible:outline-ring [&::-webkit-details-marker]:hidden")}>
          {row}
        </summary>
        <p className="ml-5 py-1 text-xs leading-5 text-muted-foreground [overflow-wrap:anywhere]">{entry.result_summary}</p>
      </details>
    </li>
  ) : <li className={itemClass}>{row}</li>;
}

export function ActivityPhase({ label }: { label: string }) {
  return (
    <div role="status" className="flex items-center gap-2 py-1 text-sm text-muted-foreground">
      <Loader2 aria-hidden="true" className="h-3.5 w-3.5 motion-safe:animate-spin" />
      {label}…
    </div>
  );
}

export function ActivityTimeline({
  activity,
  running = false,
}: {
  activity?: TurnActivity | null;
  running?: boolean;
}) {
  const entries = activity?.entries ?? [];
  const active = entries.filter(entry => entry.status === "running");
  const pendingLabel = running && (activity?.phase ?? (active.length === 0 ? "正在处理" : null));
  const outcomeLabel = activity?.outcome === "partial"
    ? (activity.data_insufficient ? "数据不足" : "本轮仅完成部分内容")
    : null;
  if (!entries.length && !pendingLabel && !outcomeLabel) return null;

  const groups: ActivityEntry[][] = [];
  for (const entry of entries) {
    const last = groups[groups.length - 1];
    if (entry.status === "ok" && last?.[0]?.status === "ok") last.push(entry);
    else groups.push([entry]);
  }

  return (
    <div className="my-2 w-full max-w-lg pl-1 text-sm" role="group" aria-label="本轮进展">
      {running && !pendingLabel && active.length ? <span role="status" className="sr-only">
        {active.length === 1 ? `${active[0].label}，进行中` : `${active.length} 项正在进行`}
      </span> : null}
      {groups.map(group => {
        const foldedCount = group[0].status === "ok" ? (running ? Math.max(0, group.length - 2) : group.length) : 0;
        const fold = foldedCount >= (running ? 2 : 1);
        const visible = fold ? group.slice(foldedCount) : group;
        return (
          <div key={group[0].id}>
            {fold ? <details className="group">
              <summary className="-ml-1 flex min-h-10 w-fit cursor-pointer list-none items-center gap-1.5 rounded-md px-1 text-muted-foreground hover:bg-muted/50 hover:text-foreground focus-visible:outline focus-visible:outline-ring sm:min-h-8 [&::-webkit-details-marker]:hidden">
                <ChevronRight aria-hidden="true" className="h-3.5 w-3.5 motion-safe:transition-transform group-open:rotate-90" />
                <span>已完成 {foldedCount} 项</span>
              </summary>
              <ul className="pl-5">{group.slice(0, foldedCount).map(entry => <ActivityItem key={entry.id} entry={entry} />)}</ul>
            </details> : null}
            {visible.length ? <ul>{visible.map(entry => <ActivityItem key={entry.id} entry={entry} />)}</ul> : null}
          </div>
        );
      })}
      {pendingLabel ? <ActivityPhase label={pendingLabel} /> : null}
      {outcomeLabel ? <p className="py-1 text-xs font-medium">{outcomeLabel}</p> : null}
    </div>
  );
}
