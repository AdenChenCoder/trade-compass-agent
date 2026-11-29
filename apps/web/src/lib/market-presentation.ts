export function getPnlClassName(value: number | null | undefined): string {
  return value != null && value > 0 ? "market-up" : value != null && value < 0 ? "market-down" : "text-muted-foreground";
}

export function positivePrefix(value: number): string {
  return value > 0 ? "+" : "";
}
