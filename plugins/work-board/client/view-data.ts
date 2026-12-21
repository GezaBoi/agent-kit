import { linkedOwnerRequest, type BoardItem } from "../shared/board";
import { ownerRequestCopy, questionCopy } from "../shared/question-copy";
import { decisionOpen, ownerQuestions } from "../shared/question-timeline";

export { ownerQuestions } from "../shared/question-timeline";

type Question = BoardItem["questions"][number];
type OwnerRequest = { text: string; since: string } & (
  { question: Question } | { question: null; wait: NonNullable<BoardItem["owner_wait"]> }
);
const waitingWarningMs = 2 * 60 * 60_000;

export function projectItems(items: BoardItem[]) {
  return items.filter(({ status, derived }) => status !== "done" || derived.active);
}

export function recentlyDone<T extends { item: BoardItem }>(rows: T[]) {
  return rows.filter(({ item }) => item.derived.recently_done)
    .sort((a, b) => Date.parse(b.item.done_at ?? b.item.updated_at) - Date.parse(a.item.done_at ?? a.item.updated_at))
    .slice(0, 10);
}

export function questionState(question: Question, now: number, followedUp = false) {
  if (question.state === "resolved" && followedUp) return "followed-up";
  if (question.state === "answered" && question.answer) {
    return now - Date.parse(question.answer.at) >= waitingWarningMs ? "overdue" : "waiting";
  }
  return question.state;
}

export function visibleOwnerWait(item: BoardItem) {
  return item.derived.owner_wait_suppressed || item.owner_wait?.derived?.scheduled ? null : item.owner_wait;
}

export function activeDeliverableWait(item: BoardItem) {
  const wait = visibleOwnerWait(item);
  const linked = wait?.question_id ?? wait?.derived?.linked_question_id;
  return linked && !item.questions.some((question) => question.id === linked && decisionOpen(question)) ? null : wait;
}

export function ownerRequests(item: BoardItem): OwnerRequest[] {
  if (item.status === "done") return [];
  const requests: OwnerRequest[] = ownerQuestions(item).map((question) => ({
    question, text: question.text, since: ownerQuestionSince(question),
  }));
  const wait = activeDeliverableWait(item);
  if (!wait || !item.derived.waiting_on_you) return requests;
  const since = activeSince(wait.since, wait.derived?.activation_at);
  const linked = wait.question_id ?? wait.derived?.linked_question_id;
  if (!linked) {
    requests.push({ question: null, wait, text: wait.reason, since });
  } else if (linkedOwnerRequest(item, linked) && !requests.some(({ question }) => question?.id === linked)) {
    const question = item.questions.find(({ id }) => id === linked);
    if (question) requests.push({ question, text: question.text, since });
  }
  return requests;
}

export function outsideCheckInDue(wait: { next_check_in_at: string }, now: number) {
  return Date.parse(wait.next_check_in_at) <= now;
}

export function ownerAttentionCount(requests: number, outside: number, reviews: number) {
  return requests + outside + Number(reviews > 0);
}

export function hasCurrentWork(item: BoardItem) {
  return !item.derived.scheduled_only;
}

export function currentAgentWork(agent: { id: string; labels: Readonly<Record<string, string>> }, items: BoardItem[]) {
  const active = items.filter(({ status }) => status !== "done");
  const claimed = active.filter(({ claim }) => claim?.by === agent.id);
  if (claimed.length === 1) return claimed[0];
  const linked = active.filter(({ deliverable }) => deliverable === agent.labels.deliverable);
  return linked.length === 1 ? linked[0] : undefined;
}

export function activeSince(since: string, activation?: string) {
  return activation && Date.parse(activation) > Date.parse(since) ? activation : since;
}

export function ownerQuestionSince(question: Question) {
  return activeSince(question.with_owner_at ?? question.asked_at, question.derived?.activation_at);
}

export function ownerQuestionOrder(a: Question, b: Question) {
  return Date.parse(ownerQuestionSince(a)) - Date.parse(ownerQuestionSince(b));
}

export function urgentItemOrder(a: BoardItem, b: BoardItem) {
  const urgency = (item: BoardItem) => {
    const wait = visibleOwnerWait(item);
    return wait ? activeSince(wait.since, wait.derived?.activation_at) : item.blockers[0]?.since ?? item.updated_at;
  };
  return Number(a.derived.attention_suppressed) - Number(b.derived.attention_suppressed)
    || Date.parse(urgency(a)) - Date.parse(urgency(b));
}

export function scheduledFromLabel(input: string, year?: "numeric") {
  // Format the original wall date in UTC so the viewer's time zone cannot change it.
  const day = new Intl.DateTimeFormat("en-GB", {
    weekday: "short", day: "numeric", month: "short", year, timeZone: "UTC",
  }).format(new Date(input.slice(0, 10))).replace(",", "");
  const time = input.split("T")[1];
  return `from ${day}${time ? ` at ${time}` : ""}`;
}

type LaterRow = ReturnType<typeof questionCopy> & {
  key: string;
  at: string;
  label: string;
  preview?: Question["preview"];
  reviewUrl?: string;
};

export function laterRows(item: BoardItem): LaterRow[] {
  if (item.status === "done") return [];
  const rows: LaterRow[] = [];
  for (const question of item.questions) {
    const schedule = question.derived;
    if (!question.outside_wait && question.agent_check?.state !== "checking" && schedule?.scheduled && schedule.activation_at && schedule.activation_input) {
      rows.push({ key: questionKey(item, question.id), ...questionCopy(question, "Review the scheduled question"),
        preview: question.preview, reviewUrl: item.owner_wait?.question_id === question.id ? item.owner_wait.design_url : undefined,
        at: schedule.activation_at, label: scheduledFromLabel(schedule.activation_input) });
    }
  }
  const wait = item.owner_wait;
  const schedule = wait?.derived;
  if (wait && !wait.question_id && schedule?.scheduled && schedule.activation_at
    && schedule.activation_input && !schedule.linked_question_id) {
    rows.push({ key: questionKey(item, "wait/standalone"), ...ownerRequestCopy(wait.reason, "Review the scheduled request"),
      parts: [],
      at: schedule.activation_at, label: scheduledFromLabel(schedule.activation_input) });
  }
  return rows;
}

export const overviewAnswerMutationKey = (hostId: string) => ["work-board", hostId, "overview-answer"] as const;

export function questionKey(item: BoardItem, questionId: string) {
  return `${item.repository_key}/${item.deliverable}/${questionId}`;
}

export function answerFeedback(item: BoardItem, recent: ReadonlySet<unknown>) {
  const visible = new Map<string, boolean>();
  for (const receipt of item.delivery_receipts) {
    const questionId = receipt.question_id;
    if (receipt.kind !== "answer" || !questionId) continue;
    const showAccepted = recent.has(questionKey(item, questionId));
    if (showAccepted || receipt.recipients.some(({ status }) => status !== "accepted")) {
      visible.set(questionId, showAccepted);
    }
  }
  return Array.from(visible, ([questionId, showAccepted]) => ({ questionId, showAccepted }));
}

export function questionThreads(questions: Question[]) {
  questions = questions.filter(({ derived }) => !derived?.scheduled);
  const ids = new Set(questions.map(({ id }) => id));
  const children = new Map(questions.flatMap((question) =>
    question.follow_up_to ? [[question.follow_up_to, question] as const] : []));
  const roots = questions.filter(({ follow_up_to }) => !follow_up_to || !ids.has(follow_up_to));
  const threads = roots.map((root) => {
    const thread = [root];
    for (let child = children.get(root.id); child; child = children.get(child.id)) {
      thread.push(child);
    }
    return thread;
  });
  return threads.sort((a, b) => Number(Boolean(a.at(-1)?.answer)) - Number(Boolean(b.at(-1)?.answer)));
}

export function overdueThreads(item: BoardItem, now: number) {
  return questionThreads(item.questions).filter((thread) =>
    thread.some((question) => questionState(question, now) === "overdue"));
}
