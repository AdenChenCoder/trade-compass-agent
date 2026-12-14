import { motion } from "motion/react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Check,
  ChevronRight,
  ClipboardList,
  Copy,
  FileSearch,
  MessageSquareText,
  Search,
  X,
} from "lucide-react";
import { toast } from "sonner";
import { PageHeading } from "@/components/layout/PageHeading";
import { EmptyState, QueryNotice } from "@/components/layout/WorkspaceState";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { MarkdownRenderer } from "@/components/ui/MarkdownRenderer";
import { Skeleton } from "@/components/ui/skeleton";
import { sortByRecency } from "@/lib/recency";
import { fetchAudit, fetchAuditEvent } from "@/lib/workbench-api";

const AUDIT_EVENT_LABELS: Record<string, string> = {
  agent_turn: "对话执行",
  recommendation: "研究建议",
  trading_signal: "交易信号",
  decision: "交易决策",
  review: "规则复查",
  unknown: "未分类",
};

function formatTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function stripInlineMarkdown(line: string): string {
  return line
    .replace(/^#{1,6}\s+/, "")
    .replace(/^[-*+]\s+/, "")
    .replace(/^\d+\.\s+/, "")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .trim();
}

export function summarizeAuditText(raw: string, fallbackId: string): {
  headline: string;
  preview: string;
  body: string;
  hasRichBody: boolean;
} {
  const trimmed = (raw ?? "").trim();
  if (!trimmed) {
    return { headline: fallbackId, preview: "", body: "", hasRichBody: false };
  }
  const hasRichBody = /\n|^#{1,6}\s|^[-*+]\s|\*\*[^*]+\*\*/m.test(trimmed);
  const lines = trimmed
    .split(/\r?\n/)
    .map(stripInlineMarkdown)
    .filter(Boolean);
  if (lines.length === 0) {
    return { headline: fallbackId, preview: "", body: trimmed, hasRichBody: false };
  }
  const headline = lines[0];
  const preview = lines.slice(1).join(" · ");
  const strippedLeadingHeading = trimmed.replace(/^#\s+[^\r\n]+(?:\r?\n)+/, "").trim();
  const body = strippedLeadingHeading || trimmed;
  return { headline, preview, body, hasRichBody };
}

function extractUserPrompt(payload: Record<string, unknown> | undefined): string | null {
  const msg = payload?.user_message;
  return typeof msg === "string" && msg.trim() ? msg.trim() : null;
}

function extractSymbols(payload: Record<string, unknown> | undefined): string[] {
  if (!payload) return [];
  if (typeof payload.symbol === "string" && payload.symbol.trim()) {
    return [payload.symbol.trim()];
  }
  if (Array.isArray(payload.symbols)) {
    return payload.symbols.filter((item): item is string => typeof item === "string" && Boolean(item.trim()));
  }
  return [];
}

export function AuditPage() {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [typeFilter, setTypeFilter] = useState<string>("all");
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const detailRef = useRef<HTMLElement>(null);
  const libraryRef = useRef<HTMLElement>(null);
  const auditQuery = useQuery({ queryKey: ["audit"], queryFn: () => fetchAudit(100) });
  const detailQuery = useQuery({
    queryKey: ["audit", selectedId],
    queryFn: () => fetchAuditEvent(selectedId!),
    enabled: Boolean(selectedId),
  });

  const records = useMemo(
    () => sortByRecency(auditQuery.data ?? [], (event) => event.timestamp),
    [auditQuery.data],
  );

  const eventTypeOptions = useMemo(() => {
    const counts = new Map<string, number>();
    for (const record of records) {
      counts.set(record.event_type, (counts.get(record.event_type) ?? 0) + 1);
    }
    return Array.from(counts.entries()).map(([type, count]) => ({
      type,
      label: AUDIT_EVENT_LABELS[type] ?? type,
      count,
    }));
  }, [records]);

  const term = search.trim().toLowerCase();
  const filtered = useMemo(
    () =>
      records.filter((event) => {
        if (typeFilter !== "all" && event.event_type !== typeFilter) return false;
        if (!term) return true;
        const prompt = extractUserPrompt(event.payload) ?? "";
        return `${event.id} ${event.event_type} ${AUDIT_EVENT_LABELS[event.event_type] ?? ""} ${event.summary} ${prompt}`
          .toLowerCase()
          .includes(term);
      }),
    [records, term, typeFilter],
  );

  const detail = detailQuery.data ?? records.find((event) => event.id === selectedId);
  const detailSummary = detail ? summarizeAuditText(detail.summary, detail.id) : null;
  const detailPrompt = detail ? extractUserPrompt(detail.payload) : null;
  const detailSymbols = detail ? extractSymbols(detail.payload) : [];

  useEffect(() => {
    if (selectedId && window.innerWidth < 1024) {
      detailRef.current?.focus({ preventScroll: true });
      detailRef.current?.scrollIntoView({ block: "start" });
    }
  }, [selectedId, detailQuery.isPending]);

  async function copyPayload(id: string, payload: Record<string, unknown>) {
    try {
      await navigator.clipboard.writeText(JSON.stringify(payload, null, 2));
      setCopiedId(id);
      setTimeout(() => setCopiedId((current) => (current === id ? null : current)), 1800);
    } catch {
      toast.error("复制失败，请手动选择文本复制");
    }
  }

  return (
    <div className="workspace-page audit-page">
      <div className="page-container">
        <PageHeading
          title="审计回放"
          icon={FileSearch}
          description="按发生时间由近及远回放对话执行、交易信号与规则复查的留痕记录。"
        />
        <div className="collection-workspace audit-workspace">
          <section ref={libraryRef} tabIndex={-1} className="collection-library" aria-label="审计事件">
            <div className="collection-toolbar">
              <div>
                <h2>
                  <ClipboardList size={16} aria-hidden="true" />
                  事件记录
                </h2>
                <p>按时间倒序排列（近 → 远），最多展示最近 100 条</p>
              </div>
              <label className="workspace-search">
                <Search size={15} aria-hidden="true" />
                <Input
                  aria-label="搜索审计记录"
                  placeholder="搜索摘要、提问、类型或记录 ID"
                  value={search}
                  onChange={(event) => setSearch(event.target.value)}
                />
              </label>
              {eventTypeOptions.length > 1 ? (
                <div className="collection-filter-pills" role="group" aria-label="事件类型筛选">
                  <button
                    type="button"
                    className="collection-filter-pill"
                    aria-pressed={typeFilter === "all"}
                    onClick={() => setTypeFilter("all")}
                  >
                    <span>全部</span>
                    <span className="collection-filter-count">{records.length}</span>
                  </button>
                  {eventTypeOptions.map((option) => (
                    <button
                      key={option.type}
                      type="button"
                      className="collection-filter-pill"
                      aria-pressed={typeFilter === option.type}
                      onClick={() => setTypeFilter(option.type)}
                    >
                      <span>{option.label}</span>
                      <span className="collection-filter-count">{option.count}</span>
                    </button>
                  ))}
                </div>
              ) : null}
            </div>
            {auditQuery.isPending ? (
              <div className="collection-loading">
                <Skeleton className="h-16" />
                <Skeleton className="h-16" />
                <Skeleton className="h-16" />
              </div>
            ) : auditQuery.error ? (
              <QueryNotice title="无法加载审计记录" error={auditQuery.error} retry={() => void auditQuery.refetch()} />
            ) : !records.length ? (
              <EmptyState icon={ClipboardList} title="还没有审计记录" description="推荐与决策产生的记录会展示在这里，可逐条回看。" />
            ) : !filtered.length ? (
              <EmptyState
                icon={Search}
                title="没有匹配的记录"
                description="搜索范围为当前加载的最近记录。"
                action={
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => {
                      setSearch("");
                      setTypeFilter("all");
                    }}
                  >
                    清除搜索
                  </Button>
                }
              />
            ) : (
              <ul className="audit-event-list">
                {filtered.map((event) => {
                  const selected = selectedId === event.id;
                  const parsed = summarizeAuditText(event.summary, event.id);
                  const symbols = extractSymbols(event.payload);
                  return (
                    <li key={event.id} data-selected={selected}>
                      <button
                        type="button"
                        className="audit-event-open"
                        aria-controls="audit-detail"
                        aria-pressed={selected}
                        onClick={() => setSelectedId(event.id)}
                      >
                        <span className="audit-row-top">
                          <Badge variant="secondary" className="audit-type-badge" data-type={event.event_type}>
                            {AUDIT_EVENT_LABELS[event.event_type] ?? event.event_type}
                          </Badge>
                          {symbols.slice(0, 3).map((sym) => (
                            <span key={sym} className="audit-symbol-chip">
                              {sym}
                            </span>
                          ))}
                          <span className="audit-short-id">#{event.id.slice(0, 8)}</span>
                          <time className="audit-row-timestamp" dateTime={event.timestamp}>
                            {formatTime(event.timestamp)}
                          </time>
                          <ChevronRight size={15} className="audit-row-chevron" aria-hidden="true" />
                        </span>
                        <strong className="audit-row-headline">{parsed.headline}</strong>
                        {parsed.preview ? <span className="audit-row-preview">{parsed.preview}</span> : null}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
            {auditQuery.isSuccess ? (
              <p className="collection-footnote" role="status">
                显示 {filtered.length} / {records.length} 条记录
              </p>
            ) : null}
          </section>

          <section ref={detailRef} tabIndex={-1} id="audit-detail" className="detail-pane audit-detail-pane" aria-label="事件详情">
            <div className="detail-pane-heading">
              <div className="detail-pane-heading-title">
                <FileSearch size={16} aria-hidden="true" />
                <h2>事件详情</h2>
              </div>
              <div className="detail-pane-actions">
                {detail ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="detail-action-btn"
                    onClick={() => void copyPayload(detail.id, detail.payload)}
                  >
                    {copiedId === detail.id ? <Check size={14} /> : <Copy size={14} />}
                    <span>{copiedId === detail.id ? "已复制" : "复制 JSON"}</span>
                  </Button>
                ) : null}
                {selectedId ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="lg:hidden"
                    onClick={() => {
                      libraryRef.current?.focus({ preventScroll: true });
                      libraryRef.current?.scrollIntoView({ block: "start" });
                    }}
                  >
                    返回列表
                  </Button>
                ) : null}
                {selectedId ? (
                  <Button
                    type="button"
                    size="icon"
                    variant="ghost"
                    className="detail-close-btn"
                    aria-label="关闭详情"
                    onClick={() => setSelectedId(null)}
                  >
                    <X size={16} />
                  </Button>
                ) : null}
              </div>
            </div>

            {!selectedId ? (
              <EmptyState icon={FileSearch} title="选择一条记录" description="从左侧列表中选择一条审计事件，查看摘要内容与完整结构化载荷。" />
            ) : detailQuery.isLoading && !detail ? (
              <div className="collection-loading">
                <Skeleton className="h-48" />
              </div>
            ) : detailQuery.error ? (
              <QueryNotice title="无法加载详情" error={detailQuery.error} retry={() => void detailQuery.refetch()} />
            ) : detail && detailSummary ? (
              <motion.div
                key={selectedId}
                initial={{ opacity: 0, y: 6 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.2 }}
                className="detail-pane-body"
              >
                <header className="skill-dossier-hero">
                  <div className="skill-dossier-badges">
                    <Badge variant="secondary">{AUDIT_EVENT_LABELS[detail.event_type] ?? detail.event_type}</Badge>
                    {detailSymbols.map((sym) => (
                      <span key={sym} className="audit-symbol-chip">
                        {sym}
                      </span>
                    ))}
                  </div>
                  <h3 className="detail-title">{detailSummary.hasRichBody ? detailSummary.headline : detail.summary || detail.id}</h3>
                </header>

                <dl className="record-facts audit-record-facts">
                  <div>
                    <dt>发生时间</dt>
                    <dd>{formatTime(detail.timestamp)}</dd>
                  </div>
                  <div>
                    <dt>记录 ID</dt>
                    <dd className="font-mono">{detail.id}</dd>
                  </div>
                  {typeof detail.payload?.session_id === "string" && detail.payload.session_id ? (
                    <div>
                      <dt>关联会话</dt>
                      <dd className="font-mono">{detail.payload.session_id}</dd>
                    </div>
                  ) : null}
                </dl>

                {detailPrompt ? (
                  <section className="audit-prompt-card" aria-label="触发输入">
                    <div className="audit-prompt-head">
                      <MessageSquareText size={14} aria-hidden="true" />
                      <span>触发提问</span>
                    </div>
                    <p>{detailPrompt}</p>
                  </section>
                ) : null}

                {detailSummary.hasRichBody && detailSummary.body ? (
                  <section className="skill-spec-section" aria-label="记录摘要">
                    <div className="skill-spec-header">
                      <h4 className="document-label">事件产出摘要</h4>
                    </div>
                    <div className="skill-document">
                      <MarkdownRenderer components={{ img: ({ alt }) => <span>{alt || "图片"}</span> }}>
                        {detailSummary.body}
                      </MarkdownRenderer>
                    </div>
                  </section>
                ) : null}

                <section className="audit-raw-section" aria-label="原始记录">
                  <div className="skill-spec-header">
                    <h4 className="document-label">原始记录</h4>
                    <span className="skill-spec-meta">JSON Payload</span>
                  </div>
                  <pre className="document-reader audit-payload">{JSON.stringify(detail.payload, null, 2)}</pre>
                </section>
              </motion.div>
            ) : null}
          </section>
        </div>
      </div>
    </div>
  );
}
