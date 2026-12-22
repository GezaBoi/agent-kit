import type { PluginServerContext } from "@getpaseo/plugin/server";
import type { RpcInput, RpcOutput } from "@getpaseo/plugin";
import {
  boardActionRpc,
  boardAttentionRpc,
  boardChatRpc,
  boardDiscussionRpc,
  boardGoalLeadRpc,
  boardGoalListRpc,
  boardGoalReviewRpc,
  boardListRpc,
  boardMergeApprovalsRpc,
  boardMergeApproveRpc,
  boardPreviewRpc,
  boardQueueActionRpc,
  boardShowRpc,
  discussionReceipt,
  emptyImplicitGoal,
  linkedOwnerRequest,
  standaloneOwnerRequest,
  type BoardGoal,
  type BoardItem,
} from "../shared/board";
import { choiceNeedsNote, discussionContext, ownerWaitDiscussionContext, quoteBoardMessage as quote } from "../shared/question-copy";
import { boardFileRpc } from "../shared/file-preview";
import { boardVersionsRpc } from "../shared/versions";
import { BoardCli } from "./cli";
import {
  approvalNumber, changedApproval, configuredApprover, MergeApprovalGitHub, mergeApprovalCheckout, type ReviewAttempts,
} from "./merge-approval";
import { openQuestion, resolveBoardChat, resolveDiscussionRecipient, resolveGoalLead, resolveRecipients, verifyRecipientCheckout } from "./recipients";
import { resolveScope, verifiedBoardDirectory, verifiedLocations, verifiedWorkspaceRepositories, workspace, type Daemon } from "./scope";

import { deliverRecordedAnswer, messageIdentity } from "./answer-delivery";
import { connectLocalDaemon } from "./local-daemon";
import type { MirrorEvent, MirrorLink, MirrorReceiptTarget } from "../shared/mirror";
import { slug } from "../shared/board";

type Target = RpcInput<typeof boardShowRpc>;
type Preview = RpcInput<typeof boardPreviewRpc>;
type Action = RpcInput<typeof boardActionRpc>;

function unavailableBoardProjects(
  errors: { repository_key: string; project?: string }[],
  names: Map<string, string>,
) {
  return errors.length ? errors.map(({ repository_key: repositoryKey, project }) => ({
    repositoryKey, project: names.get(repositoryKey) || project || `Repository ${repositoryKey.slice(0, 12)}`,
  })) : undefined;
}

async function routedRepositories<T extends { repository_key: string }>(paseo: Daemon, cli: BoardCli, repositories: T[]) {
  const locations = await verifiedLocations(paseo, cli, new Set(repositories.map((row) => row.repository_key)));
  return routeRepositories(repositories, locations);
}

function routeRepositories<T extends { repository_key: string }>(
  repositories: T[], locations: Awaited<ReturnType<typeof verifiedLocations>>,
) {
  return repositories.map((row) => ({ ...row, projectId: locations.get(row.repository_key)?.projectId ?? null }));
}

async function globalLocation(paseo: Daemon, cli: BoardCli, key: string) {
  const location = (await verifiedLocations(paseo, cli, new Set([key]))).get(key);
  if (!location) {
    throw new Error("No unique Paseo project matches this repository. Open the work board from the intended workspace’s Command Center.");
  }
  return location;
}

async function readTarget(paseo: Daemon, cli: BoardCli, target: Target) {
  const location = target.scope.kind === "global"
    ? await globalLocation(paseo, cli, target.repositoryKey)
    : await resolveScope(paseo, target.scope);
  return { location, ...await readTargetResult(cli, location.cwd, target) };
}

async function readTargetItem(cli: BoardCli, cwd: string, target: Target) {
  return (await readTargetResult(cli, cwd, target)).item;
}

async function readTargetResult(cli: BoardCli, cwd: string, target: Target) {
  const result = await cli.show(cwd, target.deliverable, target.nextFinding);
  const { item } = result;
  if (item.repository_key !== target.repositoryKey || item.deliverable !== target.deliverable) {
    throw new Error("The selected deliverable does not belong to this board repository.");
  }
  return { item, next_finding: result.next_finding };
}

async function prepare(paseo: Daemon, cli: BoardCli, input: Preview | Action) {
  const { location, item } = await readTarget(paseo, cli, input);
  if (input.revision !== item.updated_at) {
    throw new Error("The deliverable changed. Refresh the board before acting.");
  }
  let answerOther: true | undefined;
  if (input.kind === "answer") {
    const question = actionableQuestion(item, input.questionId);
    if ("intent" in question && question.intent === "input") {
      throw new Error("Send Input on the linked Work Board server card.");
    }
    if ("text" in input) {
      const choiceIndex = question.choices.indexOf(input.text);
      const offeredChoice = choiceIndex >= 0;
      if (input.other && (!question.free_text_allowed || !question.choices.length)) {
        throw new Error("This question does not offer an Other answer.");
      }
      if (!question.free_text_allowed && !offeredChoice) {
        throw new Error("Choose one of the recorded answers.");
      }
      // Older Board clients sent custom answers without an explicit marker.
      if (input.other || (question.free_text_allowed && question.choices.length && !offeredChoice)) answerOther = true;
      if (answerOther && question.choices.some((label, index) =>
        label.toLowerCase() === input.text.toLowerCase() && choiceNeedsNote(question, index, item.owner_wait))) {
        throw new Error("Use the recorded choice when the answer matches an offered option that requires an explanation.");
      }
      if (input.note && (answerOther || !offeredChoice)) throw new Error("An explanation must accompany a recorded choice.");
      if (!answerOther && offeredChoice && choiceNeedsNote(question, choiceIndex, item.owner_wait) && !input.note) {
        throw new Error("This choice requires an explanation.");
      }
    }
  }
  const { primary, notice, ownerTitle } = await resolveRecipients(paseo, cli, item, input);
  const routes = [{ kind: "primary" as const, ...primary }];
  return {
    location,
    item,
    ownerTitle,
    answerOther,
    routes: notice ? [...routes, { kind: "notice" as const, ...notice }] : routes,
  };
}

function actionableQuestion(item: BoardItem, questionId: string) {
  const question = openQuestion(item, questionId);
  if (question.outside_wait || item.waiting_on_others?.some((wait) => wait.question_id === questionId)) {
    throw new Error("This question is waiting on someone else. Refresh the board before acting.");
  }
  if (question.agent_check?.state === "checking") {
    throw new Error("The agent is checking whether this question is still needed. Refresh the board before acting.");
  }
  return question;
}

function displayName(value: string) {
  return /^[\p{L}\p{M}\p{N} _.-]+$/u.test(value) ? value : quote(value);
}

function messages(item: BoardItem, action: Action, actorName: string, ownerTitle?: string) {
  const actor = displayName(actorName);
  if (action.kind === "answer") {
    const { id, text } = openQuestion(item, action.questionId);
    const board = "agent-kit board";
    return {
      primary: `Board answer — ${item.deliverable}: ${quote(text)} → ${actor}: ${action.other ? "Other: " : ""}${quote(action.text)}.`
        + (action.note ? ` Explanation: ${quote(action.note)}.` : "") + " Resume from here.\n"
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
      primary: `${actor} is handling ${title}. Pause or work around it — don't ask again until they resume it.${note}`,
      notice: `FYI — ${actor} claimed ${title} directly (owner: ${itemOwner}). No action needed from you unless they ask.`,
    };
  }
  return {
    primary: `${actor} is done handling ${title}. Please resume.${note}`,
    notice: `FYI — ${actor} finished handling ${title} directly (owner: ${itemOwner}). No action needed from you unless they ask.`,
  };
}

export function registerBoardHandlers(server: Pick<PluginServerContext, "handle">,
  supportsDurableAnswers: (serverId: string) => Promise<boolean> = async () => false,
) {
  // The pinned SDK supplies no RPC caller principal. Capture the host's decision at registration.
  const legacySend = process.env.AGENT_KIT_WORK_BOARD_SEND === "true";
  const pending = new Set<string>();
  const reviewAttempts: ReviewAttempts = new Map();

  async function mutate<T>(input: Target, run: () => Promise<T>) {
    const key = `${input.repositoryKey}/${input.deliverable}`;
    if (pending.has(key)) throw new Error("A board action is already in progress for this deliverable.");
    pending.add(key);
    try {
      return await run();
    } finally {
      pending.delete(key);
    }
  }

  server.handle(boardListRpc, async ({ scope, deliverable, queue }, { paseo }) => {
    const cli = await BoardCli.forRequest();
    if (queue && (scope.kind !== "global" || deliverable)) throw new Error("Queue requires an unfiltered global board.");
    if (scope.kind !== "global") {
      const { projectId, cwd } = await resolveScope(paseo, scope);
      return { repositories: [{ ...await cli.list(cwd, deliverable), projectId }] };
    }
    const { repositories, repository_errors: errors = [] } = await cli.listAll(deliverable, queue, true);
    const keys = new Set([...repositories, ...errors].map((row) => row.repository_key));
    const { locations, projectNames, workspaces } = await verifiedBoardDirectory(paseo, cli, keys, !deliverable);
    return { repositories: routeRepositories(repositories, locations),
      unavailableProjects: unavailableBoardProjects(errors, projectNames),
      workspaces: deliverable ? undefined : workspaces, ownerTimezone: cli.ownerTimezone };
  });

  server.handle(boardVersionsRpc, async () => (await BoardCli.forRequest()).versions());

  server.handle(boardFileRpc, async (input, { paseo }) => {
    const cli = await BoardCli.forRequest();
    if ("agentId" in input) {
      const row = await paseo.agents.ref(input.agentId).refresh();
      const agent = row?.agent;
      if (!agent || agent.id !== input.agentId || agent.archivedAt || agent.internal || !agent.workspaceId
        || !agent.pendingPermissions.some(({ id, kind }) => id === input.requestId && kind === "question")) {
        throw new Error("The agent question is unavailable for Work Board preview.");
      }
      const ws = await workspace(paseo, agent.workspaceId);
      const cwd = ws?.workspaceDirectory;
      if (!cwd) throw new Error("The agent question has no registered Git workspace.");
      const repos = await cli.identities([cwd, agent.cwd]);
      const repositoryKey = repos.get(cwd);
      if (!repositoryKey || repos.get(agent.cwd) !== repositoryKey) {
        throw new Error("The agent question has no verified Git repository.");
      }
      return cli.filePreview(cwd, { repositoryKey, path: input.path, compatibleImages: input.compatibleImages });
    }
    if ("deliverable" in input) {
      let checkouts: string[];
      if (input.scope.kind === "global") {
        // The global board also shows repositories without a Paseo project.
        const { repositories } = await cli.listAll(input.deliverable);
        const repo = repositories.find(({ repository_key }) => repository_key === input.repositoryKey);
        const item = repo?.items.find(({ deliverable }) => deliverable === input.deliverable);
        if (!repo || !item) throw new Error("Could not read this deliverable.");
        checkouts = [item.worktree, repo.cwd];
      } else {
        const { location, item } = await readTarget(paseo, cli, input);
        checkouts = [item.worktree, location.cwd];
      }
      // Relative references use the item's recorded checkout when it is still
      // present. The verified board location covers archived or retired worktrees.
      const identities = await cli.identities([...new Set(checkouts)], { requireCheckoutRoot: true });
      const cwd = checkouts.find((directory) => identities.get(directory) === input.repositoryKey);
      if (!cwd) throw new Error("This board repository has no available Git checkout.");
      return cli.filePreview(cwd, input);
    }
    const location = input.scope.kind === "global" ? undefined : await resolveScope(paseo, input.scope);
    const repo = location ? await cli.goals(location.cwd)
      : (await cli.goalsAll()).repositories.find(({ repository_key }) => repository_key === input.repositoryKey);
    if (repo?.repository_key !== input.repositoryKey || !repo.goals.some(({ id }) => id === input.goalId)) {
      throw new Error("The selected goal does not belong to this board repository.");
    }
    return cli.filePreview(location?.cwd ?? repo.cwd, input);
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

  server.handle(boardGoalListRpc, async ({ scope, repositoryKey, sidebar, roster }, { paseo }) => {
    const cli = await BoardCli.forRequest();
    const visible = (goals: BoardGoal[]) => sidebar
      ? goals.filter((goal) => !emptyImplicitGoal(goal))
      : goals;
    const workspaceIds = (workspaces: Awaited<ReturnType<typeof verifiedWorkspaceRepositories>>, key: string) =>
      workspaces.filter(({ repositoryKey }) => repositoryKey === key).map(({ workspaceId }) => workspaceId);
    if (scope.kind === "global") {
      const { repositories, repository_errors: errors = [] } = await cli.goalsAll(true);
      const matches = (row: { repository_key: string }) => !repositoryKey || row.repository_key === repositoryKey;
      const matching = repositories.filter(matches);
      const unavailable = errors.filter(matches);
      const keys = new Set([...matching, ...unavailable].map((row) => row.repository_key));
      const verified = await verifiedBoardDirectory(paseo, cli, keys, Boolean(roster));
      return { unavailableProjects: unavailableBoardProjects(unavailable, verified.projectNames),
        repositories: routeRepositories(matching.map((repo) => ({
        ...repo, goals: visible(repo.goals),
        ...(roster ? { workspaceIds: workspaceIds(verified.workspaces, repo.repository_key) } : {}),
      })), verified.locations) };
    }
    const { projectId, cwd } = await resolveScope(paseo, scope);
    if (repositoryKey && await cli.identity(cwd) !== repositoryKey) {
      throw new Error("The selected workspace or project belongs to a different board repository.");
    }
    const repo = await cli.goals(cwd);
    if (repositoryKey && repo.repository_key !== repositoryKey) {
      throw new Error("The selected workspace or project belongs to a different board repository.");
    }
    const workspaces = roster ? await verifiedWorkspaceRepositories(paseo, cli) : null;
    return { repositories: [{ ...repo, goals: visible(repo.goals), projectId,
      ...(workspaces ? { workspaceIds: workspaceIds(workspaces, repo.repository_key) } : {}) }] };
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
    const goal = repo?.repository_key === repositoryKey
      && repo.goals.find(({ id, aliases }) => id === goalId || aliases?.includes(goalId));
    if (!goal || goal.deliverables.some((item) => item.repository_key !== repositoryKey)) {
      throw new Error("The selected goal does not belong to this board repository.");
    }
    return { lead: await resolveGoalLead(paseo, cli, repositoryKey, goal) };
  });

  server.handle(boardGoalReviewRpc, async (input, { paseo }) => {
    const cli = await BoardCli.forRequest(legacySend);
    const { scope, repositoryKey } = input;
    const { cwd } = scope.kind === "global"
      ? await globalLocation(paseo, cli, repositoryKey)
      : await resolveScope(paseo, scope);
    if (await cli.identity(cwd) !== repositoryKey) {
      throw new Error("The selected goal does not belong to this board repository.");
    }
    return cli.reviewGoal(cwd, input);
  });

  server.handle(boardShowRpc, async (input, { paseo }) => {
    const { item, next_finding } = await readTarget(paseo, await BoardCli.forRequest(), input);
    return { item, next_finding };
  });

  server.handle(boardChatRpc, async (input, { paseo }) => {
    const cli = await BoardCli.forRequest();
    const { item, location } = await readTarget(paseo, cli, input);
    const { agentId, title } = await resolveBoardChat(paseo, cli, location, item, input.destination);
    return { agentId, title };
  });

  server.handle(boardDiscussionRpc, (input, { paseo }) => mutate(input, async () => {
    const cli = await BoardCli.forRequest();
    const { item, location } = await readTarget(paseo, cli, input);
    const question = "questionId" in input ? actionableQuestion(item, input.questionId) : null;
    const wait = "waitSince" in input ? standaloneOwnerRequest(item, input.waitSince) : null;
    if (!question && !wait) throw new Error("This to-do is no longer waiting for the owner.");
    const previous = discussionReceipt(item, input);
    if (previous && previous.status !== "not_sent") {
      const { agentId } = await resolveDiscussionRecipient(paseo, cli, location, item, previous);
      return { item, agentId };
    }
    const writer = await BoardCli.forRequest(legacySend);
    if (item.updated_at !== input.revision) {
      throw new Error("The deliverable changed. Refresh the board before discussing.");
    }
    if (question && (item.status === "done" || question.derived?.scheduled
      || (question.state !== "with_owner" && !linkedOwnerRequest(item, question.id)))) {
      throw new Error("This question is no longer waiting for the owner.");
    }
    const { handle: _handle, ...recipient } = await resolveBoardChat(paseo, writer, location, item, { kind: "orchestrator" });
    const message = wait ? ownerWaitDiscussionContext(item, wait) : discussionContext(item, question!);
    const ownerName = (await writer.list(location.cwd, item.deliverable)).project_owner;
    let waitRoute: Awaited<ReturnType<typeof resolveDiscussionRecipient>> | undefined;
    if ("waitSince" in input) {
      waitRoute = await resolveDiscussionRecipient(paseo, cli, location, item, recipient);
      const current = await readTargetItem(cli, location.cwd, input);
      if (current.updated_at !== input.revision || !standaloneOwnerRequest(current, input.waitSince)) {
        throw new Error("This to-do changed before the context could be sent.");
      }
    }
    // The guarded reservation rechecks the revision before recording a pending send.
    const planned = await writer.discuss(location.cwd, input, [{ ...recipient, kind: "primary", message }], ownerName);
    let status: "accepted" | "unconfirmed" | "not_sent" = "not_sent";
    let agentId: string | null = null;
    try {
      const route = waitRoute ?? await resolveDiscussionRecipient(paseo, cli, location, item, recipient);
      agentId = route.agentId;
      status = "unconfirmed";
      await route.handle.send(message, { activeTurnBehavior: "queue" });
      status = "accepted";
    } catch {
      // Only a failure before calling send can safely be retried.
    }
    try {
      return { ...await writer.recordDelivery(location.cwd, input, planned.receipt_id, recipient.agentId, status), agentId };
    } catch {
      // The persisted pending receipt allows the chat to reopen without sending the context again.
      return { item: planned.item, agentId, unsavedDeliveryStatus: status };
    }
  }));

  server.handle(boardPreviewRpc, async (input, { paseo }) => {
    const { routes } = await prepare(paseo, await BoardCli.forRequest(legacySend), input);
    return { recipients: routes.map(({ handle: _handle, ...recipient }) => recipient) };
  });

  server.handle(boardMergeApprovalsRpc, async (_input, { paseo }) => {
    const cli = await BoardCli.forRequest();
    const approver = configuredApprover(cli);
    const approvals: RpcOutput<typeof boardMergeApprovalsRpc>["approvals"] = [];
    if (!approver) return { approvals, unavailable: false };

    const { repositories, repository_errors } = await cli.listAll(undefined, true, true);
    const requested = repositories.filter(({ items }) => items.some(approvalNumber));
    const locations = await verifiedLocations(paseo, cli, new Set(requested.map(({ repository_key }) => repository_key)));
    let unavailable = Boolean(repository_errors?.length);
    let github: MergeApprovalGitHub | undefined;
    const defaultBranches = new Map<string, string>();
    for (const { repository_key: repositoryKey, items } of requested) {
      const location = locations.get(repositoryKey);
      if (!location) continue;
      const { cwd } = location;
      const checkout = await mergeApprovalCheckout(cli, cwd, repositoryKey, approver);
      if (!checkout) continue;
      if (!github) {
        try {
          github = await MergeApprovalGitHub.connect(cli, approver, reviewAttempts);
        } catch {
          return { approvals, unavailable: true };
        }
      }
      const { repository, policy } = checkout;
      let base = defaultBranches.get(repository);
      if (!base) {
        try {
          base = await github.defaultBranch(repository);
          defaultBranches.set(repository, base);
        } catch {
          unavailable = true;
          continue;
        }
      }
      const seen = new Set<number>();
      for (const item of items) {
        const number = approvalNumber(item);
        if (!number || seen.has(number)) continue;
        seen.add(number);
        try {
          const offer = await github.offer({ repository, number }, policy, base);
          if (offer) {
            approvals.push({ ...offer, repositoryKey, deliverable: item.deliverable,
              scope: { kind: "global" }, revision: item.updated_at });
          }
        } catch {
          unavailable = true;
        }
      }
    }
    return { approvals, unavailable };
  });

  server.handle(boardMergeApproveRpc, (input, { paseo }) => mutate(input, async () => {
    const cli = await BoardCli.forRequest();
    const approver = configuredApprover(cli);
    if (!approver || input.approver !== approver) throw new Error(changedApproval);
    const { cwd } = await globalLocation(paseo, cli, input.repositoryKey);
    const checkout = await mergeApprovalCheckout(cli, cwd, input.repositoryKey, approver);
    if (!checkout || checkout.repository !== input.repository) throw new Error(changedApproval);
    const item = await readTargetItem(cli, checkout.cwd, input);
    if (item.updated_at !== input.revision || approvalNumber(item) !== input.number) throw new Error(changedApproval);

    const github = await MergeApprovalGitHub.connect(cli, approver, reviewAttempts);
    const base = await github.defaultBranch(checkout.repository);
    return github.approve(input, checkout.policy, base);
  }));

  server.handle(boardQueueActionRpc, (input, { paseo }) => mutate(input, async () => {
    const cli = await BoardCli.forRequest(legacySend);
    const { location, item } = await readTarget(paseo, cli, input);
    if (item.updated_at !== input.revision) {
      throw new Error("The deliverable changed. Refresh Queue before acting.");
    }
    if (input.kind === "defer-question") {
      const question = actionableQuestion(item, input.questionId);
      if (item.status === "done" || question.derived?.scheduled
        || (question.state !== "with_owner" && !linkedOwnerRequest(item, question.id))) {
        throw new Error("This question is no longer waiting in Queue.");
      }
    }
    if (input.kind === "done") {
      if (item.waiting_on_others?.length) throw new Error("This deliverable has active outside waits.");
      const number = approvalNumber(item);
      const approver = number && configuredApprover(cli);
      const checkout = approver && await mergeApprovalCheckout(cli, location.cwd, item.repository_key, approver);
      if (number && approver && checkout) {
        const { repository, policy } = checkout;
        const github = await MergeApprovalGitHub.connect(cli, approver, reviewAttempts);
        const base = await github.defaultBranch(repository);
        if (await github.approvalPending({ repository, number }, policy, base)) {
          throw new Error("Use the verified approval in Queue for this pull request.");
        }
      }
    }
    return cli.queueAction(location.cwd, input);
  }));

  server.handle(boardActionRpc, (input, { paseo }) => mutate(input, async () => {
    const cli = await BoardCli.forRequest(legacySend);
    const { location, item, routes, ownerTitle, answerOther } = await prepare(paseo, cli, input);
    const confirmed = input.confirmedRecipients;
    if (routes.length !== confirmed.length || routes.some(({ kind, agentId }, i) =>
      kind !== confirmed[i].kind || agentId !== confirmed[i].agentId)) {
      throw new Error("The recipients changed. Review the refreshed recipients before confirming again.");
    }
    const ownerName = (await cli.list(location.cwd, input.deliverable)).project_owner;
    const action = input.kind === "answer" && answerOther ? { ...input, other: answerOther } : input;
    const text = messages(item, action, ownerName, ownerTitle);
    const plan = routes.map(({ handle: _handle, ...recipient }) => {
      const message = text[recipient.kind];
      if (!message) throw new Error("A message for the board action was unavailable.");
      return { ...recipient, message };
    });
    const result = await cli.mutate(location.cwd, action, plan, ownerName);
    let updated = result.item;
    const deliveries: RpcOutput<typeof boardActionRpc>["deliveries"] = [];
    for (const [index, { handle, ...recipient }] of routes.entries()) {
      let status: "accepted" | "unconfirmed" = "unconfirmed";
      if (action.kind === "answer") {
        const version = result.item.questions.find(question => question.id === action.questionId)?.answer?.at;
        const id = version && await supportsDurableAnswers(handle.address.serverId) ?
          messageIdentity(item.repository_key, item.deliverable, action.questionId, version) : undefined;
        const outcome = await deliverRecordedAnswer(paseo, cli, item.repository_key, { handle, ...recipient },
          plan[index].message, id);
        status = outcome === "accepted" ? outcome : "unconfirmed";
      } else {
        try {
          const agent = (await handle.refresh())?.agent;
          if (agent?.id === recipient.agentId && agent.workspaceId === recipient.workspaceId
            && !agent.internal && !agent.archivedAt) {
            await verifyRecipientCheckout(paseo, cli, item.repository_key, recipient.workspaceId, agent.cwd);
            await handle.send(plan[index].message, { activeTurnBehavior: "queue" });
            status = "accepted";
          }
        } catch {
          // A failed refresh or send leaves the saved delivery unconfirmed.
        }
      }
      ({ item: updated } = await cli.recordDelivery(location.cwd, input, result.receipt_id, recipient.agentId, status));
      deliveries.push({ ...recipient, status });
    }
    return { item: updated, deliveries };
  }));
}


export async function receiveMirrorAnswer(link: MirrorLink, event: MirrorEvent, sourceHolder: string, receiptCli: BoardCli,
  connectDaemon = connectLocalDaemon) {
  const deliverable = slug.safeParse(event.deliverable);
  const questionId = slug.safeParse(event.question);
  if (!deliverable.success || !questionId.success || !event.questionVersion || !event.displayedVersion ||
      event.routingVersion !== 2 || event.intent !== "decision" || event.sourcePerson !== sourceHolder ||
      !event.actor || event.actor !== event.authorityPerson || !event.authorityKind || event.consentRevision === undefined ||
      (event.retryOf !== undefined && event.retryOf >= event.sequence)) return "blocked" as const;
  const eventId = messageIdentity(link.origin, link.key, link.source, event.sequence);
  const target = { repositoryKey: link.key, deliverable: deliverable.data, scope: { kind: "global" as const } };
  const receiptTarget: MirrorReceiptTarget = {
    deliverable: deliverable.data, question: questionId.data,
    remote: { event: eventId, source: link.source, actor: event.actor, version: event.questionVersion,
      displayed_version: event.displayedVersion, source_person: sourceHolder,
      authority: event.authorityKind, consent_revision: event.consentRevision },
    previous: event.retryOf === undefined ? undefined : messageIdentity(link.origin, link.key, link.source, event.retryOf),
  };
  let saved = await receiptCli.mirrorReceipt(link, receiptTarget);
  if (saved.mismatch) return "blocked" as const;
  const recorded = saved.receipt?.recipients[0];
  if (recorded?.status === "accepted") return "delivered" as const;
  if (recorded?.status === "unconfirmed") return "uncertain" as const;
  if (recorded?.status === "not_sent") return "blocked" as const;
  const stopPending = async (agentId: string) => {
    const outcome = saved.attempted ? "unconfirmed" : "not_sent";
    await receiptCli.recordDelivery(link.checkout, target, eventId, agentId, outcome);
    return outcome === "unconfirmed" ? "uncertain" as const : "blocked" as const;
  };
  if (event.reconcileOnly) return recorded ? stopPending(recorded.agentId) : "blocked" as const;
  if (!event.text || event.feedback) return "blocked" as const;
  const legacySend = process.env.AGENT_KIT_WORK_BOARD_SEND === "true";
  const cli = await BoardCli.forRequest(legacySend);
  const verifyAuthority = async (recorded = false) => {
    const verdict = await cli.authorizeMirrorDecision(link, event.sequence,
      recorded ? receiptTarget : undefined);
    return verdict.authorized && verdict.consentRevision === event.consentRevision;
  };
  if (!await verifyAuthority(!!recorded)) return recorded ? stopPending(recorded.agentId) : "blocked" as const;
  const daemon = await connectDaemon();
  try {
    const { paseo, durable } = daemon;
    if (!saved.receipt && receiptTarget.previous) {
      if (!(await cli.recordMirrorResend(link, event.sequence, receiptTarget)).recorded) return "blocked" as const;
      saved = await cli.mirrorReceipt(link, receiptTarget);
      if (saved.mismatch || !saved.receipt) return "blocked" as const;
    }
    if (!saved.receipt) {
      const current = await readTarget(paseo, cli, target);
      const question = current.item.questions.find(row => row.id === questionId.data);
      if (!question || question.resolution) return "withdrawn" as const;
      if (question.answer) return "answered_locally" as const;
      if (question.outside_wait || question.agent_check?.state === "checking") return "blocked" as const;
      const ownerName = (await cli.list(current.location.cwd, deliverable.data)).project_owner;
      const choice = event.text;
      const action: Action = {
        ...target, revision: current.item.updated_at, kind: "answer", questionId: questionId.data,
        text: choice, note: choice && event.note || undefined,
        other: choice && event.other && question.choices.length ? true : undefined, confirmedRecipients: [],
      };
      let prepared;
      try {
        prepared = await prepare(paseo, cli, action);
      } catch {
        const latest = (await cli.show(current.location.cwd, deliverable.data)).item;
        const fresh = latest.questions.find(row => row.id === questionId.data);
        if (!fresh || fresh.resolution) return "withdrawn" as const;
        if (fresh.answer) return "answered_locally" as const;
        if (latest.updated_at !== current.item.updated_at) throw new Error("Work Board changed while resolving the recipient.");
        return "blocked" as const;
      }
      const { handle: _handle, ...recipient } = prepared.routes[0];
      const actor = event.authorityKind === "project_owner" ? "Project owner" : "Source holder";
      const message = messages(prepared.item, action, actor).primary;
      try {
        await cli.mutate(prepared.location.cwd, action, [{ ...recipient, message }], ownerName, receiptTarget.remote);
      } catch {
        const latest = (await cli.show(prepared.location.cwd, deliverable.data)).item;
        const fresh = latest.questions.find(row => row.id === questionId.data);
        if (!fresh || fresh.resolution) return "withdrawn" as const;
        saved = await cli.mirrorReceipt(link, receiptTarget);
        if (saved.mismatch) return "blocked" as const;
        if (!saved.receipt && fresh.answer) return "answered_locally" as const;
        if (!saved.receipt && latest.updated_at !== prepared.item.updated_at) throw new Error("Work Board changed before the answer was saved.");
        if (!saved.receipt) return "blocked" as const;
      }
      if (!saved.receipt) saved = await cli.mirrorReceipt(link, receiptTarget);
    }
    if (saved.mismatch) return "blocked" as const;
    const recipient = saved.receipt?.recipients[0];
    if (!recipient) throw new Error("Work Board answer has no delivery receipt.");
    if (recipient.status === "accepted") return "delivered" as const;
    if (recipient.status === "unconfirmed") return "uncertain" as const;
    if (recipient.status === "not_sent") return "blocked" as const;
    if (!await verifyAuthority(true)) return stopPending(recipient.agentId);
    const { reserved } = await cli.reserveMirrorAttempt(link, eventId, durable);
    const outcome = reserved ? await deliverRecordedAnswer(paseo, cli, link.key,
      { ...recipient, handle: paseo.agents.ref(recipient.agentId) }, recipient.message, durable ? eventId : undefined)
      : "unconfirmed";
    if (outcome === "unconfirmed" && durable && reserved) {
      throw new Error("Work Board delivery will resume with the same message ID.");
    }
    await cli.recordDelivery(link.checkout, target, eventId, recipient.agentId, outcome);
    return outcome === "accepted" ? "delivered" as const : outcome === "not_sent" ? "blocked" as const : "uncertain" as const;
  } finally {
    await daemon.close();
  }
}
