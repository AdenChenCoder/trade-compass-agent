import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Account, AccountKind, PortfolioResponse } from "@/lib/types";
import { fetchAccounts, fetchBuyQuantityStep, fetchPortfolio, postTrade } from "@/lib/workbench-api";
import { PortfolioPage } from "./PortfolioPage";

vi.mock("@/components/portfolio/AutonomousTradingControl", () => ({
  AutonomousTradingControl: () => null,
}));
vi.mock("@/lib/workbench-api", () => ({
  fetchAccounts: vi.fn(),
  fetchBuyQuantityStep: vi.fn(),
  fetchPortfolio: vi.fn(() => new Promise(() => {})),
  createAccount: vi.fn(),
  deleteAccount: vi.fn(),
  postTrade: vi.fn(),
  updateAccount: vi.fn(),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | null = null;
let container: HTMLDivElement | null = null;

async function renderWithAccounts(kinds: AccountKind[]) {
  vi.mocked(fetchAccounts).mockResolvedValue(kinds.map((kind) => ({
    id: kind,
    kind,
    name: kind,
    capital: 100_000,
  })) as Account[]);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root?.render(<QueryClientProvider client={queryClient}><PortfolioPage /></QueryClientProvider>);
  });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  return container;
}

afterEach(async () => {
  if (root) await act(async () => root?.unmount());
  container?.remove();
  root = null;
  container = null;
  vi.mocked(fetchAccounts).mockReset();
  vi.mocked(fetchPortfolio).mockReset();
  vi.mocked(fetchPortfolio).mockImplementation(() => new Promise(() => {}));
  vi.mocked(postTrade).mockReset();
});

describe("account creation choices", () => {
  it("offers only unused kinds and selects the first available kind", async () => {
    const view = await renderWithAccounts(["short_stock", "etf_rotation", "mid_term"]);
    const create = Array.from(view.querySelectorAll("button")).find((button) => button.textContent?.includes("新建账户"));
    expect(create?.disabled).toBe(false);
    await act(async () => { create?.click(); });
    const select = view.querySelector<HTMLSelectElement>("select");
    expect(select?.value).toBe("long_term");
    expect(Array.from(select?.options ?? []).map((option) => option.value)).toEqual(["long_term", "mixed"]);
  });

  it("does not open a form when every kind already exists", async () => {
    const view = await renderWithAccounts(["short_stock", "etf_rotation", "mid_term", "long_term", "mixed"]);
    const create = Array.from(view.querySelectorAll("button")).find((button) => button.textContent?.includes("已创建全部类型账户"));
    expect(create?.disabled).toBe(true);
    expect(view.querySelector("select")).toBeNull();
  });
});

describe("trade form account selection and submission", () => {
  it("increments buy lots and keeps a trade draft unassigned until a replacement account is chosen", async () => {
    window.matchMedia = vi.fn().mockReturnValue({ matches: true });
    Element.prototype.scrollIntoView = vi.fn();
    vi.mocked(fetchAccounts).mockResolvedValue([
      { id: "acct-etf", kind: "etf_rotation", name: "ETF 轮动", description: "", capital: 100_000, used: 0, utilization_pct: 0, created_at: "2026-01-01T00:00:00Z" },
      { id: "acct-mid", kind: "mid_term", name: "主升波段仓", description: "", capital: 200_000, used: 10_000, utilization_pct: 5, created_at: "2026-01-01T00:00:00Z" },
    ]);
    vi.mocked(fetchPortfolio).mockResolvedValue({
      accounts: [],
      positions_by_account: {
        short_stock: [],
        etf_rotation: [],
        mid_term: [
          { symbol: "600519", name: "贵州茅台", account: "mid_term", quantity: 100, avg_cost: 1500, last_price: 1550, market_value: 155000, unrealized_pnl: 5000, pnl_pct: 3.33 },
        ],
        long_term: [],
        mixed: [],
      },
      trades: [],
      realized_trades: [],
      costs: { commission_rate: 0.00025, min_commission: 5, stamp_duty_rate: 0.0005, transfer_fee_rate: 0.00001, slippage_bps: 2, min_lot_size: 100, price_limit_pct: 0.1, st_price_limit_pct: 0.05 },
    } satisfies PortfolioResponse);
    vi.mocked(postTrade).mockResolvedValue({} as never);

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () => {
      root?.render(<QueryClientProvider client={queryClient}><PortfolioPage /></QueryClientProvider>);
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 25)); });

    const tradeForm = container.querySelector("#trade-form")!;
    expect(tradeForm.textContent).toContain("科创板和北交所可逐股增减");
    expect(tradeForm.textContent).toContain("可手动输入任意正整数");
    expect(tradeForm.querySelector<HTMLInputElement>("#trade-symbol")?.placeholder).toBe("例如 600519");
    expect(tradeForm.textContent).not.toContain("其他标的按各自交易规则校验");

    const tradeAccountSelect = container.querySelector<HTMLSelectElement>("#trade-account")!;
    expect(Array.from(tradeAccountSelect.options).map((o) => ({ value: o.value, text: o.textContent }))).toEqual([
      { value: "", text: "请选择账户" },
      { value: "acct-etf", text: "ETF 轮动" },
      { value: "acct-mid", text: "主升波段仓（中线）" },
    ]);
    expect(tradeAccountSelect.value).toBe("acct-etf");

    vi.mocked(fetchBuyQuantityStep).mockResolvedValue({ minimum: 100, step: 100 });
    const buyButton = container.querySelector<HTMLButtonElement>(".trade-buy")!;
    await act(async () => buyButton.click());
    const increase = () => container!.querySelector<HTMLButtonElement>('[aria-label="增加 100"]');
    await vi.waitFor(async () => { await act(async () => {}); expect(increase()).not.toBeNull(); });
    await act(async () => { increase()!.click(); });
    expect(container.querySelector<HTMLInputElement>("#trade-qty")?.value).toBe("100");
    await act(async () => { increase()!.click(); });
    expect(container.querySelector<HTMLInputElement>("#trade-qty")?.value).toBe("200");

    const sellButton = container.querySelector<HTMLButtonElement>(".trade-sell")!;
    await act(async () => { sellButton.click(); });
    expect(tradeAccountSelect.value).toBe("acct-mid");

    const current = queryClient.getQueryData<Account[]>(["accounts"])!;
    await act(async () => queryClient.setQueryData(["accounts"], current.filter(account => account.id !== "acct-mid")));
    const blocked = container.querySelector<HTMLButtonElement>("#trade-form button[type='submit']")!;
    await vi.waitFor(async () => { await act(async () => {}); expect(blocked.disabled).toBe(true); });
    expect(tradeAccountSelect.value).toBe("");
    expect(container.querySelector<HTMLInputElement>("#trade-symbol")?.value).toBe("600519");
    await act(async () => blocked.click());
    expect(postTrade).not.toHaveBeenCalled();

    await act(async () => queryClient.setQueryData(["accounts"], [...current.slice(0, 1), { ...current[1], id: "acct-mid-new" }]));
    await vi.waitFor(async () => { await act(async () => {}); expect(tradeAccountSelect.options).toHaveLength(3); });
    expect(blocked.disabled).toBe(true);
    await act(async () => {
      tradeAccountSelect.value = "acct-mid-new";
      tradeAccountSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });

    const submitButton = container.querySelector<HTMLButtonElement>("#trade-form button[type='submit']")!;
    await act(async () => { submitButton.click(); });
    expect(postTrade).toHaveBeenCalledTimes(1);
    expect(vi.mocked(postTrade).mock.calls[0]?.[0]).toEqual({
      symbol: "600519",
      account: "mid_term",
      expected_account_id: "acct-mid-new",
      side: "sell",
      quantity: 100,
      price: 1550,
    });
  });

  it("orders open positions and realized trades newest-to-oldest", async () => {
    vi.mocked(fetchAccounts).mockResolvedValue([
      { id: "acct-short", kind: "short_stock", name: "短线股票", description: "", capital: 300_000, used: 50_000, utilization_pct: 16.7, created_at: "2026-01-01T00:00:00Z" },
    ]);
    vi.mocked(fetchPortfolio).mockResolvedValue({
      accounts: [],
      positions_by_account: {
        short_stock: [
          { symbol: "000001", name: "平安银行", account: "short_stock", quantity: 1000, avg_cost: 10, last_price: 10.5, market_value: 10500, unrealized_pnl: 500, opened_at: "2026-10-01T09:35:00Z" },
          { symbol: "300750", name: "宁德时代", account: "short_stock", quantity: 100, avg_cost: 210, last_price: 220, market_value: 22000, unrealized_pnl: 1000, opened_at: "2026-12-06T09:45:00Z" },
        ],
        etf_rotation: [],
        mid_term: [],
        long_term: [],
        mixed: [],
      },
      trades: [],
      realized_trades: [
        { account: "short_stock", symbol: "600036", quantity: 500, entry_price: 32, exit_price: 34, pnl: 980, fees: 20, opened_at: "2026-10-01T09:30:00Z", closed_at: "2026-10-10T14:50:00Z" },
        { account: "short_stock", symbol: "600519", quantity: 100, entry_price: 1500, exit_price: 1560, pnl: 5900, fees: 100, opened_at: "2026-12-01T09:30:00Z", closed_at: "2026-12-06T14:50:00Z" },
      ],
      costs: { commission_rate: 0.00025, min_commission: 5, stamp_duty_rate: 0.0005, transfer_fee_rate: 0.00001, slippage_bps: 2, min_lot_size: 100, price_limit_pct: 0.1, st_price_limit_pct: 0.05 },
    } satisfies PortfolioResponse);

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () => {
      root?.render(<QueryClientProvider client={queryClient}><PortfolioPage /></QueryClientProvider>);
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 25)); });

    const tables = container.querySelectorAll("table");
    const positionSymbols = Array.from(tables[0].querySelectorAll("tbody tr td:nth-child(2) .font-mono")).map(el => el.textContent);
    expect(positionSymbols).toEqual(["300750", "000001"]);

    const realizedSymbols = Array.from(tables[1].querySelectorAll("tbody tr td:nth-child(2)")).map(el => el.textContent);
    expect(realizedSymbols).toEqual(["600519", "600036"]);
  });
});
