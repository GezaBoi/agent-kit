export type BoardLinkPart = { text: string; path?: string; href?: string };

function destination(text: string, url: string): BoardLinkPart {
  if (/^https?:\/\//i.test(url) && !/[\s\p{Cc}\\]/u.test(url)) {
    try {
      const parsed = new URL(url);
      if (parsed.hostname && !parsed.username && !parsed.password) return { text, href: url };
    } catch { /* Invalid web URL. */ }
    return { text };
  }
  const fileUrl = /^file:\/\/\/(?!\/)/i.test(url);
  const local = (fileUrl ? url.slice(7) : url).split("#", 1)[0].replace(/:\d+(?::\d+)?$/, "");
  if (!fileUrl && (/^[a-z][a-z\d+.-]*:/i.test(local) || local.startsWith("//"))) return { text };
  try {
    // Decode once without URL normalization so the host can reject traversal.
    const path = decodeURIComponent(local);
    if (path && !path.startsWith("//") && !local.includes("?") && !/[\p{Cc}\\]/u.test(path)) return { text, path };
  } catch { /* Invalid percent escape. */ }
  return { text };
}

function isEscaped(text: string, index: number) {
  let start = index;
  while (start > 0 && text[start - 1] === "\\") start--;
  return (index - start) % 2 === 1;
}

function codeSpans(text: string) {
  const tokens = /(^ {0,3}(`{3,}(?=[^`\r\n]*\r?$)|~{3,})[^\r\n]*\r?$)|(`+)/gm;
  const spans: { start: number; end: number }[] = [];
  for (let token = tokens.exec(text); token; token = tokens.exec(text)) {
    const [, fence, delimiter, inline] = token;
    const start = token.index;
    if (fence) {
      const closing = new RegExp(`^ {0,3}${delimiter[0]}{${delimiter.length},}[ \t]*\\r?$`, "gm");
      closing.lastIndex = tokens.lastIndex + 1;
      const end = closing.exec(text) ? closing.lastIndex : text.length;
      spans.push({ start, end });
      tokens.lastIndex = end;
    } else if (inline && !isEscaped(text, start)) {
      const closing = /`+/g;
      closing.lastIndex = tokens.lastIndex;
      for (let run = closing.exec(text); run; run = closing.exec(text)) {
        if (run[0].length === inline.length) {
          spans.push({ start, end: closing.lastIndex });
          tokens.lastIndex = closing.lastIndex;
          break;
        }
      }
    }
  }
  return spans;
}

// Inline links as written by board agents. Angle destinations support literal spaces;
// parentheses inside bare destinations may be escaped or balanced.
function* inlineLinks(value: string, spans = codeSpans(value)) {
  const pattern = /\[((?:\\[\[\]\\]|\\(?![\[\]\\])|[^\[\]\\\r\n])+)\]\((?:<([^<>\r\n]+)>|((?:\\[()]|\\(?![()])|\([^()\s]*\)|[^()\\\s])+))(?:[ \t]+"[^"\r\n]*")?\)/gu;
  let span = 0;
  for (const match of value.matchAll(pattern)) {
    if (match.index && /[!\\]/.test(value[match.index - 1])) continue;
    while (spans[span] && spans[span].end <= match.index) span++;
    if (spans[span]?.start <= match.index) continue;
    yield match;
  }
}

export function boardCodeAndLinkSpans(value: string) {
  const spans = codeSpans(value);
  return [...spans, ...Array.from(inlineLinks(value, spans), (match) => ({
    start: match.index, end: match.index + match[0].length,
  }))];
}

export function parseBoardLinks(value: string): BoardLinkPart[] {
  let end = 0;
  const parts: BoardLinkPart[] = [];
  for (const match of inlineLinks(value)) {
    if (match.index > end) parts.push({ text: value.slice(end, match.index) });
    const label = match[1].replace(/\\([\[\]\\])/g, "$1");
    parts.push(destination(label, (match[2] ?? match[3]).replace(/\\([()])/g, "$1")));
    end = match.index + match[0].length;
  }
  if (end < value.length) parts.push({ text: value.slice(end) });
  return parts;
}

export function boardLinkLabels(value: string) {
  return parseBoardLinks(value).map(({ text }) => text).join("");
}

export function repeatsBoardText(displayed: string, candidate: string) {
  const visible = parseBoardLinks(displayed);
  const additional = parseBoardLinks(candidate);
  return visible.map(({ text }) => text).join("").trim() === additional.map(({ text }) => text).join("").trim()
    && additional.every(({ text, path, href }) => (!path && !href) ||
      visible.some((part) => part.text === text && part.path === path && part.href === href));
}
