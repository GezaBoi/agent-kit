import type { PluginAgentSnapshot } from "@getpaseo/plugin";
import { useAgent, useAgents, useWorkspaces, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useState } from "react";
import { Pressable, Text, View } from "react-native";
import { boardLinkLabels } from "../shared/board-links";
import type { BoardItem, GoalRepository } from "../shared/board";
import { readableAgentName } from "./agent-name";
import { goalAsks } from "./goal-data";
import { currentAgentWork } from "./view-data";

type Theme = PluginScreenProps["theme"];
type OpenAgent = NonNullable<PluginScreenProps["navigation"]>["openAgent"];
const visibleRows = 3;

function relativeActivity(at: string, now: number) {
  const seconds = Math.max(0, Math.floor((now - Date.parse(at)) / 1000));
  if (!Number.isFinite(seconds)) return "";
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} hr ago`;
  return `${Math.floor(seconds / 86400)} d ago`;
}

function providerModel(provider: string, model: string | null) {
  const family = ({ claude: "Claude", codex: "Codex" } as Record<string, string>)[provider] ?? provider;
  const name = model?.replace(/^(?:claude|codex)[/-]/i, "").replace(/^gpt-/i, "GPT-")
    .replace(/^opus-/i, "Opus ").replace(/^sonnet-/i, "Sonnet ");
  return [family, name].filter(Boolean).join(" · ");
}

export function ProjectAgents({ repo, host, navigation, theme, now }: Pick<PluginScreenProps, "host" | "navigation" | "theme"> & {
  repo: GoalRepository;
  now: number;
}) {
  const [expanded, setExpanded] = useState(false);
  const items = repo.goals.flatMap(({ deliverables }) => deliverables)
    .filter(({ repository_key }) => repository_key === repo.repository_key);
  const asks = repo.goals.flatMap((goal) => goalAsks(repo, goal, now));
  const ownerWaiting = new Set(asks.map(({ item, question }) => question?.asked_by ?? item.owner).filter(Boolean));
  const workWaiting = new Set(asks.filter(({ item, question }) => !question?.asked_by && !item.owner)
    .map(({ item }) => item.deliverable));
  const verified = new Set(repo.workspaceIds);
  const workspaces = useWorkspaces({ hosts: [host.id], where: (ws) => Boolean(repo.projectId)
    && ws.projectId === repo.projectId && verified.has(ws.id) && ws.projectKind === "git" && !ws.archivingAt });
  const workspaceKeys = new Set(workspaces.map((ws) => ws.id));
  const rank = (agent: PluginAgentSnapshot) => {
    if (agent.attentionReason === "permission") return 0;
    const work = currentAgentWork(agent, items);
    if (ownerWaiting.has(agent.id) || (work && workWaiting.has(work.deliverable))) return 1;
    return agent.status === "running" || agent.status === "initializing" || agent.backgroundWork.count > 0 ? 2 : 3;
  };
  const agents = useAgents({
    hosts: [host.id],
    where: (agent) => workspaceKeys.has(agent.workspaceId) && !agent.background
      && (agent.status === "running" || agent.status === "initializing" || agent.status === "idle"),
    orderBy: (a, b) => rank(a) - rank(b) || Date.parse(b.lastActivityAt) - Date.parse(a.lastActivityAt) || a.id.localeCompare(b.id),
  });
  const firstRank = useAgent(agents[0] ?? "", rank);
  if (firstRank == null || firstRank === 3 || !navigation) return null;
  const { colors } = theme;
  return <View style={{ gap: 5 }}>
    <Text accessibilityRole="header" style={{ color: colors.foreground, fontWeight: "700" }}>Project agents</Text>
    <View style={{ borderWidth: 1, borderRadius: 7, borderColor: colors.border, overflow: "hidden" }}>
      {agents.slice(0, expanded ? undefined : visibleRows).map((ref) => <AgentRow key={ref.key} agentRef={ref}
        rank={rank} items={items} theme={theme} now={now} open={(target) => navigation.openAgent(target)} />)}
      {agents.length > visibleRows && <Pressable onPress={() => setExpanded(!expanded)} accessibilityRole="button"
        accessibilityState={{ expanded }} style={{ minHeight: 44, padding: 9, justifyContent: "center" }}>
        <Text style={{ color: colors.foregroundMuted }}>{expanded ? "Show fewer agents" : `More agents · ${agents.length - visibleRows}`}</Text>
      </Pressable>}
    </View>
  </View>;
}

function AgentRow({ agentRef, rank, items, theme, now, open }: {
  agentRef: PluginAgentSnapshot["ref"]; rank: (agent: PluginAgentSnapshot) => number;
  items: BoardItem[]; theme: Theme; now: number; open: OpenAgent;
}) {
  const agent = useAgent(agentRef);
  if (!agent) return null;
  const { colors } = theme;
  const position = rank(agent);
  const status = ["Waiting on permission", "Waiting on owner", "Working", "Idle"][position];
  const title = readableAgentName(agent.title, agent.id, agent.labels.role || "Project agent");
  const work = currentAgentWork(agent, items);
  const activity = relativeActivity(agent.lastActivityAt, now || Date.now());
  const provider = providerModel(agent.provider, agent.model);
  return <Pressable accessibilityRole="button" accessibilityLabel={`Open ${title} chat, ${status}`}
    onPress={() => open({ agentId: agent.id, serverId: agent.hostId })}
    style={({ pressed }) => ({ minHeight: 44, paddingHorizontal: 10, paddingVertical: 8, gap: 3,
      borderBottomWidth: 1, borderColor: colors.border, backgroundColor: pressed ? colors.surface2 : colors.surface1 })}>
    <View style={{ flexDirection: "row", flexWrap: "wrap", justifyContent: "space-between", gap: 6 }}>
      <Text style={{ color: colors.foreground, fontWeight: "600", flexShrink: 1 }}>{title}</Text>
      <Text style={{ color: position < 2 ? colors.statusWarning : colors.foregroundMuted }}>{status}</Text>
    </View>
    {work && work.title !== title && <Text style={{ color: colors.foreground }}>{boardLinkLabels(work.title)}</Text>}
    <Text style={{ color: colors.foregroundMuted, fontSize: 12 }}>{[provider, activity].filter(Boolean).join(" · ")}</Text>
  </Pressable>;
}
