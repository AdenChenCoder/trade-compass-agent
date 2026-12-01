import { useId, useLayoutEffect, useRef, useState } from "react";
import { ChevronDown } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { MemoryEntry } from "@/lib/types";

type Review = NonNullable<MemoryEntry["reviews"]>[number];

const outcomes = {
  adopted: "已采纳",
  retained: "保留候选",
  capacity_pending: "待容量整理",
  retired: "已停用",
  merged: "已合并",
  unrecorded: "当时结果无法确认",
};

export const reviewOutcomeLabel = (outcome: Review["outcome"]) => outcomes[outcome];

const formatReviewTime = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
});
const initialHistoryCount = 5;

function ReviewTime({ value }: { value: string }) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? <span>时间未记录</span> : (
    <time dateTime={value}>{formatReviewTime.format(date)}</time>
  );
}

export function MemoryReviewPanel({ reviews }: { reviews: Review[] }) {
  const [latest, ...history] = reviews;
  const historyGroup = useId();
  const summary = useRef<HTMLElement>(null);
  const firstAddedReview = useRef<HTMLElement>(null);
  const [showAll, setShowAll] = useState(false);
  const visibleHistory = showAll ? history : history.slice(0, initialHistoryCount);

  useLayoutEffect(() => {
    const item = firstAddedReview.current;
    if (showAll && summary.current?.closest("details")?.open &&
      item?.closest<HTMLDetailsElement>(".memory-review-history")?.open) {
      item.focus();
    }
  }, [showAll]);

  return (
    <details className="memory-review" onToggle={({ currentTarget, target }) => {
      if (target !== currentTarget || !currentTarget.open) return;
      const viewport = currentTarget.closest(".workspace-page")?.getBoundingClientRect();
      const reason = currentTarget.querySelector(".memory-review-latest .memory-review-reason")?.getBoundingClientRect();
      if (viewport?.height && reason && reason.top + Math.min(reason.height, 50) > viewport.bottom) {
        (currentTarget.closest(".memory-entry") ?? currentTarget).scrollIntoView({ block: "start" });
      }
    }} onKeyDown={(event) => {
      if (event.key !== "Escape" || !event.currentTarget.open) return;
      event.stopPropagation();
      event.currentTarget.open = false;
      summary.current?.focus();
    }}>
      <summary ref={summary} className="memory-review-toggle">
        评估记录 <ChevronDown size={14} aria-hidden="true" />
      </summary>
      <div className="memory-review-panel">
        <div className="memory-review-latest">
          <p className="memory-review-caption">最近一次评估</p>
          <div className="memory-review-meta">
            <strong>{reviewOutcomeLabel(latest.outcome)}</strong>
            <ReviewTime value={latest.reviewed_at} />
          </div>
          <p className="memory-review-reason">{latest.reason}</p>
        </div>
        {history.length > 0 && <details className="memory-review-history">
          <summary className="memory-review-history-toggle">
            更早的评估 <span>{history.length} 条</span><ChevronDown size={14} aria-hidden="true" />
          </summary>
          <ol className="memory-review-list">
            {visibleHistory.map((review, index) => (
              <li key={review.version}>
                <details name={historyGroup} className="memory-review-item">
                  <summary className="memory-review-meta" ref={index === initialHistoryCount ? firstAddedReview : undefined}>
                    <ReviewTime value={review.reviewed_at} />
                    <span>{reviewOutcomeLabel(review.outcome)}</span>
                    <ChevronDown size={14} aria-hidden="true" />
                  </summary>
                  <p className="memory-review-reason">{review.reason}</p>
                </details>
              </li>
            ))}
          </ol>
          {!showAll && history.length > initialHistoryCount && (
            <Button variant="ghost" size="sm" className="memory-review-more" onClick={() => setShowAll(true)}>
              显示其余 {history.length - initialHistoryCount} 条
            </Button>
          )}
        </details>}
      </div>
    </details>
  );
}
