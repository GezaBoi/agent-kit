import type { RpcInput } from "@getpaseo/plugin";
import type { BoardGoal, BoardItem, boardChatRpc, boardPreviewRpc } from "../shared/board";
import type { BoardCli } from "./cli";
import { workspace, type Daemon, type Location } from "./scope";
import { isOrchestratorRole, orchestratorRoleLabels } from "../shared/roles";

type Preview = RpcInput<typeof boardPreviewRpc>;
type AgentHandle = ReturnType<Daemon["agents"]["ref"]>;
type Route = {
  handle: AgentHandle;
  agentId: string;
  workspaceId: string;
  title: string;
};

const parentAgentLabel = "paseo.parent-agent-id";
const parentServerLabel = "paseo.parent-server-id";
const maxChainLength = 16;

export function openQuestion(item: BoardItem, questionId: string) {
  const question = item.questions.find(({ id }) => id === questionId);
  if (!question || question.answer || question.state === "resolved") throw new Error("The question is no longer open.");
  return question;
}

function agentResolver(paseo: Daemon, cli: BoardCli, location: Location, repositoryKey: string) {
  const repositoryChecks = new Map<string, Promise<string | null>>();
  async function checkRepository(cwd: string) {
    let check = repositoryChecks.get(cwd);
    if (!check) {
      check = cli.identity(cwd);
      repositoryChecks.set(cwd, check);
    }
    if (await check !== repositoryKey) throw new Error("The recipient is outside this board repository.");
  }

  return async function resolveAgent(id: string | null) {
    if (!id || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(id)) {
      throw new Error("The board does not identify a valid Paseo recipient.");
    }
    const handle = paseo.agents.ref(id);
    let result;
    try {
      result = await handle.refresh();
    } catch {
      throw new Error("Could not verify the Paseo recipient.");
    }
    if (!result || result.agent.id !== id || result.agent.internal) {
      throw new Error("The board recipient is unavailable in Paseo.");
    }
    const { agent, project } = result;
    const workspaceId = agent.workspaceId;
    if (!workspaceId) throw new Error("The recipient has no Paseo workspace.");
    if (agent.archivedAt) {
      // The active workspace directory can disappear on archive. Check the persisted
      // placement returned by this exact-ID SDK lookup against the same project and Git key.
      const checkout = project?.checkout;
      if (project?.projectKey !== location.projectId || !checkout?.isGit) {
        throw new Error("The archived recipient is outside this Paseo project.");
      }
      await checkRepository(checkout.mainRepoRoot ?? checkout.worktreeRoot);
    } else {
      const row = await workspace(paseo, workspaceId);
      if (row?.projectId !== location.projectId || !row.workspaceDirectory) {
        throw new Error("The recipient is outside this Paseo project.");
      }
      await checkRepository(row.workspaceDirectory);
      await checkRepository(agent.cwd);
    }
    return {
      agent,
      route: { handle, agentId: id, workspaceId, title: agent.title?.trim() || id },
    };
  }
}

type ResolveAgent = ReturnType<typeof agentResolver>;

export async function resolveDiscussionRecipient(
  paseo: Daemon, cli: BoardCli, location: Location, item: BoardItem, recipient: Pick<Route, "agentId" | "workspaceId">,
) {
  const { agent, route } = await agentResolver(paseo, cli, location, item.repository_key)(recipient.agentId);
  if (agent.archivedAt || route.workspaceId !== recipient.workspaceId || !isOrchestratorRole(agent.labels.role)) {
    throw new Error("The discussion recipient is no longer an active Orchestrator in this project.");
  }
  return route;
}

export async function resolveGoalLead(paseo: Daemon, cli: BoardCli, location: Location, repositoryKey: string, goal: BoardGoal) {
  const owners = new Map<string, Set<string>>();
  for (const item of goal.deliverables) {
    if (!item.owner) continue;
    const attached = owners.get(item.owner) ?? new Set<string>();
    attached.add(item.deliverable);
    owners.set(item.owner, attached);
  }
  const resolveAgent = agentResolver(paseo, cli, location, repositoryKey);
  let lead: { agentId: string; title: string } | null = null;
  for (const [owner, attached] of owners) {
    try {
      const { agent, route } = await resolveAgent(owner);
      const { role, deliverable } = agent.labels;
      if (!agent.archivedAt && role?.trim().toLowerCase() === "lead" && (!deliverable || attached.has(deliverable))) {
        if (lead) return null;
        lead = { agentId: route.agentId, title: route.title };
      }
    } catch {
      // An unavailable or foreign attached owner is not a verified chat target.
    }
  }
  return lead;
}

export async function resolveRecipients(
  paseo: Daemon, cli: BoardCli, location: Location, item: BoardItem, action: Preview,
) {
  const resolveAgent = agentResolver(paseo, cli, location, item.repository_key);
  if (action.kind === "answer") {
    const asker = await resolveAgent(openQuestion(item, action.questionId).asked_by);
    if (asker.agent.archivedAt) throw new Error("The asking agent is archived.");
    return { primary: asker.route, notice: undefined, ownerTitle: undefined };
  }
  if (action.kind === "claim" && (item.claim || item.status === "done")) {
    throw new Error("Only an active, unclaimed deliverable can be claimed.");
  }
  if (action.kind === "resume" && !item.claim) {
    throw new Error("The deliverable has no claim to resume.");
  }

  return ownerRoute(resolveAgent, item.owner);
}

async function ownerRoute(resolveAgent: ResolveAgent, ownerId: string | null, chatOnly = false) {
  const owner = await resolveAgent(ownerId);
  if (chatOnly && !owner.agent.archivedAt) return { primary: owner.route, notice: undefined, ownerTitle: owner.route.title };
  let primary: Route | undefined = owner.agent.archivedAt ? undefined : owner.route;
  let notice: Route | undefined;
  let current = owner;
  const seen = new Set([owner.agent.id]);

  while (true) {
    const parentId = current.agent.labels[parentAgentLabel];
    if (!parentId) break;
    const parentServer = current.agent.labels[parentServerLabel];
    if (parentServer && parentServer !== current.route.handle.address.serverId) {
      throw new Error("The recipient's parent is on a different Paseo host.");
    }
    if (seen.has(parentId) || seen.size >= maxChainLength) {
      throw new Error("Could not verify the recipient's parent chain.");
    }
    seen.add(parentId);
    current = await resolveAgent(parentId);
    if (current.agent.archivedAt) continue;
    primary ??= current.route;
    if (chatOnly) break;
    if (isOrchestratorRole(current.agent.labels.role)) {
      if (primary.agentId !== current.agent.id) notice = current.route;
      break;
    }
  }

  if (!primary) throw new Error("The archived owner has no live recipient in this project.");
  return { primary, notice, ownerTitle: owner.route.title };
}

export async function resolveBoardChat(
  paseo: Daemon, cli: BoardCli, location: Location, item: BoardItem,
  destination: RpcInput<typeof boardChatRpc>["destination"],
) {
  const resolveAgent = agentResolver(paseo, cli, location, item.repository_key);
  if (destination.kind === "asker") {
    const question = item.questions.find(({ id }) => id === destination.questionId);
    return (await resolveAgent(question?.asked_by ?? null)).route;
  }
  if (destination.kind === "owner" && item.owner) {
    return (await ownerRoute(resolveAgent, item.owner, true)).primary;
  }
  if (destination.kind === "checklist") {
    const check = item.checklist.find(({ id }) => id === destination.checkId);
    const target = await resolveAgent(check?.assignee ?? null);
    if (target.agent.archivedAt) throw new Error("The checklist assignee is archived.");
    return target.route;
  }

  const designer = destination.kind === "designer";
  if (designer && !item.design) throw new Error("This deliverable has no linked mockups.");
  const roles: readonly string[] = designer ? ["Designer", "designer"] : orchestratorRoleLabels;
  const matches = new Set<string>();
  for (const role of roles) {
    const labels: Record<string, string> = designer ? { role, deliverable: item.deliverable } : { role };
    const { entries, pageInfo } = await paseo.agents.list({
      filter: { projectKeys: [location.projectId], labels, includeArchived: false },
      page: { limit: 3 },
    });
    if (pageInfo.hasMore) throw new Error("More than one matching agent was found in this project.");
    for (const { agent } of entries) {
      if (!agent.archivedAt && (designer ? agent.labels.role === role : isOrchestratorRole(agent.labels.role))
        && (!designer || agent.labels.deliverable === item.deliverable)) matches.add(agent.id);
    }
  }
  const [id] = matches;
  if (matches.size !== 1) {
    throw new Error(designer
      ? "No unique Designer is available for this deliverable."
      : "No unique Orchestrator is available for this project.");
  }
  const target = await resolveAgent(id);
  if (target.agent.archivedAt) throw new Error("The selected agent is archived.");
  if (!designer && !isOrchestratorRole(target.agent.labels.role)) throw new Error("The selected Orchestrator changed.");
  return target.route;
}
