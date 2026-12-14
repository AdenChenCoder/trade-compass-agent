import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/agent-api";
import type { RulesResponse } from "@/lib/types";
import { RulesPage } from "./RulesPage";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const api = vi.hoisted(() => ({
  fetchRules: vi.fn<() => Promise<RulesResponse>>(),
  addRuleEntry: vi.fn(),
  updateRuleEntry: vi.fn(),
  deleteRuleEntry: vi.fn(),
}));

vi.mock("@/lib/workbench-api", () => api);
vi.mock("sonner", () => ({
  toast: {
    success: vi.fn(),
    error: vi.fn(),
  },
}));

let root: Root | null = null;
let container: HTMLDivElement | null = null;
let queryClient: QueryClient | null = null;

function setTextareaValue(element: HTMLTextAreaElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
  setter?.call(element, value);
  element.dispatchEvent(new Event("input", { bubbles: true }));
}

async function renderRulesPage() {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root?.render(
      <QueryClientProvider client={queryClient!}>
        <RulesPage />
      </QueryClientProvider>,
    );
  });
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  return container;
}

afterEach(async () => {
  if (root) await act(async () => root?.unmount());
  container?.remove();
  queryClient?.clear();
  root = null;
  container = null;
  queryClient = null;
  vi.clearAllMocks();
});

describe("RulesPage per-entry management and 412 conflict recovery", () => {
  it("renders per-entry management only and recovers unsaved drafts after HTTP 412", async () => {
    const initial: RulesResponse = {
      content: "",
      entries: [
        {
          id: "rule_alpha",
          text: "初始停用规则",
          enabled: false,
          updated_by: "web",
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          content_hash: "h1",
        },
      ],
      chars_used: 6,
      limit: 4000,
      version: "r1-initial",
    };
    const remoteUpdated: RulesResponse = {
      content: "",
      entries: [
        {
          id: "rule_alpha",
          text: "其他会话保存的规则",
          enabled: false,
          updated_by: "cli",
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-02T00:00:00Z",
          content_hash: "h2",
        },
      ],
      chars_used: 9,
      limit: 4000,
      version: "r2-remote",
    };
    const mergedSaved: RulesResponse = {
      content: "",
      entries: [
        {
          id: "rule_alpha",
          text: "本地修改后的草稿",
          enabled: false,
          updated_by: "web",
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-03T00:00:00Z",
          content_hash: "h3",
        },
      ],
      chars_used: 8,
      limit: 4000,
      version: "r3-merged",
    };

    api.fetchRules
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(remoteUpdated)
      .mockResolvedValue(mergedSaved);
    api.updateRuleEntry
      .mockRejectedValueOnce(new ApiError("规则已被其他会话更新，请核对最新内容后再保存。", 412))
      .mockResolvedValueOnce(mergedSaved);

    const view = await renderRulesPage();
    expect(view.textContent).not.toContain("全文编辑");
    expect(view.textContent).not.toContain("§");
    expect(view.textContent).toContain("共 1 条规则（0 条已启用），已用 6 / 4000 字符。");

    const textarea = view.querySelector<HTMLTextAreaElement>('[aria-label="规则 rule_alpha"]')!;
    expect(textarea.value).toBe("初始停用规则");

    await act(async () => {
      setTextareaValue(textarea, "本地修改后的草稿");
    });

    const saveButton = () =>
      Array.from(view.querySelectorAll("button")).find((btn) => btn.textContent?.trim() === "保存");
    expect(saveButton()).toBeDefined();

    // First save hits HTTP 412: page refetches remoteUpdated while keeping local draft.
    await act(async () => {
      saveButton()!.click();
    });
    await vi.waitFor(async () => {
      await act(async () => {});
      expect(api.fetchRules).toHaveBeenCalledTimes(2);
      expect(view.textContent).toContain("已保存的规则有更新。请核对当前草稿与最新规则后再保存。");
    });

    expect(api.updateRuleEntry).toHaveBeenNthCalledWith(
      1,
      "rule_alpha",
      { text: "本地修改后的草稿" },
      "r1-initial",
    );
    expect(textarea.value).toBe("本地修改后的草稿");

    const details = view.querySelector("details")!;
    expect(details.textContent).toContain("查看已保存的规则");
    expect(details.textContent).toContain("其他会话保存的规则");

    // Acknowledge conflict and save against refreshed r2-remote version.
    const continueButton = Array.from(view.querySelectorAll("button")).find((btn) =>
      btn.textContent?.includes("已核对，继续编辑草稿"),
    )!;
    await act(async () => {
      continueButton.click();
    });
    expect(view.textContent).not.toContain("已保存的规则有更新");

    await act(async () => {
      saveButton()!.click();
    });
    await vi.waitFor(async () => {
      await act(async () => {});
      expect(api.updateRuleEntry).toHaveBeenCalledTimes(2);
    });
    expect(api.updateRuleEntry).toHaveBeenNthCalledWith(
      2,
      "rule_alpha",
      { text: "本地修改后的草稿" },
      "r2-remote",
    );
    expect(textarea.value).toBe("本地修改后的草稿");
  });

  it("recovers an orphaned draft when another session deleted the rule concurrently", async () => {
    const initial: RulesResponse = {
      content: "旧规则",
      entries: [
        {
          id: "rule_deleted",
          text: "旧规则",
          enabled: true,
          updated_by: "user",
          created_at: "",
          updated_at: "",
          content_hash: "h1",
        },
      ],
      chars_used: 3,
      limit: 4000,
      version: "r1",
    };
    const afterRemoteDelete: RulesResponse = {
      content: "",
      entries: [],
      chars_used: 0,
      limit: 4000,
      version: "r2",
    };
    const recreated: RulesResponse = {
      content: "保留的草稿",
      entries: [
        {
          id: "rule_recreated",
          text: "保留的草稿",
          enabled: true,
          updated_by: "web",
          created_at: "2026-01-03T00:00:00Z",
          updated_at: "2026-01-03T00:00:00Z",
          content_hash: "h3",
        },
      ],
      chars_used: 5,
      limit: 4000,
      version: "r3",
    };

    api.fetchRules
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(afterRemoteDelete)
      .mockResolvedValue(recreated);
    api.updateRuleEntry.mockRejectedValueOnce(new ApiError("冲突", 412));
    api.addRuleEntry.mockResolvedValueOnce(recreated);

    const view = await renderRulesPage();
    const textarea = view.querySelector<HTMLTextAreaElement>('[aria-label="规则 rule_deleted"]')!;
    await act(async () => {
      setTextareaValue(textarea, "保留的草稿");
    });

    const save = Array.from(view.querySelectorAll("button")).find(
      (btn) => btn.textContent?.trim() === "保存",
    )!;
    await act(async () => {
      save.click();
    });

    await vi.waitFor(async () => {
      await act(async () => {});
      expect(view.textContent).toContain("原规则已被其他会话删除，当前草稿尚未保存。");
    });

    const saveAsNew = Array.from(view.querySelectorAll("button")).find((btn) =>
      btn.textContent?.includes("另存为新规则"),
    )!;
    await act(async () => {
      saveAsNew.click();
    });
    await vi.waitFor(async () => {
      await act(async () => {});
      expect(api.addRuleEntry).toHaveBeenCalledWith("保留的草稿", "r2");
    });
    expect(view.textContent).not.toContain("原规则已被其他会话删除");
  });

  it("displays rule entries newest-to-oldest so newly added or updated rules appear first", async () => {
    api.fetchRules.mockResolvedValue({
      content: "第一条 § 第二条 § 第三条",
      entries: [
        {
          id: "rule_oldest",
          text: "最早添加的仓位约束",
          enabled: true,
          updated_by: "web",
          created_at: "2026-10-01T00:00:00Z",
          updated_at: "2026-10-01T00:00:00Z",
          content_hash: "h1",
        },
        {
          id: "rule_latest",
          text: "刚刚新增的止损纪律",
          enabled: true,
          updated_by: "web",
          created_at: "2026-12-06T08:00:00Z",
          updated_at: "2026-12-06T08:00:00Z",
          content_hash: "h2",
        },
        {
          id: "rule_middle",
          text: "十一月修订的追高限制",
          enabled: true,
          updated_by: "web",
          created_at: "2026-10-15T00:00:00Z",
          updated_at: "2026-11-20T12:00:00Z",
          content_hash: "h3",
        },
      ],
      chars_used: 30,
      limit: 4000,
      version: "r1",
    });

    const view = await renderRulesPage();
    const values = Array.from(view.querySelectorAll<HTMLTextAreaElement>(".rule-entry textarea")).map(
      (el) => el.value,
    );
    expect(values).toEqual(["刚刚新增的止损纪律", "十一月修订的追高限制", "最早添加的仓位约束"]);
  });
});
