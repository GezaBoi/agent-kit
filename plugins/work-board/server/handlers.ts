import type { PluginServerContext } from "@getpaseo/plugin/server";
import type { RpcInput } from "@getpaseo/plugin";
import {
  boardActionRpc,
  boardChatRpc,
  boardListRpc,
  boardPreviewRpc,
  boardShowRpc,
} from "../shared/board";
import { BoardCli } from "./cli";
import { openQuestion, resolveBoardChat, resolveRecipients } from "./recipients";
import { projects, resolveScope, type Daemon } from "./scope";

type Target = RpcInput<typeof boardShowRpc>;
type Preview = RpcInput<typeof boardPreviewRpc>;
type Action = RpcInput<typeof boardActionRpc>;

async function readTarget(paseo: Daemon, cli: BoardCli, target: Target) {
  const location = await resolveScope(paseo, target.scope);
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
    ownerTitle,
    routes: notice ? [...routes, { kind: "notice" as const, ...notice }] : routes,
  };
}

function messages(result: Awaited<ReturnType<BoardCli["mutate"]>>, owner?: string) {
  const { item } = result;
  if (result.kind === "answer") {
    if (!result.question.answer) throw new Error("The recorded answer was unavailable.");
    const { text, answer } = result.question;
    return { primary: `Board answer — ${item.deliverable}: "${text}" → Casey: "${answer.text}". Resume from here.` };
  }
  if (result.kind === "claim") {
    const suffix = item.claim?.note ? ` Note: "${item.claim.note}".` : "";
    return {
      primary: `Casey is handling "${item.title}" himself. Pause or work around it — don't ask again until he resumes it.${suffix}`,
      notice: `FYI — Casey claimed "${item.title}" directly (owner: ${owner}). No action needed from you unless he asks.`,
    };
  }
  const note = result.resume_note;
  const suffix = note ? ` Note: "${note}".` : "";
  return {
    primary: `Casey is done handling "${item.title}". Please resume.${suffix}`,
    // The design calls for a resume notice. Mirror its claim notice using the agreed resume wording.
    notice: `FYI — Casey finished handling "${item.title}" directly (owner: ${owner}). No action needed from you unless he asks.`,
  };
}

// Paseo 0.18 supplies the daemon SDK rather than a caller principal here. A client
// authorized to invoke the plugin acts as Casey. Scope IDs select daemon records;
// the CLI's Git identity and the persisted board determine every write and send.
export function registerBoardHandlers(server: Pick<PluginServerContext, "handle">) {
  const pending = new Set<string>();

  server.handle(boardListRpc, async ({ scope, deliverable }, { paseo }) => {
    const cli = await BoardCli.fromDaemonPath();
    if (scope.kind !== "global") {
      const { projectId, cwd } = await resolveScope(paseo, scope);
      return { repositories: [{ ...await cli.list(cwd, deliverable), projectId }] };
    }
    const [{ repositories }, directory] = await Promise.all([cli.listAll(deliverable), projects(paseo)]);
    return {
      repositories: repositories.map((row) => {
        const matches = directory.filter((project) => project.projectRootPath === row.cwd);
        return { ...row, projectId: matches.length === 1 ? matches[0].projectId : null };
      }),
    };
  });

  server.handle(boardShowRpc, async (input, { paseo }) => {
    const { item } = await readTarget(paseo, await BoardCli.fromDaemonPath(), input);
    return { item };
  });

  server.handle(boardChatRpc, async (input, { paseo }) => {
    const cli = await BoardCli.fromDaemonPath();
    const { item, location } = await readTarget(paseo, cli, input);
    const { agentId, title } = await resolveBoardChat(paseo, cli, location, item, input.destination);
    return { agentId, title };
  });

  server.handle(boardPreviewRpc, async (input, { paseo }) => {
    const { routes } = await prepare(paseo, await BoardCli.fromDaemonPath(), input);
    return { recipients: routes.map(({ handle: _handle, ...recipient }) => recipient) };
  });

  server.handle(boardActionRpc, async (input, { paseo }) => {
    const key = `${input.repositoryKey}/${input.deliverable}`;
    if (pending.has(key)) throw new Error("A board action is already in progress for this deliverable.");
    pending.add(key);
    try {
      const cli = await BoardCli.fromDaemonPath();
      const { location, routes, ownerTitle } = await prepare(paseo, cli, input);
      const result = await cli.mutate(location.cwd, input);
      const text = messages(result, ownerTitle);
      const deliveries = await Promise.all(routes.map(async ({ handle, ...recipient }) => {
        const message = text[recipient.kind];
        if (!message) throw new Error("A message for the recorded board action was unavailable.");
        try {
          await handle.send(message);
          return { ...recipient, status: "accepted" as const };
        } catch {
          // The daemon may have accepted the send before the SDK reported a failure.
          // The committed revision prevents the same action from sending again.
          return { ...recipient, status: "unconfirmed" as const };
        }
      }));
      return { item: result.item, deliveries };
    } finally {
      pending.delete(key);
    }
  });
}
