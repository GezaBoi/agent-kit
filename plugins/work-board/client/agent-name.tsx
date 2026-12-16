import { useAgent } from "@getpaseo/plugin/client";
import { Copy } from "./ui";

// An unresolved identifier is never useful as a name on a summary row.
export function readableAgentName(title: string | null | undefined, id: string | null, fallback: string) {
  const seen = new Set<string>();
  const parts = title?.split(" · ").map((part) => part.trim())
    .filter((part) => {
      if (!part || part === id || (id && part.length >= 7 && id.startsWith(part))) return false;
      const key = part.toLowerCase();
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  return parts?.join(" · ") || fallback;
}

export function useAgentName(id: string | null, role: string | null, fallback: string, projectOwner?: string) {
  const defaultName = role || fallback;
  const person = id && projectOwner && id.toLowerCase() === projectOwner.toLowerCase() ? projectOwner : undefined;
  const name = useAgent(person ? "" : id ?? "", (agent) => readableAgentName(agent.title, id, agent.labels.role || defaultName));
  return person ?? name ?? defaultName;
}

export function AgentName({ id, role, fallback, projectOwner }: {
  id: string | null; role: string | null; fallback: string; projectOwner?: string;
}) {
  return <Copy tone="muted">{useAgentName(id, role, fallback, projectOwner)}</Copy>;
}
