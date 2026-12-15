import { useAgent } from "@getpaseo/plugin/client";
import { Copy } from "./ui";

// An unresolved identifier is never useful as a name on a summary row.
export function readableAgentName(title: string | null | undefined, id: string | null, fallback: string) {
  const parts = title?.split(" · ").map((part) => part.trim())
    .filter((part) => part && part !== id && !(id && part.length >= 7 && id.startsWith(part)));
  return [...new Set(parts)].join(" · ") || fallback;
}

export function useAgentName(id: string | null, role: string | null, fallback: string) {
  const defaultName = role || fallback;
  return useAgent(id ?? "", (agent) => readableAgentName(agent.title, id, agent.labels.role || defaultName)) ?? defaultName;
}

export function AgentName({ id, role, fallback }: { id: string | null; role: string | null; fallback: string }) {
  return <Copy tone="muted">{useAgentName(id, role, fallback)}</Copy>;
}
