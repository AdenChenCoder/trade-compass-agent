import type { RulesResponse } from "@/lib/types";
import { ApiError } from "@/lib/agent-api";
import { latestTimestampMs, parseTimestampMs, sortByRecency } from "@/lib/recency";
import { isImeEvent } from "@/components/ui/ComposerTextarea";
import { ConfirmButton } from "@/components/ui/ConfirmButton";
import { EmptyState, QueryNotice } from "@/components/layout/WorkspaceState";
import { PageHeading } from "@/components/layout/PageHeading";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { BookOpen, Loader2, Plus, Save, Trash2 } from "lucide-react";
import { toast } from "sonner";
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
import {
  addRuleEntry,
  deleteRuleEntry,
  fetchRules,
  updateRuleEntry,
} from "@/lib/workbench-api";

interface EntryDraft {
  text: string;
  baseVersion: string;
  conflicted?: boolean;
}

function formatRuleTime(iso?: string): string | null {
  const ms = parseTimestampMs(iso);
  if (ms === null) return null;
  return new Date(ms).toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function RulesPage() {
  const queryClient = useQueryClient();
  const [newRule, setNewRule] = useState("");
  const [newRuleConflicted, setNewRuleConflicted] = useState(false);
  const [entryDrafts, setEntryDrafts] = useState<Record<string, EntryDraft>>({});

  const rulesQuery = useQuery({
    queryKey: ["rules"],
    queryFn: fetchRules,
  });

  const saved = rulesQuery.data;
  const rawEntries = Array.isArray(saved?.entries) ? saved.entries : [];
  const entries = sortByRecency(
    rawEntries,
    (entry) => latestTimestampMs(entry.updated_at, entry.created_at),
    { tieBreak: "reverse-index" },
  );
  const enabledCount = entries.filter((entry) => entry.enabled).length;
  const chars = saved?.chars_used ?? 0;
  const limit = saved?.limit ?? 4000;

  const clearEntryDraft = (id: string) => {
    setEntryDrafts((current) => {
      if (!(id in current)) return current;
      const next = { ...current };
      delete next[id];
      return next;
    });
  };

  const applySavedRules = (
    message: string,
    result: RulesResponse,
    clearedEntryId?: string,
  ) => {
    const previousVersion = saved?.version;
    queryClient.setQueryData(["rules"], result);
    setEntryDrafts((current) => {
      const next: Record<string, EntryDraft> = {};
      for (const [id, draft] of Object.entries(current)) {
        if (id === clearedEntryId) continue;
        if (!draft.conflicted && previousVersion && draft.baseVersion === previousVersion) {
          next[id] = { ...draft, baseVersion: result.version };
        } else {
          next[id] = draft;
        }
      }
      return next;
    });
    toast.success(message);
    void queryClient.invalidateQueries({ queryKey: ["rules"] });
  };

  const handleMutationError = (
    err: unknown,
    fallback: string,
    options?: { entryId?: string; isAdd?: boolean },
  ) => {
    toast.error(err instanceof Error ? err.message : fallback);
    if (err instanceof ApiError && err.status === 412) {
      if (options?.entryId) {
        const targetId = options.entryId;
        setEntryDrafts((current) => {
          const existing = current[targetId];
          if (!existing) return current;
          return {
            ...current,
            [targetId]: { ...existing, conflicted: true },
          };
        });
      }
      if (options?.isAdd) {
        setNewRuleConflicted(true);
      }
      void rulesQuery.refetch();
    }
  };

  const addMutation = useMutation({
    mutationFn: ({ text, version }: { text: string; version?: string; orphanId?: string }) =>
      addRuleEntry(text, version),
    onSuccess: (result, variables) => {
      if (variables.orphanId) {
        applySavedRules("已另存为新规则", result, variables.orphanId);
      } else {
        setNewRule("");
        setNewRuleConflicted(false);
        applySavedRules("已新增规则", result);
      }
    },
    onError: (err: unknown, variables) =>
      handleMutationError(err, "新增失败", {
        entryId: variables.orphanId,
        isAdd: !variables.orphanId,
      }),
  });

  const updateMutation = useMutation({
    mutationFn: ({
      id,
      change,
      version,
    }: {
      id: string;
      change: { text: string } | { enabled: boolean };
      version?: string;
    }) => updateRuleEntry(id, change, version),
    onSuccess: (result, variables) => {
      const clearedId = "text" in variables.change ? variables.id : undefined;
      applySavedRules("已更新规则", result, clearedId);
    },
    onError: (err: unknown, variables) =>
      handleMutationError(err, "更新失败", { entryId: variables.id }),
  });

  const deleteMutation = useMutation({
    mutationFn: ({ id, version }: { id: string; version?: string }) =>
      deleteRuleEntry(id, version),
    onSuccess: (result, variables) => {
      applySavedRules("已删除规则", result, variables.id);
    },
    onError: (err: unknown, variables) =>
      handleMutationError(err, "删除失败", { entryId: variables.id }),
  });

  const busy =
    rulesQuery.isError ||
    addMutation.isPending ||
    updateMutation.isPending ||
    deleteMutation.isPending;

  const entryIds = new Set(entries.map((entry) => entry.id));
  const orphanedDrafts = saved
    ? Object.entries(entryDrafts).filter(([id]) => !entryIds.has(id))
    : [];

  return (
    <div className="workspace-page rules-page">
      <div className="page-container">
        <PageHeading icon={BookOpen} title="规则" description="规则优先于技能与记忆。" />

        {rulesQuery.error ? (
          <QueryNotice
            title="无法读取规则"
            error={rulesQuery.error}
            retry={() => void rulesQuery.refetch()}
          />
        ) : null}

        {saved || !rulesQuery.error ? (
          <Card className="rule-entries">
            <CardHeader>
              <CardTitle className="text-base">逐条管理</CardTitle>
              <CardDescription>
                共 {entries.length} 条规则（{enabledCount} 条已启用），已用 {chars} / {limit} 字符。
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="space-y-2">
                <form
                  className="flex gap-2"
                  onSubmit={(event) => {
                    event.preventDefault();
                    if (!busy && !rulesQuery.isLoading && newRule.trim() && !newRuleConflicted) {
                      addMutation.mutate({ text: newRule, version: saved?.version });
                    }
                  }}
                >
                  <Input
                    aria-label="新增规则"
                    onKeyDown={(event) => {
                      if (event.key === "Enter" && isImeEvent(event)) event.preventDefault();
                    }}
                    value={newRule}
                    onChange={(event) => {
                      setNewRule(event.target.value);
                      if (newRuleConflicted) setNewRuleConflicted(false);
                    }}
                    placeholder="新增一条规则"
                    disabled={busy || rulesQuery.isLoading}
                  />
                  <Button
                    size="icon"
                    type="submit"
                    disabled={busy || rulesQuery.isLoading || !newRule.trim() || newRuleConflicted}
                    title="新增规则"
                    aria-label="新增规则"
                  >
                    {addMutation.isPending ? (
                      <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                      <Plus className="h-4 w-4" />
                    )}
                  </Button>
                </form>

                {newRuleConflicted ? (
                  <div className="rounded-md border border-border bg-muted/40 p-3 text-sm space-y-2" role="status">
                    <p>已保存的规则有更新，当前新增草稿尚未提交。请核对最新列表与字数后再保存。</p>
                    <div className="flex flex-wrap gap-2">
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => setNewRuleConflicted(false)}
                      >
                        已核对，继续新增
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => {
                          setNewRule("");
                          setNewRuleConflicted(false);
                        }}
                      >
                        放弃草稿
                      </Button>
                    </div>
                  </div>
                ) : null}
              </div>

              {orphanedDrafts.map(([id, draft]) => (
                <div key={id} className="rounded-md border border-border bg-muted/40 p-3 space-y-2" role="status">
                  <div className="flex items-center justify-between gap-2">
                    <Badge variant="secondary" className="font-mono text-[11px]">
                      {id}
                    </Badge>
                    <span className="text-xs text-muted-foreground">未保存草稿</span>
                  </div>
                  <p className="text-sm">原规则已被其他会话删除，当前草稿尚未保存。</p>
                  <textarea
                    aria-label={`草稿 ${id}`}
                    value={draft.text}
                    onChange={(event) =>
                      setEntryDrafts((current) => ({
                        ...current,
                        [id]: {
                          text: event.target.value,
                          baseVersion: saved?.version ?? draft.baseVersion,
                          conflicted: false,
                        },
                      }))
                    }
                    className="min-h-20 w-full resize-y rounded-md border border-input bg-background px-2 py-1.5 text-sm leading-relaxed focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    disabled={busy}
                  />
                  <div className="flex flex-wrap gap-2">
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy || !draft.text.trim()}
                      onClick={() =>
                        addMutation.mutate({
                          text: draft.text,
                          version: saved?.version,
                          orphanId: id,
                        })
                      }
                    >
                      另存为新规则
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => clearEntryDraft(id)}>
                      放弃草稿
                    </Button>
                  </div>
                </div>
              ))}

              {rulesQuery.isLoading ? (
                <Skeleton className="h-40 w-full" />
              ) : entries.length === 0 && orphanedDrafts.length === 0 ? (
                <EmptyState icon={BookOpen} title="还没有规则" description="添加你的第一条投资约束。" />
              ) : entries.length > 0 ? (
                <div className="rule-entry-list">
                  {entries.map((entry) => {
                    const draft = entryDrafts[entry.id];
                    const currentText = draft?.text ?? entry.text;
                    const isStale = Boolean(
                      draft &&
                        (draft.conflicted || (saved && draft.baseVersion !== saved.version)),
                    );
                    const isDirty = Boolean(draft && (draft.text !== entry.text || isStale));

                    return (
                      <div key={entry.id} className="rule-entry">
                        <div className="mb-2 flex items-center justify-between gap-2">
                          <div className="flex items-center gap-2">
                            <Badge variant="secondary" className="font-mono text-[11px]">
                              {entry.id}
                            </Badge>
                            <Button
                              role="switch"
                              aria-label={`规则 ${entry.id}是否启用`}
                              aria-checked={entry.enabled}
                              size="sm"
                              variant="outline"
                              disabled={busy}
                              onClick={() =>
                                updateMutation.mutate({
                                  id: entry.id,
                                  change: { enabled: !entry.enabled },
                                  version: saved?.version,
                                })
                              }
                            >
                              {entry.enabled ? "已启用" : "已停用"}
                            </Button>
                            <NewBadge createdAt={entry.created_at} />
                            {formatRuleTime(entry.updated_at || entry.created_at) ? (
                              <span className="text-[11px] tabular-nums text-muted-foreground">
                                {formatRuleTime(entry.updated_at || entry.created_at)}
                              </span>
                            ) : null}
                          </div>
                          <ConfirmButton
                            size="icon"
                            variant="ghost"
                            className="h-8 w-8 text-destructive hover:text-destructive"
                            onConfirm={() =>
                              deleteMutation.mutate({ id: entry.id, version: saved?.version })
                            }
                            description="删除后，这条规则将从你的投资约束中移除。"
                            confirmLabel="删除规则"
                            disabled={busy}
                            title="删除规则"
                            aria-label={`删除规则 ${entry.id}`}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </ConfirmButton>
                        </div>

                        <textarea
                          aria-label={`规则 ${entry.id}`}
                          value={currentText}
                          onChange={(event) => {
                            const nextText = event.target.value;
                            if (!isStale && nextText === entry.text) {
                              clearEntryDraft(entry.id);
                              return;
                            }
                            setEntryDrafts((current) => ({
                              ...current,
                              [entry.id]: {
                                text: nextText,
                                baseVersion:
                                  current[entry.id]?.baseVersion ?? saved?.version ?? "",
                                conflicted: current[entry.id]?.conflicted ?? false,
                              },
                            }));
                          }}
                          onKeyDown={(event) => {
                            if (
                              (event.metaKey || event.ctrlKey) &&
                              event.key === "Enter" &&
                              !isImeEvent(event)
                            ) {
                              event.preventDefault();
                              if (
                                !busy &&
                                isDirty &&
                                !isStale &&
                                currentText.trim() &&
                                currentText.trim() !== entry.text
                              ) {
                                updateMutation.mutate({
                                  id: entry.id,
                                  change: { text: currentText.trim() },
                                  version: draft?.baseVersion ?? saved?.version,
                                });
                              }
                            }
                          }}
                          className="min-h-20 w-full resize-y rounded-md border border-input bg-background px-2 py-1.5 text-sm leading-relaxed focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                          disabled={busy}
                        />

                        {isStale && draft ? (
                          <div className="mt-2 rounded-md border border-border bg-muted/40 p-3 text-sm space-y-2" role="status">
                            <p>已保存的规则有更新。请核对当前草稿与最新规则后再保存。</p>
                            <details>
                              <summary className="cursor-pointer font-medium">查看已保存的规则</summary>
                              <p className="mt-1 whitespace-pre-wrap text-muted-foreground">
                                {entry.text}
                              </p>
                            </details>
                            <div className="flex flex-wrap gap-2">
                              <Button
                                size="sm"
                                variant="outline"
                                onClick={() => {
                                  if (!saved || draft.text === entry.text) {
                                    clearEntryDraft(entry.id);
                                    return;
                                  }
                                  setEntryDrafts((current) => ({
                                    ...current,
                                    [entry.id]: {
                                      text: draft.text,
                                      baseVersion: saved.version,
                                      conflicted: false,
                                    },
                                  }));
                                }}
                              >
                                已核对，继续编辑草稿
                              </Button>
                              <Button
                                size="sm"
                                variant="ghost"
                                onClick={() => clearEntryDraft(entry.id)}
                              >
                                放弃草稿
                              </Button>
                            </div>
                          </div>
                        ) : isDirty ? (
                          <div className="mt-2 flex items-center justify-between gap-2 text-xs text-muted-foreground">
                            <span>有未保存的更改</span>
                            <div className="flex items-center gap-2">
                              <Button
                                size="sm"
                                variant="ghost"
                                disabled={busy}
                                onClick={() => clearEntryDraft(entry.id)}
                              >
                                放弃修改
                              </Button>
                              <Button
                                size="sm"
                                disabled={
                                  busy ||
                                  !currentText.trim() ||
                                  currentText.trim() === entry.text
                                }
                                onClick={() =>
                                  updateMutation.mutate({
                                    id: entry.id,
                                    change: { text: currentText.trim() },
                                    version: draft?.baseVersion ?? saved?.version,
                                  })
                                }
                              >
                                {updateMutation.isPending ? (
                                  <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                                ) : (
                                  <Save className="mr-1.5 h-3.5 w-3.5" />
                                )}
                                保存
                              </Button>
                            </div>
                          </div>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              ) : null}
            </CardContent>
          </Card>
        ) : null}
      </div>
    </div>
  );
}
