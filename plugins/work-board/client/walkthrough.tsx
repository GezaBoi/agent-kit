import { usePaseo, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useRef, useState } from "react";
import { View } from "react-native";
import { readableAgentName } from "./agent-name";
import { boardKey, boardReadError, errorText, type Repository } from "./data";
import { listProjectOrchestrators, openOwnerOrchestrator, startOwnerWalkthrough, type RefreshProject } from "./orchestrators";
import { useBoardQuery } from "./query";
import { boardRefreshMs } from "./scope";
import { Button, Copy, styles } from "./ui";

export function ProjectWalkthrough({ host, navigation, repo, refreshProject, compact }: Pick<PluginScreenProps, "host" | "navigation"> & {
  repo: Pick<Repository, "repository_key" | "projectId">;
  refreshProject: RefreshProject;
  compact: boolean;
}) {
  const paseo = usePaseo();
  const { projectId } = repo;
  const orchestrators = useBoardQuery(host.id, {
    queryKey: [...boardKey(host.id), "orchestrators", projectId],
    queryFn: () => projectId ? listProjectOrchestrators(paseo.agents, projectId) : [],
    enabled: Boolean(projectId),
    refetchInterval: boardRefreshMs,
    staleTime: boardRefreshMs,
  });
  const [choosing, setChoosing] = useState<"walkthrough" | "orchestrator" | null>(null);
  const [activeAction, setActiveAction] = useState<"walkthrough" | "orchestrator" | null>(null);
  const [error, setError] = useState<string>();
  const inFlight = useRef(false);
  const candidates = orchestrators.data ?? [];
  const [first] = candidates;
  const lookupError = boardReadError(orchestrators);
  const reason = !projectId ? "Open the board from the intended workspace to find its orchestrator."
    : !navigation ? "Agent chat navigation is unavailable on this client."
    : lookupError ? `Could not find project orchestrators. ${errorText(lookupError)}`
    : orchestrators.isPending ? "Finding the project orchestrator…"
    : !first ? "No active orchestrator was found for this project."
    : undefined;

  async function run(action: "walkthrough" | "orchestrator", agentId: string, explicitlyChosen: boolean) {
    if (!navigation || reason || inFlight.current) return;
    inFlight.current = true;
    setActiveAction(action);
    setError(undefined);
    try {
      const options = {
        repo, refreshProject, agentId, explicitlyChosen,
        refreshOrchestrators: async () => (await orchestrators.refetch({ throwOnError: true, cancelRefetch: false })).data,
        openAgent: () => navigation.openAgent({ agentId, serverId: host.id }),
      };
      const result = action === "walkthrough"
        ? await startOwnerWalkthrough({ ...options, send: (text, sendOptions) => paseo.agents.ref(agentId).send(text, sendOptions) })
        : await openOwnerOrchestrator(options);
      if (result.kind === "changed") {
        setChoosing(result.multiple ? action : null);
        setError("The project’s orchestrators changed. Check the current options.");
        return;
      }
      setChoosing(null);
      if (result.kind === "navigation-failed") setError(action === "walkthrough"
        ? "Walk-through requested, but the agent view could not open."
        : "Could not open the orchestrator chat.");
    } catch (failure) {
      setError(action === "walkthrough"
        ? `Could not start the walk-through. ${errorText(failure)}`
        : `Could not open the orchestrator chat. ${errorText(failure)}`);
    } finally {
      inFlight.current = false;
      setActiveAction(null);
    }
  }

  return <View style={styles.stack}>
    <View style={compact ? styles.stack : styles.row}>
      <Button label={activeAction === "walkthrough" ? "Starting walk-through…" : "Walk me through open items"}
        disabled={Boolean(reason) || Boolean(activeAction)}
        press={() => {
          if (candidates.length === 1) void run("walkthrough", first.agentId, false);
          else setChoosing(choosing === "walkthrough" ? null : "walkthrough");
        }} />
      <Button label={activeAction === "orchestrator" ? "Opening orchestrator…" : "Go to orchestrator"} disabled={Boolean(reason) || Boolean(activeAction)}
        press={() => {
          if (candidates.length === 1) void run("orchestrator", first.agentId, false);
          else setChoosing(choosing === "orchestrator" ? null : "orchestrator");
        }} />
      {candidates.length === 1 && <Copy tone="muted">{readableAgentName(first.title, first.agentId, "Project Orchestrator")}</Copy>}
    </View>
    {reason && <Copy tone="muted">{reason}</Copy>}
    {choosing && !reason && candidates.length > 1 && <View style={styles.stack}>
      <Copy>{choosing === "walkthrough" ? "Choose a project orchestrator" : "Choose a project orchestrator to open"}</Copy>
      <View style={compact ? styles.stack : styles.row}>
        {candidates.map((candidate) => <Button key={candidate.agentId} label={readableAgentName(candidate.title, candidate.agentId, "Project Orchestrator")}
          disabled={Boolean(activeAction)} press={() => { void run(choosing, candidate.agentId, true); }} />)}
      </View>
    </View>}
    {error && <Copy tone="warning">{error}</Copy>}
  </View>;
}
