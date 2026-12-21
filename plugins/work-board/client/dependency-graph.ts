import type { BoardGoal } from "../shared/board";
import { goalWork, type WorkNode } from "./goal-dependencies";

export type DependencyView = "path" | "map";

export function dependencyGraph(goal: BoardGoal, allGoals: readonly BoardGoal[], mode: DependencyView, now: number) {
  const work = goalWork(goal, allGoals, now);
  const path = new Set<string>();
  const nodes = new Map<string, WorkNode>();
  const pending = mode === "path" && work.nextNode ? [work.nextNode] : [...work.nodes];
  if (work.nextNode) {
    const parents = [work.nextNode];
    while (parents.length) {
      const node = parents.pop()!;
      if (path.has(node.key)) continue;
      path.add(node.key);
      for (const { target } of work.waits(node)) if (target) parents.push(target);
    }
  }
  while (pending.length) {
    const node = pending.shift()!;
    if (nodes.has(node.key)) continue;
    nodes.set(node.key, node);
    for (const { target } of work.waits(node)) if (target) pending.push(target);
  }

  const points = new Map<string, number>();
  const visited = new Set<string>();
  let hasRecordedCycle = false;
  function depth(node: WorkNode): number {
    if (visited.has(node.key)) {
      hasRecordedCycle = true;
      return 0;
    }
    const known = points.get(node.key);
    if (known !== undefined) return known;
    visited.add(node.key);
    let value = 0;
    for (const { target } of work.waits(node)) if (target) value = Math.max(value, depth(target) + 1);
    visited.delete(node.key);
    points.set(node.key, value);
    return value;
  }

  const columns = new Map<number, WorkNode[]>();
  for (const node of nodes.values()) {
    const index = depth(node);
    const column = columns.get(index) ?? [];
    column.push(node);
    columns.set(index, column);
  }
  const longestRecordedChain = Math.max(0, ...[...columns.keys()].map((depth) => depth + 1));
  return { ...work, path, hasRecordedCycle, longestRecordedChain, columns: [...columns.entries()].sort(([a], [b]) => a - b) };
}
