import type { BoardItem } from "../shared/board";
import { boardLinkLabels } from "../shared/board-links";
import { activeSince, ownerQuestions, visibleOwnerWait } from "./view-data";

export const lifecycle = ["Building", "In review", "Approved", "In release", "Done"] as const;
type Stage = typeof lifecycle[number];
type Event = BoardItem["activity"][number];

function milestone(text: string): Stage | undefined {
  if (/^(?:Started work|Changes requested\b)/i.test(text)) return "Building";
  if (/^Release integration started\b/i.test(text)) return "In release";
  if (/^Approved(?: after review\b| by\b|[.!]?$)/i.test(text)) return "Approved";
}

export function deliverableProgress(item: BoardItem) {
  const events = [...item.activity].sort((a, b) => Date.parse(b.at) - Date.parse(a.at));
  const evidence = events.map(({ text }) => milestone(text)).find(Boolean);
  const review = item.pr?.review?.trim().toLowerCase();
  const wait = visibleOwnerWait(item);
  const question = ownerQuestions(item)[0];
  const outside = item.waiting_on_others?.[0] ?? item.outside_wait;
  const blocked = item.status === "blocked" || item.blockers.length > 0;
  let stage: Stage | undefined;
  if (item.status === "done") stage = "Done";
  else if (review === "changes_requested") stage = "Building";
  else if (evidence === "In release") stage = evidence;
  else if (review === "approved" || evidence === "Approved") stage = "Approved";
  else if (item.status === "in_review" || item.pr) stage = "In review";
  else if (evidence === "Building" || blocked || item.status === "in_progress") stage = "Building";
  const attention = stage === "Done" ? undefined
    : question || (!item.claim && wait && item.derived.waiting_on_you) ? "Needs you"
    : blocked ? "Blocked" : outside ? "Waiting on others" : wait ? "Waiting on owner"
    : item.derived.scheduled_only ? "Scheduled" : undefined;
  const label = attention ?? (stage === "Building" ? "In progress" : stage ?? "Planned");
  const block = item.blockers.find(({ text }) => text.trim()) ?? item.blockers[0];
  const reason = attention === "Blocked" ? outside
    ? { text: outside.reason, since: outside.since, person: outside.person } : block
    : attention === "Waiting on others" && outside
      ? { text: outside.reason, since: outside.since, person: outside.person }
      : (attention === "Needs you" || attention === "Waiting on owner") && wait && !question
        ? { text: wait.reason, since: activeSince(wait.since, wait.derived?.activation_at), person: wait.for } : undefined;
  return { stage, label, attention, reason, latest: events[0]?.at, events };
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

export function deliverableHistory(events: Event[]) {
  const seen = new Set<string>();
  const entries = events.filter(({ text, agent }) => {
    if (/^(?:Updated next action$|(?:Asked|Answered|Resolved|Routed to owner|Acknowledged|Added note to) [\w-]+(?:$|:|,))/i.test(text)) return false;
    const key = JSON.stringify([agent, text]);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  const featured = entries.find(({ text }) => milestone(text) === "Approved" || milestone(text) === "In release")
    ?? entries[0];
  return { featured, entries: entries.filter((entry) => entry !== featured) };
}
