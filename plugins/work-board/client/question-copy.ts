import type { BoardItem } from "../shared/board";
import { boardCodeAndLinkSpans, boardLinkLabels } from "../shared/board-links";

type Question = BoardItem["questions"][number];

function readableLead(text: string) {
  const label = boardLinkLabels(text);
  return label.length > 0 && label.length <= 160
    && !/(?:file:\/\/|(?:^|\s)\/(?:Users|home|tmp)\/|\bq-[\w-]+\b|\b[0-9a-f]{7,40}\b|#\d+)/i.test(label);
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

export function questionCopy({ headline, text: original }: Pick<Question, "headline" | "text">) {
  const appendixStart = original.search(/\n\n(?:Tailnet preview(?: \(view only\))?: https:\/\/|Local preview: http:\/\/127\.0\.0\.1:)/);
  const text = appendixStart < 0 ? original : original.slice(0, appendixStart);
  const appendix = appendixStart < 0 ? "" : original.slice(appendixStart).trim();
  const background = (...parts: string[]) => [...parts, appendix].filter(Boolean).join("\n\n");
  headline = headline?.trim();
  const lead = headline && readableLead(headline) ? { headline, details: text.trim() === headline ? "" : text }
    : ownerRequestCopy(text, "Review the owner question");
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
  const parts = marks.map((mark, index) => {
    const next = marks[index + 1]?.index;
    const part = text.slice(mark.index + mark[0].length, next).trim();
    return next === undefined ? part : part.replace(/\s+and$/i, "").replace(/;$/, "");
  });
  if (parts.some((part) => !part)) return plain;
  const intro = text.slice(0, marks[0].index).trim();
  const title = [headline, intro].find((text): text is string => Boolean(text && readableLead(text))) || "Review this request";
  return {
    headline: title,
    details: background(...[...new Set([headline, intro])].filter((text): text is string => Boolean(text && text !== title)),
      ...parts.slice(3).map((part, i) => `(${String.fromCharCode(100 + i)}) ${part}`)),
    parts: parts.slice(0, 3),
  };
}
