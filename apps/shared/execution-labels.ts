export const executionLabels: Readonly<Record<string, string>> = {
  queued: "排队中",
  running: "执行中",
  ok: "已完成",
  completed: "已完成",
  degraded: "部分完成",
  error: "执行失败",
  failed: "执行失败",
  skipped: "已跳过",
  timed_out: "已超时",
  interrupted: "已中断",
};
