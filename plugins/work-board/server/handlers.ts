import type { PluginServerContext } from "@getpaseo/plugin/server";
import type { RpcInput, RpcOutput } from "@getpaseo/plugin";
import {
  boardActionRpc,
  boardAttentionRpc,
  boardChatRpc,
  boardGoalLeadRpc,
  boardGoalListRpc,
  boardListRpc,
  boardPreviewRpc,
  boardShowRpc,
  type BoardGoal,
  type BoardItem,
} from "../shared/board";
import { BoardCli } from "./cli";
import { openQuestion, resolveBoardChat, resolveGoalLead, resolveRecipients } from "./recipients";
import { resolveScope, verifiedLocations, verifiedWorkspaceRepositories, type Daemon } from "./scope";

type Target = RpcInput<typeof boardShowRpc>;
type Preview = RpcInput<typeof boardPreviewRpc>;
type Action = RpcInput<typeof boardActionRpc>;

async function routedRepositories<T extends { repository_key: string }>(paseo: Daemon, cli: BoardCli, repositories: T[]) {
  const locations = await verifiedLocations(paseo, cli, new Set(repositories.map((row) => row.repository_key)));
  return repositories.map((row) => {
    const matches = locations.get(row.repository_key);
    return { ...row, projectId: matches?.size === 1 ? [...matches.keys()][0] : null };
  });
}

async function globalLocation(paseo: Daemon, cli: BoardCli, key: string) {
  const matches = (await verifiedLocations(paseo, cli, new Set([key]))).get(key);
  if (matches?.size !== 1) {
    throw new Error("No unique Paseo project matches this repository. Open the work board from the intended workspace’s Command Center.");
  }
  return [...matches.values()][0];
}

async function readTarget(paseo: Daemon, cli: BoardCli, target: Target) {
  const location = target.scope.kind === "global"
    ? await globalLocation(paseo, cli, target.repositoryKey)
    : await resolveScope(paseo, target.scope);
  const { item } = await cli.show(location.cwd, target.deliverable);
  if (item.repository_key !== target.repositoryKey || item.deliverable !== target.deliverable) {
    throw new Error("The selected deliverable does not belong to this board repository.");
  }
  return { location, item };
}

async function prepare(paseo: Daemon, cli: BoardCli, input: Preview | Action) {
  const { location, item } = await readTarget(paseo, cli, input);
  if (input.revision !== item.updated_at) {
    throw new Error("The deliverable changed. Refresh the board before acting.");
  }
  if (input.kind === "answer" && "text" in input) {
    const question = openQuestion(item, input.questionId);
    if (!question.free_text_allowed && !question.choices.includes(input.text)) {
      throw new Error("Choose one of the recorded answers.");
    }
  }
  const { primary, notice, ownerTitle } = await resolveRecipients(paseo, cli, location, item, input);
  const routes = [{ kind: "primary" as const, ...primary }];
  return {
    location,
    item,
    ownerTitle,
    routes: notice ? [...routes, { kind: "notice" as const, ...notice }] : routes,
  };
}

const unsafeMessageChar = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Quotation_Mark}]/gu;

function quote(value: string) {
  return JSON.stringify(value).replace(unsafeMessageChar, (char) => {
    // JSON already escapes ASCII double quotes, including the surrounding pair.
    if (char === '"') return char;
    return Array.from({ length: char.length }, (_, i) =>
      "\\u" + char.charCodeAt(i).toString(16).padStart(4, "0")).join("");
  });
}

function displayName(value: string) {
  return /^[\p{L}\p{M}\p{N} _.-]+$/u.test(value) ? value : quote(value);
}

function messages(item: BoardItem, action: Action, actorName: string, ownerTitle?: string) {
  const actor = displayName(actorName);
  const isCasey = actorName === "Casey";
  if (action.kind === "answer") {
    const { id, text } = openQuestion(item, action.questionId);
    const board = "agent-kit board";
    return {
      primary: `Board answer — ${item.deliverable}: ${quote(text)} → ${actor}: ${quote(action.text)}. Resume from here.\n`
        + `Reply on the board with ${board} ask ${item.deliverable} "..." --follow-up ${id} for a question back. `
        + "Pass the new question ID up for triage if it needs the owner. "
        + `Use ${board} resolve ${item.deliverable} ${id} --note "..." when it’s handled. Chat replies are optional.`,
    };
  }
  const note = action.note ? ` Note: ${quote(action.note)}.` : "";
  const title = quote(item.title);
  const itemOwner = ownerTitle ? displayName(ownerTitle) : "Owner";
  if (action.kind === "claim") {
    return {
      primary: isCasey
        ? `Casey is handling ${title} himself. Pause or work around it — don't ask again until he resumes it.${note}`
        : `${actor} is handling ${title}. Pause or work around it — don't ask again until they resume it.${note}`,
      notice: isCasey
        ? `FYI — Casey claimed ${title} directly (owner: ${itemOwner}). No action needed from you unless he asks.`
        : `FYI — ${actor} claimed ${title} directly (owner: ${itemOwner}). No action needed from you unless they ask.`,
    };
  }
  return {
    primary: isCasey ? `Casey is done handling ${title}. Please resume.${note}` : `${actor} is done handling ${title}. Please resume.${note}`,
    notice: isCasey
      ? `FYI — Casey finished handling ${title} directly (owner: ${itemOwner}). No action needed from you unless he asks.`
      : `FYI — ${actor} finished handling ${title} directly (owner: ${itemOwner}). No action needed from you unless they ask.`,
  };
}

export function registerBoardHandlers(server: Pick<PluginServerContext, "handle">) {
  // The pinned SDK supplies no RPC caller principal. Capture the host's decision at registration.
  const legacySend = process.env.AGENT_KIT_WORK_BOARD_SEND === "true";
  const pending = new Set<string>();

  server.handle(boardListRpc, async ({ scope, deliverable }, { paseo }) => {
    const cli = await BoardCli.forRequest();
    if (scope.kind !== "global") {
      const { projectId, cwd } = await resolveScope(paseo, scope);
      return { repositories: [{ ...await cli.list(cwd, deliverable), projectId }] };
    }
    const { repositories } = await cli.listAll(deliverable);
    return { repositories: await routedRepositories(paseo, cli, repositories) };
  });

  server.handle(boardAttentionRpc, async (_input, { paseo }) => {
    const cli = await BoardCli.forRequest();
    const { repositories } = await cli.attentionCounts();
    const attention = new Map(repositories.filter(({ count, next_activation }) => count || next_activation)
      .map((row) => [row.repository_key, row]));
    if (!attention.size) return { workspaces: [] };

    const verified = await verifiedWorkspaceRepositories(paseo, cli);
    const workspaces = verified.flatMap(({ workspaceId, repositoryKey }) => {
      const count = attention.get(repositoryKey)?.count;
      return count ? [{ workspaceId, count }] : [];
    });
    const nextActivation = verified.flatMap(({ repositoryKey }) => {
      const activation = attention.get(repositoryKey)?.next_activation;
      return activation ? [activation] : [];
    }).sort()[0];
    return { workspaces, ...(nextActivation ? { next_activation: nextActivation } : {}) };
  });

  server.handle(boardGoalListRpc, async ({ scope, repositoryKey, sidebar }, { paseo }) => {
    const cli = await BoardCli.forRequest();
    const visible = (goals: BoardGoal[]) => sidebar
      ? goals.filter((goal) => !(goal.implicit && goal.parked && !goal.deliverables.length))
      : goals;
    if (scope.kind === "global") {
      const { repositories } = await cli.goalsAll();
      const matching = repositories.filter((row) => !repositoryKey || row.repository_key === repositoryKey);
      return { repositories: await routedRepositories(paseo, cli, matching.map((repo) => ({
        ...repo, goals: visible(repo.goals),
      }))) };
    }
    const { projectId, cwd } = await resolveScope(paseo, scope);
    if (repositoryKey && await cli.identity(cwd) !== repositoryKey) {
      throw new Error("The selected workspace or project belongs to a different board repository.");
    }
    const repo = await cli.goals(cwd);
    if (repositoryKey && repo.repository_key !== repositoryKey) {
      throw new Error("The selected workspace or project belongs to a different board repository.");
    }
    return { repositories: [{ ...repo, goals: visible(repo.goals), projectId }] };
  });

  server.handle(boardGoalLeadRpc, async ({ scope, repositoryKey, goalId }, { paseo }) => {
    const cli = await BoardCli.forRequest();
    const location = scope.kind === "global"
      ? await globalLocation(paseo, cli, repositoryKey)
      : await resolveScope(paseo, scope);
    if (await cli.identity(location.cwd) !== repositoryKey) {
      throw new Error("The selected goal does not belong to this board repository.");
    }
    const repo = scope.kind === "global"
      ? (await cli.goalsAll()).repositories.find((row) => row.repository_key === repositoryKey)
      : await cli.goals(location.cwd);
    const goal = repo?.repository_key === repositoryKey && repo.goals.find(({ id }) => id === goalId);
    if (!goal || goal.deliverables.some((item) => item.repository_key !== repositoryKey)) {
      throw new Error("The selected goal does not belong to this board repository.");
    }
    return { lead: await resolveGoalLead(paseo, cli, location, repositoryKey, goal) };
  });

  server.handle(boardShowRpc, async (input, { paseo }) => {
    const { item } = await readTarget(paseo, await BoardCli.forRequest(), input);
    return { item };
  });

  server.handle(boardChatRpc, async (input, { paseo }) => {
    const cli = await BoardCli.forRequest();
    const { item, location } = await readTarget(paseo, cli, input);
    const { agentId, title } = await resolveBoardChat(paseo, cli, location, item, input.destination);
    return { agentId, title };
  });

  server.handle(boardPreviewRpc, async (input, { paseo }) => {
    const { routes } = await prepare(paseo, await BoardCli.forRequest(legacySend), input);
    return { recipients: routes.map(({ handle: _handle, ...recipient }) => recipient) };
  });

  server.handle(boardActionRpc, async (input, { paseo }) => {
    const cli = await BoardCli.forRequest(legacySend);
    const key = `${input.repositoryKey}/${input.deliverable}`;
    if (pending.has(key)) throw new Error("A board action is already in progress for this deliverable.");
    pending.add(key);
    try {
      const { location, item, routes, ownerTitle } = await prepare(paseo, cli, input);
      const confirmed = input.confirmedRecipients;
      if (routes.length !== confirmed.length || routes.some(({ kind, agentId }, i) =>
        kind !== confirmed[i].kind || agentId !== confirmed[i].agentId)) {
        throw new Error("The recipients changed. Review the refreshed recipients before confirming again.");
      }
      const ownerName = (await cli.list(location.cwd, input.deliverable)).project_owner;
      const text = messages(item, input, ownerName, ownerTitle);
      const plan = routes.map(({ handle: _handle, ...recipient }) => {
        const message = text[recipient.kind];
        if (!message) throw new Error("A message for the board action was unavailable.");
        return { ...recipient, message };
      });
      const result = await cli.mutate(location.cwd, input, plan, ownerName);
      let updated = result.item;
      const deliveries: RpcOutput<typeof boardActionRpc>["deliveries"] = [];
      for (const [index, { handle, ...recipient }] of routes.entries()) {
        let status: "accepted" | "unconfirmed" = "accepted";
        try {
          await handle.send(plan[index].message);
        } catch {
          status = "unconfirmed";
        }
        ({ item: updated } = await cli.recordDelivery(location.cwd, input, result.receipt_id, recipient.agentId, status));
        deliveries.push({ ...recipient, status });
      }
      return { item: updated, deliveries };
    } finally {
      pending.delete(key);
    }
  });
}
