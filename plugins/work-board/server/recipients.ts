import type { RpcInput } from "@getpaseo/plugin";
import type { BoardItem, boardPreviewRpc } from "../shared/board";
import type { BoardCli } from "./cli";
import { workspace, type Daemon, type Location } from "./scope";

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
  if (!question || question.answer) throw new Error("The question is no longer open.");
  return question;
}

export async function resolveRecipients(
  paseo: Daemon, cli: BoardCli, location: Location, item: BoardItem, action: Preview,
) {
  const repositoryChecks = new Map<string, Promise<string>>();
  async function checkRepository(cwd: string) {
    let check = repositoryChecks.get(cwd);
    if (!check) {
      // The filter keeps these verification reads independent of unrelated board rows.
      check = cli.list(cwd, item.deliverable).then((row) => row.repository_key);
      repositoryChecks.set(cwd, check);
    }
    if (await check !== item.repository_key) throw new Error("The recipient is outside this board repository.");
  }

  async function resolveAgent(id: string | null) {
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

  if (action.kind === "answer") {
    const asker = await resolveAgent(openQuestion(item, action.questionId).asked_by);
    if (asker.agent.archivedAt) throw new Error("The asking agent is archived.");
    return { primary: asker.route };
  }
  if (action.kind === "claim" && (item.claim || item.status === "done")) {
    throw new Error("Only an active, unclaimed deliverable can be claimed.");
  }
  if (action.kind === "resume" && !item.claim) {
    throw new Error("The deliverable has no claim to resume.");
  }

  const owner = await resolveAgent(item.owner);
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
    if (current.agent.labels.role?.toLowerCase() === "orchestrator") {
      if (primary.agentId !== current.agent.id) notice = current.route;
      break;
    }
  }

  if (!primary) throw new Error("The archived owner has no live recipient in this project.");
  return { primary, notice, ownerTitle: owner.route.title };
}
