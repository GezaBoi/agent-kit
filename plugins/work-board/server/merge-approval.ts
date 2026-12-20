import { execFile } from "node:child_process";
import { homedir } from "node:os";
import { promisify } from "node:util";
import { z } from "zod";
import { githubHead, githubLogin, githubRepository, mergeApprovalKey, type BoardItem } from "../shared/board";
import { BoardCli, runBoardProcess } from "./cli";

const exec = promisify(execFile);
const accountLogin = githubLogin.or(z.string().regex(/^[a-z0-9][a-z0-9-]*\[bot\](?![\s\S])/i));
const policySchema = z.object({
  branch_prefixes: z.array(z.string().min(1).refine((value) => value === value.trim())),
  authors: z.array(accountLogin),
  approvers: z.array(accountLogin).min(1),
}).refine(({ branch_prefixes, authors }) => branch_prefixes.length > 0 || authors.length > 0);
type Policy = z.output<typeof policySchema>;
type Pull = { repository: string; number: number };
type ReviewTarget = Pull & { head: string; approver: string };
type ReviewAttempt = { approver: string } & (
  { kind: "pending" } | { kind: "uncertain" } | { kind: "confirmed"; reviewId: number }
);
export type ReviewAttempts = Map<string, ReviewAttempt>;

const actor = z.object({ login: accountLogin });
const repoSchema = z.object({ full_name: githubRepository, default_branch: z.string().min(1) });
const pullSchema = z.object({
  number: z.number().int().positive(),
  state: z.enum(["open", "closed"]),
  draft: z.boolean(),
  user: actor.nullable(),
  base: z.object({ ref: z.string().min(1), repo: z.object({ full_name: githubRepository }) }),
  head: z.object({ sha: githubHead, ref: z.string().min(1) }),
});
const reviewsSchema = z.array(z.array(z.object({
  id: z.number().int().positive(),
  user: actor.nullable(),
  submitted_at: z.iso.datetime().nullish(),
  commit_id: githubHead.nullable(),
  state: z.enum(["PENDING", "COMMENTED", "APPROVED", "CHANGES_REQUESTED", "DISMISSED"]),
})));
const createdReview = z.object({
  id: z.number().int().positive(),
  user: actor,
  commit_id: githubHead,
  state: z.literal("APPROVED"),
  pull_request_url: z.string(),
});

export function approvalNumber(item: BoardItem) {
  const wait = item.owner_wait;
  return item.status === "waiting_on_owner" && item.derived.waiting_on_you && !item.derived.owner_wait_suppressed
    && !wait?.derived?.scheduled && !wait?.question_id ? wait?.pr_number : undefined;
}

export function configuredApprover(cli: BoardCli) {
  return githubLogin.safeParse(cli.mergeTrainApprover).data?.toLowerCase();
}

export async function mergeApprovalCheckout(cli: BoardCli, cwd: string, key: string, approver: string) {
  const checkout = await cli.mergeTrainCheckout(cwd);
  if (!checkout || checkout.repositoryKey !== key) return null;
  const origin = /^(?:https:\/\/github\.com\/|ssh:\/\/git@github\.com\/|git@github\.com:)([^/]+\/[^/]+)\/?(?![\s\S])/i.exec(checkout.origin);
  const repository = githubRepository.safeParse(origin?.[1].replace(/\.git$/i, "").toLowerCase()).data;
  const policy = policySchema.safeParse(checkout.settings).data;
  if (!repository || !policy?.approvers.some((login) => login.toLowerCase() === approver)) return null;
  return { cwd: checkout.cwd, repository, policy };
}

function endpoint({ repository, number }: Pull) {
  return `repos/${repository}/pulls/${number}`;
}

export const changedApproval = "This merge approval changed or is no longer available. Refresh Queue and review the current head.";
const unavailableGitHub = "Could not verify merge approval with GitHub. Check the host’s GitHub CLI authentication and refresh Queue.";
const unconfirmedReview = "GitHub did not confirm the approval. Check the PR’s reviews before taking any further action.";
const rejectedReview = "GitHub rejected the approval. Refresh Queue before confirming again.";

function httpResponse(stdout: string) {
  const headers = stdout.slice(0, 32 * 1024);
  const status = /^HTTP\/\d(?:\.\d)? ([1-5]\d{2})(?: [^\r\n]*)?\r?\n/.exec(headers);
  const end = /\r?\n\r?\n/.exec(headers);
  return status && end ? { status: Number(status[1]), body: stdout.slice(end.index + end[0].length) } : null;
}

export class MergeApprovalGitHub {
  private constructor(
    private readonly env: NodeJS.ProcessEnv, readonly approver: string, private readonly attempts: ReviewAttempts,
  ) {}

  static async connect(cli: BoardCli, approver: string, attempts: ReviewAttempts) {
    const env: NodeJS.ProcessEnv = { ...process.env, PATH: cli.path, GH_PROMPT_DISABLED: "1", GH_DEBUG: "" };
    return runBoardProcess(async () => {
      try {
        // Pin the token across /user verification and POST so a concurrent gh
        // account switch cannot substitute an unverified reviewer.
        const token = (await this.run(env, ["auth", "token", "--hostname", "github.com"])).trim();
        if (!token || /\s/.test(token)) throw new Error();
        const github = new MergeApprovalGitHub({ ...env, GH_TOKEN: token }, approver, attempts);
        const user = await github.api(actor, "user");
        if (user.login.toLowerCase() !== approver) throw new Error();
        return github;
      } catch {
        throw new Error(unavailableGitHub);
      }
    }, "read");
  }

  private static async run(env: NodeJS.ProcessEnv, args: string[], maxBuffer = 8 * 1024 * 1024) {
    const { stdout } = await exec("gh", args, {
      cwd: homedir(), env, shell: false, timeout: 8_000, killSignal: "SIGKILL", maxBuffer,
    });
    return stdout;
  }

  private async api<Schema extends z.ZodType>(
    schema: Schema, path: string, options: string[] = [],
  ): Promise<z.output<Schema>> {
    try {
      const stdout = await MergeApprovalGitHub.run(this.env, ["api", "--hostname", "github.com", "--method", "GET", path, ...options]);
      return schema.parse(JSON.parse(stdout)) as z.output<Schema>;
    } catch {
      // gh stderr, transport errors and schema errors may contain private content.
      throw new Error(unavailableGitHub);
    }
  }

  defaultBranch(repository: string) {
    return runBoardProcess(async () => {
      const repo = await this.api(repoSchema, `repos/${repository}`);
      if (repo.full_name.toLowerCase() !== repository) throw new Error(unavailableGitHub);
      return repo.default_branch;
    }, "read");
  }

  private async candidate(pr: Pull, policy: Policy, base: string) {
    const pull = await this.api(pullSchema, endpoint(pr));
    const author = pull.user?.login.toLowerCase();
    if (pull.number !== pr.number || pull.base.repo.full_name.toLowerCase() !== pr.repository || pull.base.ref !== base
      || pull.state !== "open" || pull.draft || !author || author === this.approver) return null;
    return policy.authors.some((login) => login.toLowerCase() === author)
      || policy.branch_prefixes.some((prefix) => pull.head.ref.startsWith(prefix)) ? pull.head.sha : null;
  }

  private async reviewState(pr: Pull, head: string) {
    const pages = await this.api(reviewsSchema, `${endpoint(pr)}/reviews?per_page=100`, ["--paginate", "--slurp"]);
    const reviews = pages.flat();
    const decisions = reviews.filter(({ user, state }) =>
      user?.login.toLowerCase() === this.approver && state !== "COMMENTED" && state !== "PENDING");
    if (decisions.some(({ submitted_at }) => !submitted_at)) throw new Error(unavailableGitHub);
    // Like the hosted review policy, use the latest decision even if it is
    // against a different head, then require an approval for this exact head.
    const latest = decisions.sort((a, b) =>
      Date.parse(b.submitted_at!) - Date.parse(a.submitted_at!) || b.id - a.id)[0];
    return { approved: latest?.state === "APPROVED" && latest.commit_id === head, reviews };
  }

  private async observedApproval(pr: ReviewTarget) {
    const key = mergeApprovalKey(pr);
    const attempt = this.attempts.get(key);
    const { approved, reviews } = await this.reviewState(pr, pr.head);
    const reconciled = attempt?.approver === this.approver && (attempt.kind === "uncertain" ? approved
      : attempt.kind === "confirmed" && reviews.some(({ id, state }) =>
        id === attempt.reviewId && (state === "APPROVED" || state === "DISMISSED")));
    if (reconciled && this.attempts.get(key) === attempt) this.attempts.delete(key);
    return { approved, reserved: !!attempt && !reconciled };
  }

  private async inspectCandidate(pr: Pull, policy: Policy, base: string) {
    const head = await this.candidate(pr, policy, base);
    if (!head) return null;
    const target = { ...pr, head, approver: this.approver };
    return { target, ...await this.observedApproval(target) };
  }

  offer(pr: Pull, policy: Policy, base: string) {
    return runBoardProcess(async () => {
      const current = await this.inspectCandidate(pr, policy, base);
      return current && !current.approved && !current.reserved
        && !this.attempts.has(mergeApprovalKey(current.target)) ? current.target : null;
    }, "read");
  }

  approvalPending(pr: Pull, policy: Policy, base: string) {
    return runBoardProcess(async () => {
      const current = await this.inspectCandidate(pr, policy, base);
      return current !== null && !current.approved;
    }, "read");
  }

  private async postReview(pr: ReviewTarget) {
    const path = endpoint(pr);
    try {
      const stdout = await MergeApprovalGitHub.run(this.env,
        ["api", "--hostname", "github.com", "--method", "POST", `${path}/reviews`, "--include",
          "--raw-field", "event=APPROVE", "--raw-field", `commit_id=${pr.head}`], 256 * 1024);
      const response = httpResponse(stdout);
      if (response?.status !== 201) return { kind: "uncertain" } as const;
      const review = createdReview.parse(JSON.parse(response.body));
      if (review.commit_id === pr.head && review.user.login.toLowerCase() === this.approver
        && review.pull_request_url.toLowerCase() === `https://api.github.com/${path}`) {
        return { kind: "approved", reviewId: review.id } as const;
      }
    } catch (error) {
      const failure = error as { code?: unknown; signal?: unknown; killed?: boolean; stdout?: unknown };
      if (failure.code === 1 && !failure.signal && !failure.killed && typeof failure.stdout === "string") {
        const response = httpResponse(failure.stdout);
        if (response && response.status >= 400 && response.status < 500 && response.status !== 408) {
          return { kind: "rejected" } as const;
        }
      }
    }
    return { kind: "uncertain" } as const;
  }

  approve(pr: ReviewTarget, policy: Policy, base: string) {
    return runBoardProcess(async () => {
      const key = mergeApprovalKey(pr);
      const previous = this.attempts.get(key);
      if (previous) {
        if (previous.kind !== "pending") {
          const { approved, reserved } = await this.observedApproval(pr);
          if (approved || !reserved) throw new Error(changedApproval);
        }
        throw new Error("An approval was already submitted for this head. Check the PR’s reviews.");
      }
      const attempt = { approver: this.approver, kind: "pending" } as const;
      this.attempts.set(key, attempt);
      try {
        const { approved } = await this.reviewState(pr, pr.head);
        if (approved || await this.candidate(pr, policy, base) !== pr.head) {
          throw new Error(changedApproval);
        }
        const result = await this.postReview(pr);
        if (result.kind === "uncertain") {
          this.attempts.set(key, { approver: this.approver, kind: "uncertain" });
          throw new Error(unconfirmedReview);
        }
        if (result.kind === "rejected") {
          // Recheck while the attempt is locked. The next explicit
          // confirmation will preflight again even if this read fails.
          await this.reviewState(pr, pr.head).catch(() => undefined);
          throw new Error(rejectedReview);
        }
        // GitHub can acknowledge creation before its review list exposes it.
        this.attempts.set(key, { approver: this.approver, kind: "confirmed", reviewId: result.reviewId });
        return { reviewId: result.reviewId };
      } finally {
        if (this.attempts.get(key) === attempt) this.attempts.delete(key);
      }
    });
  }
}
