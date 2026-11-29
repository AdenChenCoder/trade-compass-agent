import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/agent-api";
import {
  addRuleEntry,
  deleteRuleEntry,
  fetchForecast,
  postTrade,
  saveResearchStrategy,
  updateRuleEntry,
} from "@/lib/workbench-api";
import type { StrategyDefinition } from "@/lib/research-types";

afterEach(() => vi.unstubAllGlobals());

it("shows the server's research validation reason when a save is rejected", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    detail: [{ loc: ["body", "parameters"], msg: "快均线窗口必须小于慢均线窗口" }],
  }), { status: 422, statusText: "Unprocessable Entity" })));
  await expect(saveResearchStrategy({} as StrategyDefinition)).rejects.toMatchObject({
    message: "快均线窗口必须小于慢均线窗口", status: 422,
  });
});

it("shows the server's validation reason when a trade is rejected", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    detail: [{ loc: ["body", "quantity"], msg: "数量必须为正数" }],
  }), { status: 422, statusText: "Unprocessable Entity" })));
  await expect(postTrade({ symbol: "600519", account: "short_stock", side: "buy", quantity: 0, price: 10 })).rejects.toMatchObject({
    message: "数量必须为正数", status: 422,
  });
});

describe("fetchForecast", () => {
  it("rejects the legacy HTTP-200 error object before render", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ error: "PyTorch not installed" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      ),
    );

    await expect(fetchForecast("600519", 5)).rejects.toMatchObject({
      name: "ApiError",
      code: "invalid_forecast_response",
      status: 502,
    });
  });

  it("preserves structured recovery metadata from a 503", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            detail: {
              code: "forecast_unavailable",
              message: "预测引擎尚未安装。",
              recovery: {
                command: "uv tool install forecast",
                restart_required: true,
              },
            },
          }),
          {
            status: 503,
            headers: { "Content-Type": "application/json" },
          },
        ),
      ),
    );

    const error = await fetchForecast("600519", 5).catch((caught) => caught);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      code: "forecast_unavailable",
      recoveryCommand: "uv tool install forecast",
      restartRequired: true,
    });
  });
});

describe("rules per-entry API concurrency headers", () => {
  it("sends If-Match on add, update, and delete and surfaces 412 conflicts", async () => {
    const mockFetch = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ content: "A", entries: [], chars_used: 1, limit: 4000, version: "r2" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ detail: "规则已被其他会话更新，请核对最新内容后再保存。" }),
          { status: 412, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ content: "", entries: [], chars_used: 0, limit: 4000, version: "r3" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
    vi.stubGlobal("fetch", mockFetch);

    await addRuleEntry("A", "r1");
    expect(mockFetch.mock.calls[0]?.[1]).toMatchObject({
      method: "POST",
      headers: { "Content-Type": "application/json", "If-Match": "r1" },
    });

    await expect(updateRuleEntry("rule_1", { text: "B" }, "r1")).rejects.toMatchObject({
      name: "ApiError",
      status: 412,
      message: "规则已被其他会话更新，请核对最新内容后再保存。",
    });
    expect(mockFetch.mock.calls[1]?.[1]).toMatchObject({
      method: "PATCH",
      headers: { "Content-Type": "application/json", "If-Match": "r1" },
    });

    await deleteRuleEntry("rule_1", "r2");
    expect(mockFetch.mock.calls[2]?.[1]).toMatchObject({
      method: "DELETE",
      headers: { "If-Match": "r2" },
    });
  });
});
