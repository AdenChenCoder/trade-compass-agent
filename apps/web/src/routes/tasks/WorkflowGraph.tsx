import { useEffect, useId, useRef, useState, type CSSProperties } from "react";
import { Bot, GitBranch, Wrench } from "lucide-react";
import { workflowStatus, type WorkflowNode } from "@/lib/task-workspace-api";

type Edge = { from: string; to: string; path: string };

export function WorkflowGraph({
  nodes,
  selected,
  onSelect,
}: {
  nodes: WorkflowNode[];
  selected: string;
  onSelect: (id: string) => void;
}) {
  const container = useRef<HTMLDivElement>(null);
  const [edges, setEdges] = useState<Edge[]>([]);
  const marker = useId().replace(/:/g, "");
  const positions = new Map<string, { column: number; row: number }>();
  const rows = new Map<number, number>();
  function position(node: WorkflowNode): { column: number; row: number } {
    const existing = positions.get(node.id);
    if (existing) return existing;
    const dependencies = nodes.filter((item) => node.depends_on.includes(item.id));
    const column = dependencies.length
      ? Math.max(...dependencies.map((item) => position(item).column)) + 1
      : 1;
    const row = (rows.get(column) ?? 0) + 1;
    rows.set(column, row);
    const result = { column, row };
    positions.set(node.id, result);
    return result;
  }
  nodes.forEach(position);
  const columns = Math.max(1, ...[...positions.values()].map((item) => item.column));
  const maxRows = Math.max(1, ...rows.values());

  useEffect(() => {
    const surface = container.current;
    if (!surface) return;
    function measure() {
      if (!surface) return;
      const bounds = surface.getBoundingClientRect();
      const buttons = new Map(
        [...surface.querySelectorAll<HTMLButtonElement>("[data-node]")].map((button) => [
          button.dataset.node,
          button,
        ]),
      );
      const paths: Edge[] = [];
      for (const node of nodes) {
        const target = buttons.get(node.id)?.getBoundingClientRect();
        if (!target) continue;
        for (const dependency of node.depends_on) {
          const source = buttons.get(dependency)?.getBoundingClientRect();
          if (!source) continue;
          const x1 = source.right - bounds.left;
          const y1 = source.top + source.height / 2 - bounds.top;
          const x2 = target.left - bounds.left;
          const y2 = target.top + target.height / 2 - bounds.top;
          const mid = x2 - 14;
          const laneY = Math.max(source.bottom, target.bottom) - bounds.top + 12;
          const path =
            target.left > source.right
              ? Math.abs(y1 - y2) < 2
                ? `M${x1},${y1} H${x2}`
                : `M${x1},${y1} H${x1 + 12} V${laneY} H${mid} V${y2} H${x2}`
              : `M${source.left + source.width / 2 - bounds.left},${source.bottom - bounds.top} V${target.top - bounds.top - 12} H${target.left + target.width / 2 - bounds.left} V${target.top - bounds.top}`;
          paths.push({ from: dependency, to: node.id, path });
        }
      }
      setEdges(paths);
    }
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(surface);
    return () => observer.disconnect();
  }, [nodes]);

  return (
    <div className="task-flow-scroll" role="region" aria-label="任务流程" tabIndex={0}>
      <div
        className="task-flow"
        ref={container}
        style={{ "--flow-columns": columns, "--flow-rows": maxRows } as CSSProperties}
      >
        <svg className="task-flow-edges" aria-hidden="true">
          <defs>
            <marker id={marker} markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto">
              <path d="M1 1 L6 3.5 L1 6" fill="none" stroke="currentColor" />
            </marker>
          </defs>
          {edges.map((edge) => (
            <path
              key={`${edge.from}-${edge.to}`}
              d={edge.path}
              fill="none"
              markerEnd={`url(#${marker})`}
            />
          ))}
        </svg>
        {nodes.map((node) => {
          const { column, row } = positions.get(node.id)!;
          const Icon =
            node.participant.kind === "tool"
              ? Wrench
              : node.participant.kind === "workflow"
                ? GitBranch
                : Bot;
          return (
            <button
              key={node.id}
              type="button"
              className="task-flow-node"
              data-node={node.id}
              data-status={node.status}
              aria-pressed={selected === node.id}
              aria-label={`${node.name} · ${node.participant.name} · ${workflowStatus(node.status)}`}
              onClick={() => onSelect(node.id)}
              style={{ gridColumn: column, gridRow: row }}
            >
              <span className="task-node-person">
                <Icon size={15} aria-hidden="true" />
                <span className="task-node-person-name">{node.participant.name}</span>
              </span>
              <strong>{node.name}</strong>
              <span className="task-state" data-status={node.status}>
                {workflowStatus(node.status)}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
