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
  const row = (
    <>
      <span className="activity-node" data-status={entry.status} aria-hidden="true">
        <Icon className={cn("h-3 w-3", entry.status === "running" && "motion-safe:animate-spin")} />
      </span>
      <span className="activity-label">
        <span>{entry.label}</span>
        {entry.result_summary ? (
          <ChevronRight aria-hidden="true" className="activity-result-chevron h-3 w-3 shrink-0 group-open/result:rotate-90" />
        ) : null}
      </span>
      <span className="activity-meta" data-attention={needsAttention || entry.status === "running" || undefined}>
        <span className="activity-status-text">{statusLabels[entry.status]}</span>
        {entry.duration_ms != null && entry.duration_ms >= 1000 ? (
          <span className="activity-duration hidden tabular-nums sm:inline">{(entry.duration_ms / 1000).toFixed(1)} 秒</span>
        ) : null}
      </span>
    </>
  );
  return entry.result_summary ? (
    <li className="activity-item">
      <details className="group/result">
        <summary className="activity-row activity-row-interactive focus-visible:outline focus-visible:outline-ring list-none [&::-webkit-details-marker]:hidden">
          {row}
        </summary>
        <p className="activity-result-note">{entry.result_summary}</p>
      </details>
    </li>
  ) : (
    <li className="activity-item">
      <div className="activity-row">{row}</div>
    </li>
  );
}

export function ActivityPhase({ label }: { label: string }) {
  return (
    <div role="status" className="activity-phase">
      <span className="activity-node" data-status="running" aria-hidden="true">
        <Loader2 className="h-3 w-3 motion-safe:animate-spin" />
      </span>
      <span>{label}…</span>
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
    <div className="activity-timeline my-2.5 w-full max-w-xl text-sm" role="group" aria-label="本轮进展">
      {running && !pendingLabel && active.length ? <span role="status" className="sr-only">
        {active.length === 1 ? `${active[0].label}，进行中` : `${active.length} 项正在进行`}
      </span> : null}
      {groups.map(group => {
        const foldedCount = group[0].status === "ok" ? (running ? Math.max(0, group.length - 2) : group.length) : 0;
        const fold = foldedCount >= (running ? 2 : 1);
        const visible = fold ? group.slice(foldedCount) : group;
        return (
          <div key={group[0].id} className="activity-group">
            {fold ? <details className="activity-fold group">
              <summary className="activity-fold-trigger focus-visible:outline focus-visible:outline-ring list-none [&::-webkit-details-marker]:hidden">
                <ChevronRight aria-hidden="true" className="h-3.5 w-3.5 motion-safe:transition-transform group-open:rotate-90" />
                <span>已完成 {foldedCount} 项</span>
              </summary>
              <ul className="activity-timeline-list is-folded">{group.slice(0, foldedCount).map(entry => <ActivityItem key={entry.id} entry={entry} />)}</ul>
            </details> : null}
            {visible.length ? <ul className="activity-timeline-list">{visible.map(entry => <ActivityItem key={entry.id} entry={entry} />)}</ul> : null}
          </div>
        );
      })}
      {pendingLabel ? <ActivityPhase label={pendingLabel} /> : null}
      {outcomeLabel ? <p className="activity-outcome">{outcomeLabel}</p> : null}
    </div>
  );
}
