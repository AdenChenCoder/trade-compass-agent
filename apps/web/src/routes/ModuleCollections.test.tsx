import { sendSkillMessage } from "../../../shared/skill-message";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { SkillsPage } from "./SkillsPage";
import { AuditPage } from "./AuditPage";
import type { Skill } from "@/lib/types";
import * as api from "@/lib/workbench-api";

vi.mock("@/lib/workbench-api", () => ({ fetchSkills: vi.fn(), fetchSkillDetail: vi.fn(), pinSkill: vi.fn(), fetchAudit: vi.fn(), fetchAuditEvent: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let root: Root;
let view: HTMLDivElement;
let client: QueryClient;
const settle = async () => { await act(async () => { await new Promise(resolve => setTimeout(resolve, 15)); }); };
async function render(page: "skills" | "audit") {
  view = document.createElement("div"); document.body.append(view); root = createRoot(view);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => root.render(<QueryClientProvider client={client}>{page === "skills" ? <SkillsPage /> : <AuditPage />}</QueryClientProvider>));
  await settle();
}
async function fill(label: string, value: string) {
  const input = view.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
async function click(selector: string) { await act(async () => view.querySelector<HTMLButtonElement>(selector)!.click()); await settle(); }
afterEach(async () => { await act(async () => root?.unmount()); view?.remove(); client?.clear(); vi.resetAllMocks(); });

const common = { created_by: "agent", category: "研究", state: "active" as const, pinned: false, use_count: 3, created_at: "2026-10-20", updated_at: "2026-10-20", last_used_at: null, patch_count: 0 };
const skills: Skill[] = [{ ...common, name: "趋势研究", description: "检查趋势延续条件" }, { ...common, name: "历史风控", description: "风险约束", state: "stale" }];
it("searches skills including stale records, opens full content and keeps pinning separate from selection", async () => {
  vi.mocked(api.fetchSkills).mockResolvedValue({ skills, total: skills.length });
  vi.mocked(api.fetchSkillDetail).mockResolvedValue({ ...skills[0], content: "完整技能内容及失效条件", created_by: "agent" });
  vi.mocked(api.pinSkill).mockResolvedValue();
  await render("skills");
  expect(api.fetchSkills).toHaveBeenCalledWith(true);
  await click('[aria-label="固定 趋势研究"]');
  expect(api.pinSkill).toHaveBeenCalledWith("趋势研究", true);
  expect(api.fetchSkillDetail).not.toHaveBeenCalled();
  await fill("搜索技能", "趋势延续");
  expect(view.querySelectorAll(".skill-open")).toHaveLength(1);
  await click(".skill-open");
  expect(view.querySelector('[aria-label="技能详情"]')?.textContent).toContain("完整技能内容及失效条件");
  expect(view.querySelector(".skill-open")?.getAttribute("aria-pressed")).toBe("true");
  await fill("搜索技能", "未匹配");
  expect(view.textContent).toContain("没有匹配的技能");
  expect(view.querySelector('[aria-label="技能详情"]')?.textContent).toContain("完整技能内容及失效条件");
  await act(async () => [...view.querySelectorAll("button")].find(button => button.textContent === "清除搜索")!.click());
  expect(view.querySelectorAll(".skill-open")).toHaveLength(2);
  await click('[aria-label="关闭详情"]');
  expect(view.querySelector('[aria-label="技能详情"]')?.textContent).toContain("选择一个技能");
});

it("distinguishes loading and failed skills from an empty library and offers retry", async () => {
  vi.mocked(api.fetchSkills).mockReturnValue(new Promise(() => {}));
  await render("skills");
  expect(view.textContent).not.toContain("还没有交易技能");
  await act(async () => client.setQueryData(["skills"], { skills: [], total: 0 }));
  vi.mocked(api.fetchSkills).mockRejectedValueOnce(new Error("读取失败"));
  await act(async () => { await client.refetchQueries({ queryKey: ["skills"] }, { cancelRefetch: true }); });
  await settle();
  expect(view.querySelector('[role="alert"]')?.textContent).toContain("无法加载技能");
  expect(view.textContent).not.toContain("还没有交易技能");
  vi.mocked(api.fetchSkills).mockResolvedValue({ skills: [], total: 0 });
  await click('[role="alert"] button');
  expect(view.textContent).toContain("还没有交易技能");
});

it("reveals the exact source without fetching again and resets the disclosure for another skill", async () => {
  const source = '---\nname: 趋势研究\n---\n\n# 原始内容\n\n  保留缩进与空行。\n<script>不执行</script>\n';
  vi.mocked(api.fetchSkills).mockResolvedValue({ skills, total: skills.length });
  vi.mocked(api.fetchSkillDetail).mockImplementation(async name => ({ ...skills.find(skill => skill.name === name)!, content: name === skills[0].name ? source : "另一条技能的完整原文" }));
  await render("skills");
  await click(".skill-open");
  const disclosure = view.querySelector<HTMLDetailsElement>(".document-source")!;
  expect(disclosure.open).toBe(false);
  await click(".document-source summary");
  expect(disclosure.open).toBe(true);
  expect(disclosure.querySelector("pre")?.textContent).toBe(source);
  expect(disclosure.querySelector("pre")?.tabIndex).toBe(0);
  expect(disclosure.querySelector("script")).toBeNull();
  await click(".document-source summary");
  expect(disclosure.open).toBe(false);
  expect(api.fetchSkillDetail).toHaveBeenCalledTimes(1);
  await click(".document-source summary");
  await click(".skill-library-list > li:nth-child(2) .skill-open");
  const next = view.querySelector<HTMLDetailsElement>(".document-source")!;
  expect(next.open).toBe(false);
  expect(next.querySelector("pre")?.textContent).toBe("另一条技能的完整原文");
});

it("filters the recent audit window, opens the exact record and closes its detail", async () => {
  const event = { id: "audit-1", event_type: "decision", timestamp: "2026-10-20T08:00:00Z", summary: "保留研究结论", payload: { source: "verified", message: "保留原始记录" } };
  vi.mocked(api.fetchAudit).mockResolvedValue([event, { ...event, id: "audit-2", event_type: "review", summary: "规则复查" }]);
  vi.mocked(api.fetchAuditEvent).mockResolvedValue(event);
  await render("audit");
  expect(api.fetchAudit).toHaveBeenCalledWith(100);
  await fill("搜索审计记录", "audit-1");
  expect(view.querySelectorAll(".audit-event-open")).toHaveLength(1);
  await click(".audit-event-open");
  expect(api.fetchAuditEvent).toHaveBeenCalledWith("audit-1");
  expect(view.querySelector('[aria-label="事件详情"]')?.textContent).toContain("保留原始记录");
  await click('[aria-label="关闭详情"]');
  expect(view.querySelector('[aria-label="事件详情"]')?.textContent).toContain("选择一条记录");
});

it("moves focus to a selected skill on narrow screens and offers a return to the list", async () => {
  const originalWidth = window.innerWidth;
  const originalScroll = HTMLElement.prototype.scrollIntoView;
  Object.defineProperty(window, "innerWidth", { value: 390, configurable: true });
  HTMLElement.prototype.scrollIntoView = vi.fn();
  try {
    vi.mocked(api.fetchSkills).mockResolvedValue({ skills, total: skills.length });
    vi.mocked(api.fetchSkillDetail).mockResolvedValue({ ...skills[0], content: "完整内容" });
    await render("skills");
    await click(".skill-open");
    expect(document.activeElement?.getAttribute("aria-label")).toBe("技能详情");
    const back = [...view.querySelectorAll("button")].find(button => button.textContent === "返回列表")!;
    await act(async () => back.click());
    expect(document.activeElement?.getAttribute("aria-label")).toBe("技能列表");
    expect(view.querySelector(".skill-open")?.getAttribute("aria-pressed")).toBe("true");
  } finally {
    Object.defineProperty(window, "innerWidth", { value: originalWidth, configurable: true });
    HTMLElement.prototype.scrollIntoView = originalScroll;
  }
});

it("orders skills pinned-first then newest-to-oldest, strips YAML frontmatter from rendered prose, and keeps raw SKILL.md intact", async () => {
  const unordered: Skill[] = [
    { ...common, name: "builtin-alpha", description: "内置基础技能", created_by: null, created_at: null, last_used_at: null, pinned: false },
    { ...common, name: "older-learned", description: "较早提炼的技能", created_by: "agent", created_at: "2026-11-01T09:00:00Z", last_used_at: null, pinned: false },
    { ...common, name: "recent-used", description: "刚刚调用过的技能", created_by: "agent", created_at: "2026-10-01T09:00:00Z", last_used_at: "2026-12-06T10:30:00Z", pinned: false },
    { ...common, name: "pinned-core", description: "用户置顶的核心技能", created_by: null, created_at: null, last_used_at: null, pinned: true },
  ];
  const rawDoc = [
    "---",
    "name: recent-used",
    "description: 刚刚调用过的技能",
    "category: trading",
    "metadata:",
    '  version: "1.2"',
    "---",
    "",
    "# 盘中量价纪律",
    "",
    "1. 调用 `analyze_portfolio` 检查仓位。",
    "2. 参考 [风险边界](references/risk.md) 完成复核。",
  ].join("\n");
  vi.mocked(api.fetchSkills).mockResolvedValue({ skills: unordered, total: unordered.length });
  vi.mocked(api.fetchSkillDetail).mockResolvedValue({ ...unordered[2], content: rawDoc });
  await render("skills");

  const titles = [...view.querySelectorAll(".skill-library-list .skill-row-title strong")].map(node => node.textContent);
  expect(titles).toEqual(["pinned-core", "recent-used", "older-learned", "builtin-alpha"]);

  await click(".skill-library-list > li:nth-child(2) .skill-open");
  const detailPane = view.querySelector("#skill-detail")!;
  expect(detailPane.querySelector(".detail-title")?.textContent).toBe("盘中量价纪律");
  expect(detailPane.querySelector(".skill-command-code")?.textContent).toBe("/skill recent-used");
  expect(detailPane.textContent).toContain("v1.2");
  expect(detailPane.querySelector(".skill-document")?.textContent).not.toContain("category: trading");
  expect(detailPane.querySelector(".skill-document")?.textContent).toContain("analyze_portfolio");
  expect(detailPane.querySelector('.skill-document a[href="references/risk.md"]')).toBeNull();
  expect(detailPane.querySelector(".document-source pre")?.textContent).toBe(rawDoc);
});

it("sorts audit events newest-to-oldest and renders clean headlines with trigger prompt context", async () => {
  const older = {
    id: "audit-older",
    event_type: "review",
    timestamp: "2026-12-01T08:00:00Z",
    summary: "旧的规则复查记录",
    payload: { check: "passed" },
  };
  const newer = {
    id: "audit-newer",
    event_type: "agent_turn",
    timestamp: "2026-12-06T14:20:00Z",
    summary: "# 「放量突破」推演\n\n## 一、触发条件\n\n- **首板放量**：换手充分",
    payload: { user_message: "请推演放量突破的确认与失效条件", session_id: "sess-1" },
  };
  vi.mocked(api.fetchAudit).mockResolvedValue([older, newer]);
  vi.mocked(api.fetchAuditEvent).mockResolvedValue(newer);
  await render("audit");

  const headlines = [...view.querySelectorAll(".audit-row-headline")].map(el => el.textContent);
  expect(headlines).toEqual(["「放量突破」推演", "旧的规则复查记录"]);
  expect(view.querySelector(".audit-row-headline")?.textContent).not.toContain("#");

  await click(".audit-event-open");
  const detail = view.querySelector('[aria-label="事件详情"]')!;
  expect(detail.textContent).toContain("请推演放量突破的确认与失效条件");
  expect(detail.querySelector(".skill-document h2")?.textContent).toBe("一、触发条件");
});

it("copies a command that addresses the exact skill even with a trailing dot", async () => {
  const skill = { ...common, name: "learned.review.", description: "复核" };
  vi.mocked(api.fetchSkills).mockResolvedValue({ skills: [skill], total: 1 });
  vi.mocked(api.fetchSkillDetail).mockResolvedValue({ ...skill, content: "复核" });
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  try {
    await render("skills");
    await click(".skill-open");
    await click(".skill-command-bar button");
    const command = view.querySelector(".skill-command-code")!.textContent!;
    expect(writeText).toHaveBeenCalledWith(command);
    expect(sendSkillMessage(command)).toBe("请加载并使用 learned.review. 技能");
  } finally {
    vi.unstubAllGlobals();
  }
});

it("replays Markdown without fetching images from the audit record", async () => {
  const event = { id: "a", event_type: "review", timestamp: "2026-12-01T08:00:00Z",
    summary: "# 复查\n\n![趋势图](https://example.invalid/chart.png)", payload: {} };
  vi.mocked(api.fetchAudit).mockResolvedValue([event]);
  vi.mocked(api.fetchAuditEvent).mockResolvedValue(event);
  await render("audit");
  await click(".audit-event-open");
  expect(view.querySelector("#audit-detail img")).toBeNull();
  expect(view.querySelector("#audit-detail .skill-document")?.textContent).toContain("趋势图");
});

it("preserves the complete single-line audit summary in the detail", async () => {
  const event = { id: "review-1", event_type: "review", timestamp: "2026-12-01T08:00:00Z",
    summary: "1. 复查 [来源](https://example.invalid/report)", payload: {} };
  vi.mocked(api.fetchAudit).mockResolvedValue([event]);
  vi.mocked(api.fetchAuditEvent).mockResolvedValue(event);
  await render("audit");
  await click(".audit-event-open");
  expect(view.querySelector("#audit-detail .detail-title")?.textContent).toBe(event.summary);
});
