import { ApiError } from "@/lib/agent-api";
import { ConfirmButton } from "@/components/ui/ConfirmButton";
import { getPnlClassName, positivePrefix } from "@/lib/market-presentation";
import { accountKindLabel, ACCOUNT_KIND_OPTIONS } from "@/lib/account-labels";
import { latestTimestampMs, sortByRecency } from "@/lib/recency";
import { EmptyState, QueryNotice } from "@/components/layout/WorkspaceState";
import { PageHeading } from "@/components/layout/PageHeading";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Briefcase, Loader2, Pencil, PlusCircle, Trash2, X } from "lucide-react";
import { toast } from "sonner";
import { AutonomousTradingControl } from "@/components/portfolio/AutonomousTradingControl";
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
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { Account, AccountKind, TradeSide } from "@/lib/types";
import {
  createAccount,
  deleteAccount,
  fetchAccounts,
  fetchBuyQuantityStep,
  fetchPortfolio,
  postTrade,
  updateAccount,
} from "@/lib/workbench-api";

function isMarketHours(): boolean {
  const now = new Date();
  const day = now.getDay();
  if (day === 0 || day === 6) return false;
  const h = now.getHours();
  const m = now.getMinutes();
  const t = h * 60 + m;
  return t >= 9 * 60 + 30 && t <= 15 * 60;
}

function formatMoney(value: number): string {
  return value.toLocaleString("zh-CN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
}

function formatPct(value: number): string {
  return `${(value * 100).toFixed(1)}%`;
}

function formatTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatPnl(value: number): string {
  return positivePrefix(value) + formatMoney(value);
}

function focusTradeForm() {
  const quantity = document.getElementById("trade-qty");
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  quantity?.focus({ preventScroll: true });
  document.getElementById("trade-form")?.scrollIntoView({ behavior: reduceMotion ? "instant" : "smooth", block: "center" });
}

const selectClassName =
  "flex h-10 w-full rounded-md border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2";

export function PortfolioPage() {
  const queryClient = useQueryClient();

  const accountsQuery = useQuery({
    queryKey: ["accounts"],
    queryFn: fetchAccounts,
    refetchInterval: isMarketHours() ? 30_000 : false,
  });

  const portfolioQuery = useQuery({
    queryKey: ["portfolio"],
    queryFn: fetchPortfolio,
    refetchInterval: isMarketHours() ? 30_000 : false,
  });

  const accounts: Account[] = accountsQuery.data ?? [];
  const availableAccountKinds = ACCOUNT_KIND_OPTIONS.filter(
    (option) => !accounts.some((account) => account.kind === option.value),
  );

  // Account management state
  const [showCreateForm, setShowCreateForm] = useState(false);
  const [editingAccount, setEditingAccount] = useState<Account | null>(null);
  const [selectedAccountId, setSelectedAccountId] = useState<string | null>(null);
  const [newAccount, setNewAccount] = useState({ kind: "short_stock" as AccountKind, name: "", description: "", capital: "" });
  const [editForm, setEditForm] = useState({ name: "", description: "", capital: "" });

  // Trade form state
  const [symbol, setSymbol] = useState("");
  const [tradeAccountId, setTradeAccountId] = useState<string | null>(null);
  const [side, setSide] = useState<TradeSide>("buy");
  const [quantity, setQuantity] = useState("");
  const [price, setPrice] = useState("");
  const [accountChanged, setAccountChanged] = useState(false);

  useEffect(() => {
    if (tradeAccountId !== null || !accountsQuery.data?.length) return;
    const preferred = accountsQuery.data.find(account => account.kind === "short_stock") ?? accountsQuery.data[0];
    setTradeAccountId(preferred.id);
  }, [accountsQuery.data, tradeAccountId]);

  const tradeAccount = accounts.find(account => account.id === tradeAccountId);
  const tradeSymbol = symbol.trim();
  const quantityStep = useQuery({
    queryKey: ["buy-quantity-step", tradeSymbol],
    queryFn: ({ signal }) => fetchBuyQuantityStep(tradeSymbol, signal),
    enabled: side === "buy" && /\d{6}/.test(tradeSymbol),
    retry: false,
    staleTime: Infinity,
  });
  const parsedQuantity = Number(quantity);
  const validQuantity = Number.isSafeInteger(parsedQuantity) && parsedQuantity > 0;
  const validPrice = Number.isFinite(Number(price)) && Number(price) > 0;

  function chooseTradeAccount(id: string) {
    setTradeAccountId(id);
    setAccountChanged(false);
  }

  function prefillTradeAccount(kind: AccountKind) {
    const selected = accounts.find(account => account.kind === kind);
    if (!selected) {
      toast.error("无法找到该持仓的成交账户");
      return false;
    }
    chooseTradeAccount(selected.id);
    return true;
  }

  function adjustBuyQuantity(direction: 1 | -1) {
    const rules = quantityStep.data;
    if (!rules) return;
    const next = validQuantity ? parsedQuantity + direction * rules.step : rules.minimum;
    setQuantity(String(Math.max(rules.minimum, next)));
  }

  const createMutation = useMutation({
    mutationFn: createAccount,
    onSuccess: () => {
      toast.success("账户已创建");
      void queryClient.invalidateQueries({ queryKey: ["accounts"] });
      setShowCreateForm(false);
      setNewAccount({ kind: "short_stock", name: "", description: "", capital: "" });
    },
    onError: (err: Error) => toast.error(err.message),
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, ...body }: { id: string; name?: string; description?: string; capital?: number }) =>
      updateAccount(id, body),
    onSuccess: () => {
      toast.success("账户已更新");
      void queryClient.invalidateQueries({ queryKey: ["accounts"] });
      setEditingAccount(null);
    },
    onError: (err: Error) => toast.error(err.message),
  });

  const deleteMutation = useMutation({
    mutationFn: deleteAccount,
    onSuccess: () => {
      toast.success("账户已删除");
      void queryClient.invalidateQueries({ queryKey: ["accounts"] });
      if (selectedAccountId) setSelectedAccountId(null);
    },
    onError: (err: Error) => toast.error(err.message),
  });

  const tradeMutation = useMutation({
    mutationFn: postTrade,
    onSuccess: () => {
      toast.success("模拟成交已记录");
      void queryClient.invalidateQueries({ queryKey: ["portfolio"] });
      void queryClient.invalidateQueries({ queryKey: ["accounts"] });
      setSymbol("");
      setQuantity("");
      setPrice("");
    },
    onError: (err: Error) => {
      if (err instanceof ApiError && err.status === 409) {
        setAccountChanged(true);
        void queryClient.invalidateQueries({ queryKey: ["accounts"] });
      }
      toast.error(err.message || "提交失败");
    },
  });

  const handleCreateSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!newAccount.name.trim()) { toast.error("请输入账户名"); return; }
    if (!createKind) { toast.error("没有可创建的账户类型"); return; }
    createMutation.mutate({
      kind: createKind,
      name: newAccount.name.trim(),
      description: newAccount.description,
      capital: Number(newAccount.capital) || 0,
    });
  };

  const handleEditSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!editingAccount) return;
    updateMutation.mutate({
      id: editingAccount.id,
      name: editForm.name || undefined,
      description: editForm.description || undefined,
      capital: editForm.capital ? Number(editForm.capital) : undefined,
    });
  };

  const handleTradeSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    if (!tradeSymbol) { toast.error("请输入代码"); return; }
    if (!tradeAccount || accountChanged) { toast.error("请选择成交账户"); return; }
    if (!validQuantity) { toast.error("请输入正整数数量"); return; }
    if (!validPrice) { toast.error("请输入有效价格"); return; }
    if (tradeMutation.isPending) return;
    tradeMutation.mutate({ symbol: tradeSymbol, account: tradeAccount.kind, expected_account_id: tradeAccount.id,
      side, quantity: parsedQuantity, price: Number(price) });
  };

  const createKind = availableAccountKinds.some((option) => option.value === newAccount.kind)
    ? newAccount.kind
    : availableAccountKinds[0]?.value;
  const accountLabel = (id: string) => accounts.find((a) => a.id === id || a.kind === id)?.name ?? id;

  const data = portfolioQuery.data;
  const accountKinds = accounts.map((a) => a.kind) as AccountKind[];
  const allPositions = data
    ? accountKinds.flatMap((acct) =>
        (data.positions_by_account[acct] ?? []).map((pos) => ({ ...pos, account: acct })),
      )
    : [];

  const filteredPositions = sortByRecency(
    selectedAccountId
      ? allPositions.filter((p) => {
          const acct = accounts.find((a) => a.id === selectedAccountId);
          return acct && p.account === acct.kind;
        })
      : allPositions,
    (pos) => pos.opened_at,
    { tieBreak: "reverse-index" },
  );
  const realizedTrades = data
    ? sortByRecency(
        data.realized_trades,
        (trade) => latestTimestampMs(trade.closed_at, trade.opened_at),
        { tieBreak: "reverse-index" },
      )
    : [];

  return (
    <div className="workspace-page portfolio-page">
      <div className="page-container">
        <PageHeading icon={Briefcase} title="模拟持仓" description={<>{isMarketHours() && <span className="ml-2 text-emerald-600 dark:text-emerald-400">● 盘中自动刷新</span>}</>} actions={
          <Button size="sm" variant="outline"
            disabled={accountsQuery.isLoading || !!accountsQuery.error || availableAccountKinds.length === 0}
            onClick={() => {
              setNewAccount({ kind: availableAccountKinds[0].value, name: "", description: "", capital: "" });
              setShowCreateForm(true);
            }}>
            <PlusCircle className="mr-1 h-4 w-4" />
            {availableAccountKinds.length === 0 && !accountsQuery.isLoading && !accountsQuery.error
              ? "已创建全部类型账户" : "新建账户"}
          </Button>
        } />

        <AutonomousTradingControl />

        {portfolioQuery.error ? <QueryNotice title="无法加载持仓" error={portfolioQuery.error} retry={() => void portfolioQuery.refetch()} /> : null}

        {/* Create account form */}
        {showCreateForm && (
          <Card>
            <CardHeader className="pb-3">
              <div className="flex items-center justify-between">
                <CardTitle className="text-base">新建账户</CardTitle>
                <Button size="icon" variant="ghost" onClick={() => setShowCreateForm(false)} aria-label="关闭新建账户">
                  <X className="h-4 w-4" />
                </Button>
              </div>
            </CardHeader>
            <CardContent>
              <form onSubmit={handleCreateSubmit} className="account-form grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
                <div className="space-y-1">
                  <label htmlFor="create-account-kind" className="text-xs font-medium text-muted-foreground">类型</label>
                  <select id="create-account-kind"
                    className={selectClassName}
                    value={createKind ?? ""}
                    onChange={(e) => setNewAccount({ ...newAccount, kind: e.target.value as AccountKind })}
                  >
                    {availableAccountKinds.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                  </select>
                </div>
                <div className="space-y-1">
                  <label htmlFor="create-account-name" className="text-xs font-medium text-muted-foreground">名称</label>
                  <Input id="create-account-name" placeholder="我的账户" value={newAccount.name} onChange={(e) => setNewAccount({ ...newAccount, name: e.target.value })} />
                </div>
                <div className="space-y-1">
                  <label htmlFor="create-account-description" className="text-xs font-medium text-muted-foreground">描述</label>
                  <Input id="create-account-description" placeholder="可选" value={newAccount.description} onChange={(e) => setNewAccount({ ...newAccount, description: e.target.value })} />
                </div>
                <div className="space-y-1">
                  <label htmlFor="create-account-capital" className="text-xs font-medium text-muted-foreground">初始资金（元）</label>
                  <Input id="create-account-capital" type="number" min={0} step={10000} placeholder="300000" value={newAccount.capital} onChange={(e) => setNewAccount({ ...newAccount, capital: e.target.value })} />
                </div>
                <div className="flex items-end">
                  <Button type="submit" className="w-full" disabled={createMutation.isPending || !createKind}>
                    {createMutation.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : "创建"}
                  </Button>
                </div>
              </form>
            </CardContent>
          </Card>
        )}

        {/* Edit account form */}
        {editingAccount && (
          <Card>
            <CardHeader className="pb-3">
              <div className="flex items-center justify-between">
                <CardTitle className="text-base">编辑账户：{editingAccount.name}</CardTitle>
                <Button size="icon" variant="ghost" onClick={() => setEditingAccount(null)} aria-label="关闭编辑账户">
                  <X className="h-4 w-4" />
                </Button>
              </div>
            </CardHeader>
            <CardContent>
              <form onSubmit={handleEditSubmit} className="account-form grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <div className="space-y-1">
                  <label htmlFor="edit-account-name" className="text-xs font-medium text-muted-foreground">名称</label>
                  <Input id="edit-account-name" value={editForm.name} onChange={(e) => setEditForm({ ...editForm, name: e.target.value })} />
                </div>
                <div className="space-y-1">
                  <label htmlFor="edit-account-description" className="text-xs font-medium text-muted-foreground">描述</label>
                  <Input id="edit-account-description" value={editForm.description} onChange={(e) => setEditForm({ ...editForm, description: e.target.value })} />
                </div>
                <div className="space-y-1">
                  <label htmlFor="edit-account-capital" className="text-xs font-medium text-muted-foreground">账户资金（元）</label>
                  <Input id="edit-account-capital" type="number" min={0} step={10000} value={editForm.capital} onChange={(e) => setEditForm({ ...editForm, capital: e.target.value })} />
                </div>
                <div className="flex items-end">
                  <Button type="submit" className="w-full" disabled={updateMutation.isPending}>
                    {updateMutation.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : "保存"}
                  </Button>
                </div>
              </form>
            </CardContent>
          </Card>
        )}

        {data && (
          <>
            <div className="account-filter-heading"><h2>投资账户</h2>{selectedAccountId ? <Button variant="outline" size="sm" onClick={() => setSelectedAccountId(null)}>查看全部账户</Button> : <span className="text-xs text-muted-foreground">选择账户查看持仓</span>}</div>
            <div className="account-grid grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
              {accounts.map((acct) => {
                const summary = data.accounts.find((s) => s.account === acct.kind);
                const isSelected = selectedAccountId === acct.id;
                return (
                  <Card
                    key={acct.id}
                    className="account-card"
                    data-selected={isSelected}
                  >
                    <CardHeader className="account-select-area pb-2">
                      <button type="button" className="account-card-button" aria-label={`筛选账户：${acct.name}`} aria-pressed={isSelected} onClick={() => setSelectedAccountId(isSelected ? null : acct.id)} />
                      <div className="flex items-start justify-between">
                        <div>
                          <CardTitle className="flex items-center gap-2 text-base">
                            {acct.name}
                            <NewBadge createdAt={acct.created_at} />
                          </CardTitle>
                          <CardDescription className="font-mono text-xs">
                            {accountKindLabel(acct.kind)}
                          </CardDescription>

                        </div>
                        <div className="account-card-controls flex gap-1">
                          <Button
                            size="icon"
                            variant="ghost"
                            className="h-7 w-7"
                            onClick={() => {
                              setEditingAccount(acct);
                              setEditForm({ name: acct.name, description: acct.description, capital: String(acct.capital) });
                            }}
                          >
                            <Pencil className="h-3 w-3" /><span className="sr-only">编辑账户 {acct.name}</span>
                          </Button>
                          <ConfirmButton
                            size="icon"
                            variant="ghost"
                            className="h-8 w-8 text-destructive hover:text-destructive"
                            title={`删除账户「${acct.name}」？`}
                            description="账户将从列表中移除。有持仓的账户无法删除。"
                            confirmLabel="删除账户"
                            disabled={deleteMutation.isPending}
                            onConfirm={() => deleteMutation.mutate(acct.id)}
                          >
                            <Trash2 className="h-3 w-3" /><span className="sr-only">删除账户 {acct.name}</span>
                          </ConfirmButton>
                        </div>
                      </div>
                      {acct.description && (
                        <p className="text-xs text-muted-foreground mt-1">{acct.description}</p>
                      )}
                      <div className="account-balance"><span>可用资金</span>{typeof acct.available_cash === "number" ? <strong>{formatMoney(acct.available_cash)}</strong> : <p className="text-sm text-muted-foreground">{acct.cash_error ?? "可用资金暂不可用"}</p>}<small>账户资金 {formatMoney(acct.capital)}</small></div>
                    </CardHeader>
                    <details className="account-detail account-card-controls"><summary><span>持仓 {summary?.position_count ?? 0} · 市值 {formatMoney(summary?.market_value ?? 0)}</span><span>明细</span></summary><CardContent className="account-stat-list text-sm">
                      <div className="flex justify-between">
                        <span className="text-muted-foreground">持仓数</span>
                        <span>{summary?.position_count ?? 0}</span>
                      </div>
                      <div className="flex justify-between">
                        <span className="text-muted-foreground">市值 / 利用率</span>
                        <span>
                          {formatMoney(summary?.market_value ?? 0)}
                          {acct.capital > 0 && (
                            <span className="ml-1 text-xs text-muted-foreground">
                              ({formatPct((summary?.market_value ?? 0) / acct.capital)})
                            </span>
                          )}
                        </span>
                      </div>
                      <div className="flex justify-between">
                        <span className="text-muted-foreground">未实现盈亏</span>
                        <span className={getPnlClassName(summary?.unrealized_pnl ?? 0)}>
                          {formatPnl(summary?.unrealized_pnl ?? 0)}
                          {(summary?.cost_basis ?? 0) > 0 && (
                            <span className="ml-1 text-xs">
                              ({positivePrefix(summary?.unrealized_pnl ?? 0)}{((summary?.unrealized_pnl ?? 0) / (summary?.cost_basis ?? 1) * 100).toFixed(2)}%)
                            </span>
                          )}
                        </span>
                      </div>
                      <div className="flex justify-between">
                        <span className="text-muted-foreground">已实现盈亏</span>
                        <span className={getPnlClassName(summary?.realized_pnl ?? 0)}>
                          {formatPnl(summary?.realized_pnl ?? 0)}
                          {acct.capital > 0 && (summary?.realized_pnl ?? 0) !== 0 && (
                            <span className="ml-1 text-xs">
                              ({positivePrefix(summary?.realized_pnl ?? 0)}{((summary?.realized_pnl ?? 0) / acct.capital * 100).toFixed(2)}%)
                            </span>
                          )}
                        </span>
                      </div>
                      <div className="flex justify-between">
                        <span className="text-muted-foreground">总收益</span>
                        {(() => {
                          const total = (summary?.unrealized_pnl ?? 0) + (summary?.realized_pnl ?? 0);
                          return (
                            <span className={getPnlClassName(total)}>
                              {formatPnl(total)}
                              {acct.capital > 0 && <span className="ml-1 text-xs">({positivePrefix(total)}{(total / acct.capital * 100).toFixed(2)}%)</span>}
                            </span>
                          );
                        })()}
                      </div>
                      <div className="flex justify-between text-xs text-muted-foreground">
                        <span>胜率 {formatPct(summary?.win_rate ?? 0)}</span>
                        <span>手续费 {formatMoney(summary?.fees ?? 0)}</span>
                      </div>
                    </CardContent></details>
                  </Card>
                );
              })}
            </div>

            {/* Positions table */}
            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <Briefcase className="h-4 w-4" />
                  {selectedAccountId
                    ? `持仓 — ${accountLabel(accounts.find((a) => a.id === selectedAccountId)?.kind ?? "")}`
                    : "当前持仓（全部）"}
                </CardTitle>
                <CardDescription>
                  {selectedAccountId ? "点击账户卡片取消筛选" : "点击账户卡片可筛选"}
                </CardDescription>
              </CardHeader>
              <CardContent>
                {filteredPositions.length === 0 ? (
                  <EmptyState icon={Briefcase} title="暂无持仓" description={selectedAccountId ? "此账户目前没有持仓，可切换账户查看。" : "持仓会在交易成交后显示在这里。"} />
                ) : (
                  <div className="-mx-6 overflow-x-auto px-6">
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>账户</TableHead>
                          <TableHead>股票</TableHead>
                          <TableHead className="text-right">数量</TableHead>
                          <TableHead className="text-right">成本价</TableHead>
                          <TableHead className="text-right">现价</TableHead>
                          <TableHead className="text-right">市值</TableHead>
                          <TableHead className="text-right">浮盈</TableHead>
                          <TableHead className="text-right">盈亏%</TableHead>
                          <TableHead className="text-right">操作</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {filteredPositions.map((pos) => {
                          const pnlPct = pos.pnl_pct ?? (pos.avg_cost > 0 ? (pos.last_price / pos.avg_cost - 1) * 100 : 0);
                          return (
                            <TableRow key={`${pos.account}-${pos.symbol}`}>
                              <TableCell>
                                <Badge variant="secondary">{accountLabel(pos.account)}</Badge>
                              </TableCell>
                              <TableCell>
                                <div className="flex flex-col">
                                  <div className="flex items-center gap-2">
                                    {pos.name && <span className="text-sm">{pos.name}</span>}
                                    <NewBadge createdAt={pos.opened_at} />
                                  </div>
                                  <span className="font-mono text-xs text-muted-foreground">{pos.symbol}</span>
                                </div>
                              </TableCell>
                              <TableCell className="text-right">{pos.quantity}</TableCell>
                              <TableCell className="text-right">{formatMoney(pos.avg_cost)}</TableCell>
                              <TableCell className="text-right">{formatMoney(pos.last_price)}</TableCell>
                              <TableCell className="text-right">{formatMoney(pos.market_value)}</TableCell>
                              <TableCell className={`text-right ${getPnlClassName(pos.unrealized_pnl)}`}>
                                {formatPnl(pos.unrealized_pnl)}
                              </TableCell>
                              <TableCell className={`text-right ${getPnlClassName(pnlPct)}`}>
                                {positivePrefix(pnlPct)}{pnlPct.toFixed(2)}%
                              </TableCell>
                              <TableCell className="text-right">
                                <div className="flex justify-end gap-1">
                                  <Button
                                    size="sm"
                                    variant="outline"
                                    className="trade-buy h-8 px-2"
                                    onClick={() => {
                                      if (!prefillTradeAccount(pos.account)) return;
                                      setSymbol(pos.symbol);
                                      setSide("buy");
                                      setPrice(String(pos.last_price));
                                      setQuantity("");
                                      focusTradeForm();
                                    }}
                                  >
                                    买入
                                  </Button>
                                  <Button
                                    size="sm"
                                    variant="outline"
                                    className="trade-sell h-8 px-2"
                                    onClick={() => {
                                      if (!prefillTradeAccount(pos.account)) return;
                                      setSymbol(pos.symbol);
                                      setSide("sell");
                                      setPrice(String(pos.last_price));
                                      setQuantity(String(pos.quantity));
                                      focusTradeForm();
                                    }}
                                  >
                                    卖出
                                  </Button>
                                </div>
                              </TableCell>
                            </TableRow>
                          );
                        })}
                      </TableBody>
                    </Table>
                  </div>
                )}
              </CardContent>
            </Card>

            {/* Realized trades */}
            <Card>
              <CardHeader>
                <CardTitle className="text-base">已实现交易</CardTitle>
                <CardDescription>平仓记录（最新平仓在前 · FIFO 匹配）</CardDescription>
              </CardHeader>
              <CardContent>
                {realizedTrades.length === 0 ? (
                  <EmptyState icon={Briefcase} title="暂无已实现交易" description="平仓后可在这里查看收益与费用。" />
                ) : (
                  <div className="-mx-6 overflow-x-auto px-6">
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>账户</TableHead>
                          <TableHead>代码</TableHead>
                          <TableHead className="text-right">数量</TableHead>
                          <TableHead className="text-right">买入</TableHead>
                          <TableHead className="text-right">卖出</TableHead>
                          <TableHead className="text-right">盈亏</TableHead>
                          <TableHead className="text-right">手续费</TableHead>
                          <TableHead>平仓时间</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {realizedTrades.map((trade, index) => (
                          <TableRow key={`${trade.account}-${trade.symbol}-${trade.closed_at}-${index}`}>
                            <TableCell>
                              <Badge variant="outline">{accountLabel(trade.account)}</Badge>
                            </TableCell>
                            <TableCell className="font-mono text-xs">{trade.symbol}</TableCell>
                            <TableCell className="text-right">{trade.quantity}</TableCell>
                            <TableCell className="text-right">{formatMoney(trade.entry_price)}</TableCell>
                            <TableCell className="text-right">{formatMoney(trade.exit_price)}</TableCell>
                            <TableCell className={`text-right ${getPnlClassName(trade.pnl)}`}>
                              {formatPnl(trade.pnl)}
                            </TableCell>
                            <TableCell className="text-right">{formatMoney(trade.fees)}</TableCell>
                            <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                              {formatTime(trade.closed_at)}
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                )}
              </CardContent>
            </Card>

            {/* Trade form */}
            <Card id="trade-form" className="focus-within:ring-2 focus-within:ring-ring">
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <PlusCircle className="h-4 w-4" />
                  记录模拟成交
                </CardTitle>
                <CardDescription>
                  买入增减按钮依标的调整数量，例如主板以 100 股为步长，科创板和北交所可逐股增减。可手动输入任意正整数记录实际成交。
                </CardDescription>
              </CardHeader>
              <CardContent>
                <form onSubmit={handleTradeSubmit} className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6">
                  <div className="space-y-1.5">
                    <label htmlFor="trade-symbol" className="text-xs font-medium text-muted-foreground">代码</label>
                    <Input id="trade-symbol" placeholder="例如 600519" value={symbol} onChange={(e) => setSymbol(e.target.value)} className="font-mono" />
                  </div>
                  <div className="space-y-1.5">
                    <label htmlFor="trade-account" className="text-xs font-medium text-muted-foreground">账户</label>
                    <select id="trade-account" className={selectClassName} value={accountChanged ? "" : tradeAccount?.id ?? ""} onChange={e => chooseTradeAccount(e.target.value)}>
                      <option value="" disabled>请选择账户</option>
                      {accounts.map((acct) => {
                        const kindLabel = accountKindLabel(acct.kind);
                        return (
                          <option key={acct.id} value={acct.id}>
                            {acct.name === kindLabel ? acct.name : `${acct.name}（${kindLabel}）`}
                          </option>
                        );
                      })}
                    </select>
                  </div>
                  <div className="space-y-1.5">
                    <label htmlFor="trade-side" className="text-xs font-medium text-muted-foreground">方向</label>
                    <select id="trade-side" className={selectClassName} value={side} onChange={(e) => setSide(e.target.value as TradeSide)}>
                      <option value="buy">买入</option>
                      <option value="sell">卖出</option>
                    </select>
                  </div>
                  <div className="space-y-1.5">
                    <label htmlFor="trade-qty" className="text-xs font-medium text-muted-foreground">数量（股）</label>
                    <div className="flex items-center gap-1">
                      <Input id="trade-qty" type="number" min={1} step={1} value={quantity}
                        placeholder={side === "buy" && quantityStep.data ? String(quantityStep.data.minimum) : undefined}
                        className={side === "buy" && quantityStep.data ? "[appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none" : undefined}
                        onChange={e => setQuantity(e.target.value)} onKeyDown={event => {
                          if (side !== "buy" || !quantityStep.data || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
                          event.preventDefault();
                          if (event.key === "ArrowUp") adjustBuyQuantity(1);
                          if (event.key === "ArrowDown" && validQuantity && parsedQuantity > quantityStep.data.minimum) adjustBuyQuantity(-1);
                        }} />
                      {side === "buy" && quantityStep.data ? <>
                        <Button type="button" size="sm" variant="outline" disabled={!validQuantity || parsedQuantity <= quantityStep.data.minimum}
                          aria-label={`减少 ${quantityStep.data.step}`} onClick={() => adjustBuyQuantity(-1)}>−</Button>
                        <Button type="button" size="sm" variant="outline"
                          aria-label={`增加 ${quantityStep.data.step}`} onClick={() => adjustBuyQuantity(1)}>+</Button>
                      </> : null}
                    </div>
                  </div>
                  <div className="space-y-1.5">
                    <label htmlFor="trade-price" className="text-xs font-medium text-muted-foreground">成交均价（元）</label>
                    <Input id="trade-price" type="number" min={0} step="0.01" placeholder="10.00" value={price} onChange={(e) => setPrice(e.target.value)} />
                  </div>
                  <div className="flex items-end">
                    <Button type="submit" className="w-full" disabled={tradeMutation.isPending || !tradeAccount || accountChanged}>
                      {tradeMutation.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : "记录成交"}
                    </Button>
                  </div>
                </form>
                {((tradeAccountId !== null && !tradeAccount && accountsQuery.isSuccess) || accountChanged) ? <p role="alert" className="mt-3 text-sm text-destructive">原账户已变更。草稿已保留，请重新选择成交账户。</p> : null}
                {validPrice && validQuantity ? <p className="mt-3 text-sm text-muted-foreground">预估成交金额 {formatMoney(Number(price) * parsedQuantity)} 元（未计费用）</p> : null}
              </CardContent>
            </Card>
          </>
        )}

        {!data && portfolioQuery.isLoading && <Skeleton className="h-48 w-full" />}
      </div>
    </div>
  );
}
