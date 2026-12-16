export interface ActivityEntry {
  id: string;
  label: string;
  status: "running" | "ok" | "error" | "partial" | "stopped" | "unknown";
  duration_ms?: number;
  result_summary?: string;
}

export interface TurnActivity {
  turn_id: string;
  revision: number;
  entries: ActivityEntry[];
  phase: string | null;
  phase_kind?: string | null;
  data_insufficient?: boolean;
  outcome: "running" | "done" | "partial" | "failed" | "stopped";
}
