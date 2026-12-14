import { formatDraftSkill } from "../../../shared/skill-message";
import { motion } from "motion/react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  Check,
  ChevronDown,
  Copy,
  FileCode2,
  FileText,
  Pin,
  PinOff,
  Search,
  Sparkles,
  X,
} from "lucide-react";
import { toast } from "sonner";
import { PageHeading } from "@/components/layout/PageHeading";
import { EmptyState, QueryNotice } from "@/components/layout/WorkspaceState";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NewBadge } from "@/components/ui/new-badge";
import { Skeleton } from "@/components/ui/skeleton";
import { latestTimestampMs, parseTimestampMs } from "@/lib/recency";
import type { Skill } from "@/lib/types";
import { fetchSkillDetail, fetchSkills, pinSkill } from "@/lib/workbench-api";

const states: Record<string, string> = { active: "活跃", stale: "闲置", archived: "已归档" };
const categoryLabels: Record<string, string> = {
  general: "通用",
  analysis: "分析",
  workflow: "流程",
  trading: "交易",
  knowledge: "知识",
  research: "研究",
};
const creatorLabels: Record<string, string> = {
  user: "用户创建",
  agent: "Agent 提炼",
  builtin: "系统内置",
  project: "系统内置",
  background_review: "后台复盘",
  scheduler: "定时任务",
  dreaming: "后台归纳",
};

type SkillFilter = "all" | "pinned" | "builtin" | "learned";

function isBuiltinSkill(skill: Pick<Skill, "created_by">): boolean {
  return !skill.created_by || skill.created_by === "builtin" || skill.created_by === "project";
}

function skillOriginLabel(skill: Pick<Skill, "created_by">): string {
  if (isBuiltinSkill(skill)) return "系统内置";
  return creatorLabels[skill.created_by!] ?? skill.created_by!;
}

export function sortSkillsByPriorityAndRecency(skills: readonly Skill[]): Skill[] {
  return [...skills].sort((first, second) => {
    if (first.pinned !== second.pinned) return first.pinned ? -1 : 1;
    const firstTime = latestTimestampMs(first.last_used_at, first.created_at);
    const secondTime = latestTimestampMs(second.last_used_at, second.created_at);
    if (firstTime !== null && secondTime !== null && firstTime !== secondTime) {
      return secondTime - firstTime;
    }
    if (firstTime !== null && secondTime === null) return -1;
    if (firstTime === null && secondTime !== null) return 1;
    const firstActive = first.state === "active" ? 0 : 1;
    const secondActive = second.state === "active" ? 0 : 1;
    if (firstActive !== secondActive) return firstActive - secondActive;
    if (first.use_count !== second.use_count) return second.use_count - first.use_count;
    return first.name.localeCompare(second.name, "zh-CN");
  });
}

export interface ParsedSkillDocument {
  displayTitle: string | null;
  version: string | null;
  body: string;
  lineCount: number;
}

export function parseSkillDocument(raw: string, skillName?: string): ParsedSkillDocument {
  if (!raw) {
    return { displayTitle: null, version: null, body: "", lineCount: 0 };
  }
  let rest = raw;
  let version: string | null = null;
  const frontmatterMatch = rest.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/);
  if (frontmatterMatch) {
    const yamlBlock = frontmatterMatch[1];
    const versionMatch = yamlBlock.match(/^\s*version:\s*["']?([^"'\r\n]+)["']?\s*$/m);
    if (versionMatch?.[1]?.trim()) {
      version = versionMatch[1].trim();
    }
    rest = rest.slice(frontmatterMatch[0].length);
  }
  const trimmedLeading = rest.replace(/^\s*\r?\n/, "");
  let displayTitle: string | null = null;
  let body = trimmedLeading;
  const h1Match = trimmedLeading.match(/^#\s+([^\r\n]+)\r?\n+/);
  if (h1Match) {
    const heading = h1Match[1].trim();
    if (heading && heading !== skillName) {
      displayTitle = heading;
    }
    body = trimmedLeading.slice(h1Match[0].length).trim();
  } else {
    body = trimmedLeading.trim();
  }
  const lineCount = body ? body.split(/\r?\n/).length : 0;
  return { displayTitle, version, body, lineCount };
}

function formatShortDate(iso: string | null | undefined): string | null {
  const ms = parseTimestampMs(iso);
  if (ms === null) return null;
  return new Date(ms).toLocaleDateString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  });
}

function skillActivitySummary(skill: Pick<Skill, "last_used_at" | "created_at">): string {
  const used = formatShortDate(skill.last_used_at);
  if (used) return `最近使用 ${used}`;
  const created = formatShortDate(skill.created_at);
  if (created) return `创建于 ${created}`;
  return "常驻可用";
}

function SkillMarkdown({ content }: { content: string }) {
  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      components={{
        a({ href, children }) {
          const target = href ?? "";
          const isExternal = /^https?:\/\//i.test(target);
          if (isExternal) {
            return (
              <a href={target} target="_blank" rel="noreferrer">
                {children}
              </a>
            );
          }
          return (
            <span className="skill-ref-chip" title={target ? `包内参考路径：${target}` : undefined}>
              <span>{children}</span>
              {target && target !== String(children) ? <code>{target}</code> : null}
            </span>
          );
        },
        table({ children }) {
          return (
            <div className="skill-table-wrap">
              <table>{children}</table>
            </div>
          );
        },
      }}
    >
      {content}
    </ReactMarkdown>
  );
}

export function SkillsPage() {
  const queryClient = useQueryClient();
  const [selectedSkill, setSelectedSkill] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<SkillFilter>("all");
  const [copiedCommand, setCopiedCommand] = useState<string | null>(null);
  const [copiedSource, setCopiedSource] = useState<string | null>(null);
  const detailRef = useRef<HTMLElement>(null);
  const libraryRef = useRef<HTMLElement>(null);
  const skillsQuery = useQuery({ queryKey: ["skills"], queryFn: () => fetchSkills(true) });
  const detailQuery = useQuery({
    queryKey: ["skill-detail", selectedSkill],
    queryFn: () => fetchSkillDetail(selectedSkill!),
    enabled: !!selectedSkill,
  });
  const pinMutation = useMutation({
    mutationFn: ({ name, pinned }: { name: string; pinned: boolean }) => pinSkill(name, pinned),
    onSuccess: () => {
      toast.success("已更新固定状态");
      void queryClient.invalidateQueries({ queryKey: ["skills"] });
      if (selectedSkill) {
        void queryClient.invalidateQueries({ queryKey: ["skill-detail", selectedSkill] });
      }
    },
    onError: (error: unknown) => toast.error(error instanceof Error ? error.message : "操作失败"),
  });

  const orderedSkills = useMemo(
    () => sortSkillsByPriorityAndRecency(skillsQuery.data?.skills ?? []),
    [skillsQuery.data?.skills],
  );
  const counts = useMemo(
    () => ({
      all: orderedSkills.length,
      pinned: orderedSkills.filter((skill) => skill.pinned).length,
      builtin: orderedSkills.filter((skill) => isBuiltinSkill(skill)).length,
      learned: orderedSkills.filter((skill) => !isBuiltinSkill(skill)).length,
    }),
    [orderedSkills],
  );

  const term = search.trim().toLowerCase();
  const filtered = useMemo(
    () =>
      orderedSkills.filter((skill) => {
        if (filter === "pinned" && !skill.pinned) return false;
        if (filter === "builtin" && !isBuiltinSkill(skill)) return false;
        if (filter === "learned" && isBuiltinSkill(skill)) return false;
        if (!term) return true;
        return `${skill.name} ${skill.description ?? ""} ${skill.category} ${categoryLabels[skill.category] ?? ""} ${skillOriginLabel(skill)}`
          .toLowerCase()
          .includes(term);
      }),
    [filter, orderedSkills, term],
  );

  const selectedSummary = orderedSkills.find((skill) => skill.name === selectedSkill);
  const detail = detailQuery.data
    ? {
        ...detailQuery.data,
        pinned: selectedSummary?.pinned ?? detailQuery.data.pinned,
      }
    : undefined;
  const parsedDoc = useMemo(
    () => parseSkillDocument(detail?.content ?? "", detail?.name),
    [detail?.content, detail?.name],
  );

  useEffect(() => {
    if (selectedSkill && window.innerWidth < 1024) {
      detailRef.current?.focus({ preventScroll: true });
      detailRef.current?.scrollIntoView({ block: "start" });
    }
  }, [selectedSkill, detailQuery.isPending]);

  async function copyText(text: string, kind: "command" | "source", key: string) {
    try {
      await navigator.clipboard.writeText(text);
      if (kind === "command") {
        setCopiedCommand(key);
        setTimeout(() => setCopiedCommand((current) => (current === key ? null : current)), 1800);
      } else {
        setCopiedSource(key);
        setTimeout(() => setCopiedSource((current) => (current === key ? null : current)), 1800);
      }
    } catch {
      toast.error("复制失败，请手动选择文本复制");
    }
  }

  const filterOptions: Array<{ key: SkillFilter; label: string; count: number }> = [
    { key: "all", label: "全部", count: counts.all },
    { key: "pinned", label: "已固定", count: counts.pinned },
    { key: "builtin", label: "内置", count: counts.builtin },
    { key: "learned", label: "提炼与自建", count: counts.learned },
  ];

  return (
    <div className="workspace-page skills-page">
      <div className="page-container">
        <PageHeading
          title="技能"
          icon={Sparkles}
          description="封装可复用的研究流程、盘中纪律与核验规范；可在对话中通过 /skill 直接调用。"
        />
        <div className="collection-workspace skills-workspace">
          <section ref={libraryRef} tabIndex={-1} className="collection-library" aria-label="技能列表">
            <div className="collection-toolbar">
              <div className="collection-toolbar-head">
                <div>
                  <h2>
                    <Sparkles size={16} aria-hidden="true" />
                    交易技能库
                  </h2>
                  <p>
                    {skillsQuery.isSuccess
                      ? `共 ${orderedSkills.length} 项 · 已固定优先，按最近使用与创建时间倒序`
                      : "技能目录"}
                  </p>
                </div>
              </div>
              <label className="workspace-search">
                <Search size={15} aria-hidden="true" />
                <Input
                  aria-label="搜索技能"
                  placeholder="搜索名称、类别、来源或内容说明"
                  value={search}
                  onChange={(event) => setSearch(event.target.value)}
                />
              </label>
              {orderedSkills.length > 0 ? (
                <div className="collection-filter-pills" role="group" aria-label="技能筛选">
                  {filterOptions.map((option) => (
                    <button
                      key={option.key}
                      type="button"
                      className="collection-filter-pill"
                      aria-pressed={filter === option.key}
                      onClick={() => setFilter(option.key)}
                    >
                      <span>{option.label}</span>
                      <span className="collection-filter-count">{option.count}</span>
                    </button>
                  ))}
                </div>
              ) : null}
            </div>
            {skillsQuery.isPending ? (
              <div className="collection-loading">
                <Skeleton className="h-20" />
                <Skeleton className="h-20" />
                <Skeleton className="h-20" />
              </div>
            ) : skillsQuery.error ? (
              <QueryNotice title="无法加载技能" error={skillsQuery.error} retry={() => void skillsQuery.refetch()} />
            ) : !orderedSkills.length ? (
              <EmptyState icon={Sparkles} title="还没有交易技能" description="研究中积累的技能会出现在这里。" />
            ) : !filtered.length ? (
              <EmptyState
                icon={Search}
                title="没有匹配的技能"
                description="试试其他关键词，或重置当前筛选条件。"
                action={
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      setSearch("");
                      setFilter("all");
                    }}
                  >
                    {term ? "清除搜索" : "显示全部技能"}
                  </Button>
                }
              />
            ) : (
              <ul className="skill-library-list">
                {filtered.map((skill) => {
                  const selected = selectedSkill === skill.name;
                  return (
                    <li key={skill.name} data-selected={selected} data-pinned={skill.pinned || undefined}>
                      <button
                        type="button"
                        className="skill-open"
                        aria-controls="skill-detail"
                        aria-pressed={selected}
                        onClick={() => setSelectedSkill(skill.name)}
                      >
                        <span className="skill-row-title">
                          <span className="skill-row-glyph" data-pinned={skill.pinned || undefined} aria-hidden="true">
                            {skill.pinned ? <Pin size={13} /> : <FileText size={14} />}
                          </span>
                          <strong>{skill.name}</strong>
                          <NewBadge createdAt={skill.created_at} />
                          {skill.state !== "active" ? (
                            <span className="skill-state-chip" data-state={skill.state}>
                              {states[skill.state] ?? skill.state}
                            </span>
                          ) : null}
                        </span>
                        <span className="skill-row-description">{skill.description || "暂无说明"}</span>
                        <span className="skill-row-meta">
                          <Badge variant="secondary" className="skill-category-badge">
                            {categoryLabels[skill.category] ?? skill.category}
                          </Badge>
                          <span className="skill-meta-origin">{skillOriginLabel(skill)}</span>
                          <span className="skill-meta-dot" aria-hidden="true" />
                          <span>调用 {skill.use_count} 次</span>
                          <span className="skill-meta-dot" aria-hidden="true" />
                          <span>{skillActivitySummary(skill)}</span>
                        </span>
                      </button>
                      <Button
                        type="button"
                        size="icon"
                        variant="ghost"
                        className="skill-pin"
                        data-pinned={skill.pinned || undefined}
                        disabled={pinMutation.isPending}
                        title={skill.pinned ? "取消固定" : "固定到列表顶部"}
                        aria-label={`${skill.pinned ? "取消固定" : "固定"} ${skill.name}`}
                        onClick={() => pinMutation.mutate({ name: skill.name, pinned: !skill.pinned })}
                      >
                        {skill.pinned ? <PinOff size={14} /> : <Pin size={14} />}
                      </Button>
                    </li>
                  );
                })}
              </ul>
            )}
            {(term || filter !== "all") && skillsQuery.isSuccess ? (
              <p className="collection-footnote" role="status">
                显示 {filtered.length} / {orderedSkills.length} 个技能
              </p>
            ) : null}
          </section>

          <section tabIndex={-1} id="skill-detail" ref={detailRef} className="detail-pane skill-detail-pane" aria-label="技能详情">
            <div className="detail-pane-heading">
              <div className="detail-pane-heading-title">
                <FileText size={16} aria-hidden="true" />
                <h2>技能详情</h2>
              </div>
              <div className="detail-pane-actions">
                {detail ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="detail-action-btn"
                    disabled={pinMutation.isPending}
                    aria-label={detail.pinned ? "在详情中取消固定" : "在详情中固定"}
                    onClick={() => pinMutation.mutate({ name: detail.name, pinned: !detail.pinned })}
                  >
                    {detail.pinned ? <PinOff size={14} /> : <Pin size={14} />}
                    <span>{detail.pinned ? "已固定" : "固定"}</span>
                  </Button>
                ) : null}
                {selectedSkill ? (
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
                {selectedSkill ? (
                  <Button
                    type="button"
                    size="icon"
                    variant="ghost"
                    className="detail-close-btn"
                    aria-label="关闭详情"
                    onClick={() => setSelectedSkill(null)}
                  >
                    <X size={16} />
                  </Button>
                ) : null}
              </div>
            </div>

            {!selectedSkill ? (
              <EmptyState icon={FileText} title="选择一个技能" description="从左侧列表中选择技能，查看完整执行规范、调用指令与原始定义。" />
            ) : detailQuery.isPending ? (
              <div className="collection-loading">
                <Skeleton className="h-8 w-2/3" />
                <Skeleton className="h-16" />
                <Skeleton className="h-64" />
              </div>
            ) : detailQuery.error ? (
              <QueryNotice title="无法读取技能" error={detailQuery.error} retry={() => void detailQuery.refetch()} />
            ) : detail ? (
              <motion.div
                key={selectedSkill}
                initial={{ opacity: 0, y: 6 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.2 }}
                className="detail-pane-body"
              >
                <header className="skill-dossier-hero">
                  <div className="skill-dossier-badges">
                    <Badge variant="secondary">{categoryLabels[detail.category] ?? detail.category}</Badge>
                    <span className="skill-origin-pill" data-builtin={isBuiltinSkill(detail) || undefined}>
                      {skillOriginLabel(detail)}
                    </span>
                    <span className="skill-status-pill" data-state={detail.state}>
                      <i aria-hidden="true" />
                      {states[detail.state] ?? detail.state}
                    </span>
                    {parsedDoc.version ? <span className="skill-version-pill">v{parsedDoc.version}</span> : null}
                  </div>

                  <h3 className="detail-title">{parsedDoc.displayTitle ?? detail.name}</h3>

                  <div className="skill-command-bar">
                    <code className="skill-command-code">{formatDraftSkill(detail.name)}</code>
                    <button
                      type="button"
                      className="skill-command-copy"
                      onClick={() => void copyText(formatDraftSkill(detail.name), "command", detail.name)}
                    >
                      {copiedCommand === detail.name ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
                      <span>{copiedCommand === detail.name ? "已复制指令" : "复制调用指令"}</span>
                    </button>
                  </div>

                  {detail.description ? <p className="detail-description">{detail.description}</p> : null}
                </header>

                <dl className="skill-telemetry-grid" aria-label="技能统计">
                  <div>
                    <dt>资产来源</dt>
                    <dd>{skillOriginLabel(detail)}</dd>
                  </div>
                  <div>
                    <dt>累计调用</dt>
                    <dd>{detail.use_count} 次</dd>
                  </div>
                  <div>
                    <dt>修订记录</dt>
                    <dd>{detail.patch_count > 0 ? `${detail.patch_count} 次` : "初始版本"}</dd>
                  </div>
                  <div>
                    <dt>最近活跃</dt>
                    <dd>
                      {formatShortDate(detail.last_used_at) ??
                        (formatShortDate(detail.created_at) ? `创建 ${formatShortDate(detail.created_at)}` : "常驻就绪")}
                    </dd>
                  </div>
                </dl>

                <section className="skill-spec-section" aria-label="执行规范">
                  <div className="skill-spec-header">
                    <h4 className="document-label">执行规范</h4>
                    {parsedDoc.lineCount > 0 ? (
                      <span className="skill-spec-meta">{parsedDoc.lineCount} 行正文</span>
                    ) : null}
                  </div>
                  <div className="skill-document">
                    {parsedDoc.body ? (
                      <SkillMarkdown content={parsedDoc.body} />
                    ) : (
                      <p className="text-muted-foreground">该技能暂无额外正文说明。</p>
                    )}
                  </div>
                </section>

                <details className="document-source">
                  <summary>
                    <FileCode2 size={15} className="document-source-icon" aria-hidden="true" />
                    <span className="document-source-show">查看原文</span>
                    <span className="document-source-hide">收起原文</span>
                    <span className="document-source-format" aria-hidden="true">
                      SKILL.md
                    </span>
                    <ChevronDown size={15} className="document-source-chevron" aria-hidden="true" />
                  </summary>
                  <div className="document-source-content">
                    <div className="document-source-toolbar">
                      <span>原始 Markdown 定义（含 Frontmatter）</span>
                      <button
                        type="button"
                        className="skill-command-copy"
                        onClick={() => void copyText(detail.content, "source", detail.name)}
                      >
                        {copiedSource === detail.name ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
                        <span>{copiedSource === detail.name ? "已复制" : "复制原文"}</span>
                      </button>
                    </div>
                    <pre className="document-reader" tabIndex={0} aria-label={`${detail.name} 原文`}>
                      <code>{detail.content}</code>
                    </pre>
                  </div>
                </details>
              </motion.div>
            ) : null}
          </section>
        </div>
      </div>
    </div>
  );
}
