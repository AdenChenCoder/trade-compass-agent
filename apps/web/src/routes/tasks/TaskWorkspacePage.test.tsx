import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TaskWorkspacePage } from "./TaskWorkspacePage";
import * as api from "@/lib/task-workspace-api";
import * as jobs from "@/lib/workbench-api";
import { botApi } from "@/lib/bot-api";

vi.mock("@/lib/task-workspace-api", async () => ({
  ...(await vi.importActual("@/lib/task-workspace-api")),
  fetchTaskWorkspace: vi.fn(),
  saveTaskAssignment: vi.fn(),
}));
vi.mock("@/lib/workbench-api", () => ({ fetchJobRuns: vi.fn(), runJob: vi.fn() }));
vi.mock("@/lib/bot-api", () => ({ botApi: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
vi.stubGlobal(
  "ResizeObserver",
  class {
    observe() {}
    disconnect() {}
  },
);
let root: Root;
let view: HTMLDivElement;
let client: QueryClient;
const settle = async () => {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 15));
  });
};
const base: api.TaskWorkspace = {
  job_id: "morning_plan",
  name: "晨间计划",
  workflow_id: "morning_plan",
  workflow_version: 2,
  definition_source: "snapshot",
  record_incomplete: false,
  run: {
    id: "historic",
    status: "completed",
    started_at: "2026-11-13T09:15:00",
    finished_at: "2026-11-13T09:20:00",
    message: "",
    error: null,
  },
  nodes: [
    {
      id: "risk_review",
      name: "风险复核",
      type: "workflow",
      uses: "workflow:risk_advisor",
      assignable: true,
      depends_on: [],
      input_steps: [],
      participant: { kind: "agent", name: "当时的研究角色" },
      status: "completed",
      started_at: null,
      finished_at: null,
      error: null,
      result: { summary: "复核已完成，资料缺口已保留" },
      summary: "复核已完成，资料缺口已保留",
    },
  ],
  events: [],
  assignments: {},
  assignment_revisions: {},
};

async function mount(workspace = base) {
  vi.mocked(api.fetchTaskWorkspace).mockResolvedValue(workspace);
  vi.mocked(jobs.fetchJobRuns).mockResolvedValue([]);
  vi.mocked(botApi).mockResolvedValue({
    bots: [
      { id: "my-bot", lifecycle: "active", spec: { name: "我的风险 Bot", autonomy_enabled: true } },
    ],
  });
  view = document.createElement("div");
  document.body.append(view);
  root = createRoot(view);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () =>
    root.render(
      <QueryClientProvider client={client}>
        <MemoryRouter
          initialEntries={["/jobs/morning_plan/workspace?run=historic&step=risk_review"]}
        >
          <Routes>
            <Route path="/jobs/:jobId/workspace" element={<TaskWorkspacePage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    ),
  );
  await settle();
}
async function select(label: string, value: string) {
  const selector = `[aria-label="${label}"]`;
  await vi.waitFor(async () => {
    await act(async () => {});
    expect(view.querySelector(selector)).not.toBeNull();
  });
  await act(async () => {
    const element = view.querySelector<HTMLSelectElement>(selector)!;
    element.value = value;
    element.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await settle();
}
afterEach(async () => {
  await act(async () => root?.unmount());
  view?.remove();
  client?.clear();
  vi.resetAllMocks();
});

it("reads the exact historical run and links a selected Bot to that run without executing it", async () => {
  await mount();
  expect(api.fetchTaskWorkspace).toHaveBeenCalledWith(
    "morning_plan",
    "historic",
    expect.anything(),
  );
  expect(view.textContent).toContain("复核已完成，资料缺口已保留");
  await select("选择讨论本次工作的 Bot", "my-bot");
  const link = [...view.querySelectorAll<HTMLAnchorElement>("a")].find((item) =>
    item.textContent?.includes("询问这位 Bot"),
  )!;
  expect(link.getAttribute("href")).toBe(
    "/bots/my-bot?task_job=morning_plan&task_run=historic&task_step=risk_review",
  );
  expect(jobs.runJob).not.toHaveBeenCalled();
});

it("saves future responsibility while preserving the historical participant", async () => {
  await mount();
  vi.mocked(api.saveTaskAssignment).mockResolvedValue({ revision: 1, bot_id: "my-bot" });
  await select("分配研究环节的 Bot", "my-bot");
  await act(async () =>
    [...view.querySelectorAll<HTMLButtonElement>("button")]
      .find((item) => item.textContent === "保存分工")!
      .click(),
  );
  await settle();
  expect(api.saveTaskAssignment).toHaveBeenCalledWith("morning_plan", "risk_review", {
    request_id: expect.any(String),
    expected_revision: 0,
    bot_id: "my-bot",
  });
  expect(view.textContent).toContain("当时的研究角色");
  expect(view.textContent).toContain("后续运行的分工");
  expect(jobs.runJob).not.toHaveBeenCalled();
});

it("retains a dirty assignment revision across polling and shows save conflicts", async () => {
  await mount({ ...base, assignment_revisions: { risk_review: 1 } });
  await select("分配研究环节的 Bot", "my-bot");
  await act(async () =>
    client.setQueryData(["task-workspace", "morning_plan", "historic"], {
      ...base,
      assignment_revisions: { risk_review: 2 },
    }),
  );
  vi.mocked(api.saveTaskAssignment).mockRejectedValue(new Error("分工已在其他地方更新"));
  await act(async () =>
    [...view.querySelectorAll<HTMLButtonElement>("button")]
      .find((item) => item.textContent === "保存分工")!
      .click(),
  );
  await settle();
  expect(api.saveTaskAssignment).toHaveBeenLastCalledWith(
    "morning_plan",
    "risk_review",
    expect.objectContaining({ expected_revision: 1 }),
  );
  expect(view.querySelector('[role="alert"]')?.textContent).toContain("分工已在其他地方更新");
  expect(view.querySelector<HTMLSelectElement>('[aria-label="分配研究环节的 Bot"]')?.value).toBe(
    "my-bot",
  );
});

it("keeps the acknowledged assignment when refreshing the workspace fails", async () => {
  await mount();
  vi.mocked(api.fetchTaskWorkspace).mockRejectedValue(new Error("暂时无法读取"));
  vi.mocked(api.saveTaskAssignment).mockResolvedValue({ revision: 1, bot_id: "my-bot" });
  await select("分配研究环节的 Bot", "my-bot");
  await act(async () =>
    [...view.querySelectorAll<HTMLButtonElement>("button")]
      .find((item) => item.textContent === "保存分工")!
      .click(),
  );
  await settle();
  expect(view.querySelector<HTMLSelectElement>('[aria-label="分配研究环节的 Bot"]')?.value).toBe(
    "my-bot",
  );
  expect(view.textContent).toContain("分工已保存");
  expect(view.textContent).toContain("当时的研究角色");
});

it("refreshes records after an uncertain launch without submitting it again", async () => {
  await mount();
  vi.mocked(jobs.runJob).mockRejectedValue(new Error("网络连接中断"));
  await act(async () =>
    [...view.querySelectorAll<HTMLButtonElement>("button")]
      .find((item) => item.textContent === "运行任务")!
      .click(),
  );
  await settle();
  expect(view.textContent).toContain("未确认任务是否已启动");
  await act(async () =>
    [...view.querySelectorAll<HTMLButtonElement>("button")]
      .find((item) => item.textContent === "更新记录")!
      .click(),
  );
  await settle();
  expect(jobs.runJob).toHaveBeenCalledTimes(1);
  expect(api.fetchTaskWorkspace).toHaveBeenCalledTimes(2);
});

it("keeps the selected run when the launch is skipped", async () => {
  await mount();
  vi.mocked(jobs.runJob).mockResolvedValue({
    id: "overlap",
    status: "skipped",
  } as Awaited<ReturnType<typeof jobs.runJob>>);
  await act(async () =>
    [...view.querySelectorAll<HTMLButtonElement>("button")]
      .find((item) => item.textContent === "运行任务")!
      .click(),
  );
  await settle();
  expect(view.textContent).toContain("本次请求已跳过");
  expect(vi.mocked(api.fetchTaskWorkspace).mock.calls.every((call) => call[1] === "historic")).toBe(
    true,
  );
});
