import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ChevronRight } from "lucide-react";
import { botApi, type Bot, type TaskContext } from "@/lib/bot-api";
import { QueryNotice } from "@/components/layout/WorkspaceState";

export function TaskBotDiscussion({ context }: { context: TaskContext }) {
  const [selected, setSelected] = useState("");
  const query = useQuery({
    queryKey: ["bots", "list"],
    queryFn: ({ signal }) => botApi<{ bots: Bot[] }>("", "GET", undefined, signal),
  });
  if (query.isPending)
    return (
      <p className="task-secondary" role="status">
        正在读取 Bot…
      </p>
    );
  if (query.error)
    return (
      <QueryNotice title="无法读取 Bot" error={query.error} retry={() => void query.refetch()} />
    );
  const bots = query.data?.bots.filter((bot) => bot.lifecycle !== "archived") ?? [];
  if (!bots.length)
    return (
      <Link className="task-text-link" to="/bots">
        创建 Bot，继续讨论这项工作 <ChevronRight size={14} />
      </Link>
    );
  const params = new URLSearchParams({
    task_job: context.job_id,
    task_run: context.run_id,
    task_step: context.step_id,
  });
  const available = bots.some((bot) => bot.id === selected);
  return (
    <div className="task-bot-discussion">
      <label>
        讨论这项工作
        <select
          aria-label="选择讨论本次工作的 Bot"
          value={available ? selected : ""}
          onChange={(event) => setSelected(event.target.value)}
        >
          <option value="">选择 Bot</option>
          {bots.map((bot) => (
            <option key={bot.id} value={bot.id}>
              {bot.spec.name}
            </option>
          ))}
        </select>
      </label>
      {available ? (
        <Link className="task-text-link" to={`/bots/${selected}?${params}`}>
          询问这位 Bot <ChevronRight size={14} />
        </Link>
      ) : null}
    </div>
  );
}
