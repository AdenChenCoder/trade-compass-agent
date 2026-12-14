import { describe, expect, it } from "vitest";
import { compareTimestampDesc, latestTimestampMs, parseTimestampMs, sortByRecency } from "./recency";

describe("recency ordering helpers (newest -> oldest)", () => {
  it("parses ISO timestamps, date strings, and ignores empty or invalid strings", () => {
    expect(parseTimestampMs("2026-12-06T08:00:00Z")).toBe(Date.parse("2026-12-06T08:00:00Z"));
    expect(parseTimestampMs("2026-10-20")).toBe(Date.parse("2026-10-20"));
    expect(parseTimestampMs("")).toBeNull();
    expect(parseTimestampMs("   ")).toBeNull();
    expect(parseTimestampMs("not-a-date")).toBeNull();
    expect(parseTimestampMs(null)).toBeNull();
  });

  it("picks the latest valid timestamp among multiple lifecycle timestamps", () => {
    const older = "2026-12-01T01:00:00Z";
    const newer = "2026-12-05T09:30:00Z";
    expect(latestTimestampMs(older, null, newer)).toBe(Date.parse(newer));
    expect(latestTimestampMs(null, undefined, "")).toBeNull();
  });

  it("orders newer timestamps before older timestamps and dated records before undated ones", () => {
    const records = [
      { id: "oldest", at: "2026-11-01T00:00:00Z" },
      { id: "undated", at: "" },
      { id: "newest", at: "2026-12-06T12:00:00Z" },
      { id: "middle", at: "2026-12-02T09:00:00Z" },
    ];
    expect(sortByRecency(records, (item) => item.at).map((item) => item.id)).toEqual([
      "newest",
      "middle",
      "oldest",
      "undated",
    ]);
  });

  it("reverses append-order index on tied or missing timestamps when tieBreak is reverse-index", () => {
    const appended = [
      { id: "first", at: "2026-12-06T00:00:00Z" },
      { id: "second", at: "2026-12-06T00:00:00Z" },
      { id: "legacy-a", at: null },
      { id: "legacy-b", at: null },
    ];
    expect(
      sortByRecency(appended, (item) => item.at, { tieBreak: "reverse-index" }).map((item) => item.id),
    ).toEqual(["second", "first", "legacy-b", "legacy-a"]);
    expect(compareTimestampDesc("2026-12-06T02:00:00Z", "2026-12-06T01:00:00Z")).toBeLessThan(0);
  });
});
