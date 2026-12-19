import type { BoardItem } from "../shared/board";
import { boardLinkLabels } from "../shared/board-links";
import { ownerRequestCopy } from "../shared/question-copy";
import { activeDeliverableWait, activeSince, ownerRequests } from "./view-data";

export const lifecycle = ["Building", "In review", "Approved", "In release", "Done"] as const;
const stages = { building: "Building", in_review: "In review", approved: "Approved", in_release: "In release" } as const;
type Stage = typeof lifecycle[number];
type Event = BoardItem["activity"][number];
type Milestone = NonNullable<BoardItem["derived"]["lifecycle"]>;

function legacyMilestone(events: Event[], hasPr: boolean): Milestone | undefined {
  for (const [index, event] of events.entries()) {
    const { text } = event;
    if (hasPr && text === "Started work") {
      const restart = events.slice(index + 1).some(({ text }) => text === "Marked done");
      const newerLink = events.slice(0, index).some(({ text }) => text === "Updated links");
      if (restart && newerLink) return;
      if (!restart) continue;
    }
    if (/^(?:Started work$|Changes requested\b)/i.test(text)) return { ...event, stage: "building" };
    if (/^Release integration started\b/i.test(text)) return { ...event, stage: "in_release" };
    if (/^Approved(?: after review\b| by\b|[.!]?$)/i.test(text)) return { ...event, stage: "approved" };
  }
}

export function deliverableProgress(item: BoardItem) {
  const events = [...item.activity].sort((a, b) => Date.parse(b.at) - Date.parse(a.at));
  const evidence = item.derived.lifecycle ?? legacyMilestone(events, Boolean(item.pr));
  const review = item.pr?.review?.trim().toLowerCase();
  const wait = activeDeliverableWait(item);
  const requests = ownerRequests(item);
  const outside = item.waiting_on_others?.[0] ?? item.outside_wait;
  const blocked = item.status === "blocked" || item.blockers.length > 0;
  const recordedWait = item.derived.wait_reasons?.find(({ kind }) => kind === "ci" || kind === "time" || kind === "dependency");
  const answeredWait = item.derived.answered_wait ? item.owner_wait : undefined;
  let stage: Stage | undefined;
  if (item.status === "done") stage = "Done";
  else if (evidence) stage = stages[evidence.stage];
  else if (review === "changes_requested") stage = "Building";
  else if (review === "approved") stage = "Approved";
  else if (item.status === "in_review" || item.pr) stage = "In review";
  else if (blocked || item.status === "in_progress") stage = "Building";
  if (item.superseded) stage = undefined;
  const attention = item.superseded || stage === "Done" ? undefined
    : requests.length ? "Needs you"
    : recordedWait ? `Waiting on ${recordedWait.subject}`
    : blocked ? "Blocked" : outside ? "Waiting on others" : wait ? "Waiting"
    : answeredWait ? "Answered, agent to act"
    : item.derived.needs_owner ? "Needs an owner"
    : item.derived.scheduled_only ? "Scheduled" : undefined;
  const label = item.superseded ? "Superseded"
    : attention === "Waiting on others" && outside ? `Waiting on ${outside.person}`
    : attention ?? (stage === "Building" ? "In progress" : stage ?? "Planned");
  const block = [...item.blockers].sort((a, b) => Date.parse(b.since) - Date.parse(a.since))[0];
  const recordedBlock = recordedWait && item.blockers.find((entry) =>
    entry.kind === recordedWait.kind && entry.since === recordedWait.since && !entry.resolved_at);
  const outsideReason = outside && { text: outside.reason, since: outside.since, person: outside.person };
  const reason = item.superseded ? { text: item.superseded.reason, since: item.superseded.at }
    : recordedWait && recordedBlock ? { text: recordedBlock.text, since: recordedWait.since, person: recordedWait.subject }
    : attention === "Answered, agent to act" && answeredWait
      ? { text: answeredWait.reason, since: answeredWait.since }
    : attention === "Blocked" ? block ?? outsideReason
    : attention === "Waiting on others" ? outsideReason
      : wait && (attention === "Waiting" || requests.some(({ question }) => !question))
        ? { text: wait.reason, since: activeSince(wait.since, wait.derived?.activation_at), person: wait.for } : undefined;
  return { stage, label, attention, reason, latest: events[0]?.at, events, evidence };
}

function contentKey(text: string) {
  return boardLinkLabels(text).trim().replace(/[.!?]+$/, "").toLowerCase();
}

export function deliverableAbout(item: BoardItem) {
  const title = contentKey(item.title);
  return item.about?.filter((point) => contentKey(point) !== title) ?? [];
}

export function deliverableNext(item: BoardItem) {
  if (!item.next || item.status === "done") return undefined;
  const next = item.next.trim().replace(/^Reviewed and approved\.\s*/i, "");
  const key = contentKey(next);
  return next && !item.checklist.some(({ text }) => contentKey(text) === key)
    && !deliverableAbout(item).some((point) => contentKey(point) === key) ? next : undefined;
}

export function deliverableNextCopy(item: BoardItem) {
  const next = deliverableNext(item)?.replace(/^Idle[;,. ]+next:\s*/i, "");
  return next ? ownerRequestCopy(next, "") : undefined;
}

export function deliverableHistory({ events, evidence }: ReturnType<typeof deliverableProgress>) {
  const seen = new Set<string>();
  const entries = events.filter(({ text, agent }) => {
    if (/^(?:Updated next action$|(?:Asked|Answered|Resolved|Routed to owner|Acknowledged|Added note to) [\w-]+(?:$|:|,))/i.test(text)) return false;
    const key = JSON.stringify([agent, text]);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  const heading = evidence?.stage === "approved" ? "Review approved"
    : evidence?.stage === "in_release" ? "Release integration started"
    : evidence?.stage === "building" && /changes[ _]requested/i.test(evidence.text) ? "Changes requested" : undefined;
  const featured = heading ? evidence : entries[0];
  return { featured, heading, entries: entries.filter((entry) => !featured
    || entry.at !== featured.at || entry.text !== featured.text || entry.agent !== featured.agent) };
}
