export type TimestampInput = string | number | null | undefined;

export function parseTimestampMs(value: TimestampInput): number | null {
  if (typeof value === "number") {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  const parsed = Date.parse(trimmed);
  return Number.isNaN(parsed) ? null : parsed;
}

export function latestTimestampMs(...candidates: TimestampInput[]): number | null {
  let latest: number | null = null;
  for (const candidate of candidates) {
    const ms = parseTimestampMs(candidate);
    if (ms !== null && (latest === null || ms > latest)) {
      latest = ms;
    }
  }
  return latest;
}

export function compareTimestampDesc(first: TimestampInput, second: TimestampInput): number {
  const firstMs = parseTimestampMs(first);
  const secondMs = parseTimestampMs(second);
  if (firstMs !== null && secondMs !== null) {
    return secondMs - firstMs;
  }
  if (firstMs !== null) return -1;
  if (secondMs !== null) return 1;
  return 0;
}

export type RecencyTieBreak<T> =
  | "preserve-index"
  | "reverse-index"
  | ((first: T, second: T) => number);

export function sortByRecency<T>(
  items: readonly T[],
  getTimestamp: (item: T) => TimestampInput,
  options?: { tieBreak?: RecencyTieBreak<T> },
): T[] {
  if (items.length <= 1) return [...items];
  const tieBreak = options?.tieBreak ?? "preserve-index";
  return items
    .map((item, index) => ({
      item,
      index,
      time: parseTimestampMs(getTimestamp(item)),
    }))
    .sort((a, b) => {
      if (a.time !== null && b.time !== null && a.time !== b.time) {
        return b.time - a.time;
      }
      if (a.time !== null && b.time === null) return -1;
      if (a.time === null && b.time !== null) return 1;
      if (typeof tieBreak === "function") {
        const custom = tieBreak(a.item, b.item);
        if (custom !== 0) return custom;
      } else if (tieBreak === "reverse-index") {
        return b.index - a.index;
      }
      return a.index - b.index;
    })
    .map((entry) => entry.item);
}
