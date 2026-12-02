export function isOrchestratorRole(role: string | undefined) {
  const normalized = role?.trim().toLowerCase();
  return normalized === "orchestrator" || normalized === "main orchestrator" || normalized === "main-orchestrator";
}

export const orchestratorRoleLabels = [
  "Orchestrator", "orchestrator", "Main Orchestrator", "main orchestrator", "Main-Orchestrator", "main-orchestrator",
] as const;
