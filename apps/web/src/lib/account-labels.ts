import type { AccountKind } from "./types";

export const ACCOUNT_KIND_OPTIONS: { value: AccountKind; label: string }[] = [
  { value: "short_stock", label: "短线股票" },
  { value: "etf_rotation", label: "ETF 轮动" },
  { value: "mid_term", label: "中线" },
  { value: "long_term", label: "长线" },
  { value: "mixed", label: "混合" },
];

export function accountKindLabel(kind: string) {
  return ACCOUNT_KIND_OPTIONS.find(option => option.value === kind)?.label ?? kind;
}
