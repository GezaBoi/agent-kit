import type { BoardItem } from "./board";
import { boardCodeAndLinkSpans, boardLinkLabels } from "./board-links";

type Question = BoardItem["questions"][number];

function readableLead(text: string) {
  const label = boardLinkLabels(text);
  return label.length > 0 && label.length <= 160
    && !/(?:file:\/\/|(?:^|\s)(?:\/[\w.-]+\/|[a-z]:\\)|\bq-[\w-]+\b|\b[0-9a-f]{7,40}\b|\b(?:exact head|PR \d+)\b|#\d+)/i.test(label);
}

export function ownerRequestCopy(text: string, fallback = "Review the owner request") {
  const firstLine = text.trim().split(/\r?\n/, 1)[0].trim();
  if (readableLead(firstLine)) {
    return { headline: firstLine, details: text.trim().slice(firstLine.length).trim() };
  }
  const firstSentence = firstLine.match(/^.+?[.!?](?=\s|$)/)?.[0];
  if (firstSentence && readableLead(firstSentence)) {
    return { headline: firstSentence, details: text.trim().slice(firstSentence.length).trim() };
  }
  return { headline: fallback, details: text.trim() };
}

export function questionCopy({ headline, text: original }: Pick<Question, "headline" | "text">, fallback = "Review the owner question") {
  const appendixStart = original.search(/\n\n(?:Tailnet preview(?: \(view only\))?: https:\/\/|Local preview: http:\/\/127\.0\.0\.1:)/);
  const text = appendixStart < 0 ? original : original.slice(0, appendixStart);
  const appendix = appendixStart < 0 ? "" : original.slice(appendixStart).trim();
  const background = (...parts: string[]) => [...parts, appendix].filter(Boolean).join("\n\n");
  headline = headline?.trim();
  const lead = headline && readableLead(headline) ? { headline, details: text.trim() === headline ? "" : text }
    : ownerRequestCopy(text, fallback);
  const plain = {
    headline: lead.headline,
    details: background(headline && headline !== lead.headline ? headline : "", lead.details),
    parts: [],
  };
  const spans = boardCodeAndLinkSpans(text);
  const marks = [...text.matchAll(/(?:^|\s)\(([a-z])\)\s+/gi)].filter((mark) => {
    const marker = mark.index + mark[0].indexOf("(");
    return !spans.some(({ start, end }) => marker >= start && marker < end);
  });
  const sequential = marks.length >= 2 && marks.every((mark, index) =>
    mark[1].toLowerCase().charCodeAt(0) === 97 + index);
  if (!sequential) return plain;
  let finalContext = "";
  const parts = marks.map((mark, index) => {
    const next = marks[index + 1]?.index;
    const part = text.slice(mark.index + mark[0].length, next).trim();
    if (next !== undefined) return part.replace(/\s+and$/i, "").replace(/;$/, "");
    const paragraph = part.search(/\r?\n\s*\r?\n/);
    if (paragraph < 0) return part;
    finalContext = part.slice(paragraph).trim();
    return part.slice(0, paragraph).trim();
  });
  if (parts.some((part) => !part)) return plain;
  const intro = text.slice(0, marks[0].index).trim();
  const title = [headline, intro].find((text): text is string => Boolean(text && readableLead(text))) || fallback;
  const keyPoints = parts.slice(0, 3).filter(readableLead);
  return {
    headline: title,
    details: background(...[...new Set([headline, intro])].filter((text): text is string => Boolean(text && text !== title)),
      ...parts.flatMap((part, i) => i >= 3 || !readableLead(part) ? [`(${String.fromCharCode(97 + i)}) ${part}`] : []),
      finalContext),
    parts: keyPoints,
  };
}

export function choiceNeedsNote(question: Question, index: number, wait: BoardItem["owner_wait"]) {
  const designReview = question.preview || (wait?.question_id === question.id && wait.design_url && wait.design_workspace);
  return Boolean(question.choice_details?.[index]?.requires_note
    || (designReview && question.choices[index]?.toLowerCase() === "revise"));
}

const unsafeMessageChar = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Quotation_Mark}]/gu;

export function quoteBoardMessage(value: string) {
  return JSON.stringify(value).replace(unsafeMessageChar, (char) => {
    if (char === '"') return char;
    return Array.from({ length: char.length }, (_, i) =>
      "\\u" + char.charCodeAt(i).toString(16).padStart(4, "0")).join("");
  });
}

export function discussionContext(item: BoardItem, question: Question) {
  const { headline, parts, details } = questionCopy(question);
  const linked = item.owner_wait?.question_id === question.id ? item.owner_wait.design_url : undefined;
  const preview = linked ?? question.preview?.tailnet_url ?? question.preview?.local_url;
  const choices = question.choices.map((label, index) =>
    `${quoteBoardMessage(label)}${choiceNeedsNote(question, index, item.owner_wait) ? " (note required)" : ""}`);
  if (question.free_text_allowed) choices.push("a custom answer");
  const background = [...details].slice(0, 1600).join("");
  return [
    `I'd like to discuss this Work Board question before deciding. Keep it open until I give an explicit answer.`,
    `Deliverable: ${quoteBoardMessage(item.title)}`,
    `Question: ${quoteBoardMessage(headline)}`,
    ...parts.map((part) => `- ${quoteBoardMessage(part)}`),
    preview && `Preview: ${quoteBoardMessage(preview)}`,
    choices.length && `Choices: ${choices.join(", ")}`,
    background && `Background: ${quoteBoardMessage(background + (background.length < details.length ? "…" : ""))}`,
    `Board reference: ${item.deliverable} / ${question.id}`,
  ].filter(Boolean).join("\n");
}

export function ownerWaitDiscussionContext(item: BoardItem, wait: NonNullable<BoardItem["owner_wait"]>) {
  return [
    "I'd like to start this Work Board to-do together. Keep the to-do open until I mark it done.",
    `Deliverable: ${quoteBoardMessage(item.title)}`,
    `Reason: ${quoteBoardMessage(wait.reason)}`,
    `Waiting since: ${wait.since}`,
    `Board reference: ${item.deliverable}`,
  ].join("\n");
}
