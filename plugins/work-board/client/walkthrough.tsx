import { usePaseo, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useRef, useState } from "react";
import { View } from "react-native";
import { readableAgentName } from "./agent-name";
import { boardKey, errorText, type Repository } from "./data";
import { listProjectOrchestrators, startOwnerWalkthrough, type RefreshProject } from "./orchestrators";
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
  const [choosing, setChoosing] = useState(false);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string>();
  const inFlight = useRef(false);
  const candidates = orchestrators.data ?? [];
  const [first] = candidates;
  const reason = !projectId ? "Open the board from the intended workspace to find its orchestrator."
    : !navigation ? "Agent chat navigation is unavailable on this client."
    : orchestrators.isError ? `Could not find project orchestrators. ${errorText(orchestrators.error)}`
    : orchestrators.isPending ? "Finding the project orchestrator…"
    : !first ? "No active orchestrator was found for this project."
    : undefined;

  async function start(agentId: string, explicitlyChosen: boolean) {
    if (!navigation || reason || inFlight.current) return;
    inFlight.current = true;
    setSending(true);
    setError(undefined);
    try {
      const handle = paseo.agents.ref(agentId);
      const result = await startOwnerWalkthrough({
        repo, refreshProject, agentId, explicitlyChosen,
        refreshOrchestrators: async () => (await orchestrators.refetch({ throwOnError: true, cancelRefetch: false })).data,
        send: (text, options) => handle.send(text, options),
        openAgent: () => navigation.openAgent({ agentId, serverId: host.id }),
      });
      if (result.kind === "changed") {
        setChoosing(result.multiple);
        setError("The project’s orchestrators changed. Check the current options.");
        return;
      }
      setChoosing(false);
      if (result.kind === "navigation-failed") setError("Walk-through requested, but the agent view could not open.");
    } catch (failure) {
      setError(`Could not start the walk-through. ${errorText(failure)}`);
    } finally {
      inFlight.current = false;
      setSending(false);
    }
  }

  return <View style={styles.stack}>
    <View style={compact ? styles.stack : styles.row}>
      <Button label={sending ? "Starting walk-through…" : "Walk me through open items"}
        disabled={Boolean(reason) || sending}
        press={() => {
          if (candidates.length === 1) void start(first.agentId, false);
          else setChoosing(!choosing);
        }} />
      {candidates.length === 1 && <Copy tone="muted">{readableAgentName(first.title, first.agentId, "Project Orchestrator")}</Copy>}
    </View>
    {reason && <Copy tone="muted">{reason}</Copy>}
    {choosing && !reason && candidates.length > 1 && <View style={styles.stack}>
      <Copy>Choose a project orchestrator</Copy>
      <View style={compact ? styles.stack : styles.row}>
        {candidates.map((candidate) => <Button key={candidate.agentId} label={readableAgentName(candidate.title, candidate.agentId, "Project Orchestrator")}
          disabled={sending} press={() => { void start(candidate.agentId, true); }} />)}
      </View>
    </View>}
    {error && <Copy tone="warning">{error}</Copy>}
  </View>;
}
