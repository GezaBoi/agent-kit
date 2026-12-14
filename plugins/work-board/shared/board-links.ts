export type BoardLinkPart = { text: string; path?: string; href?: string };

function destination(text: string, url: string): BoardLinkPart {
  if (/^file:\/\/\/(?!\/)/i.test(url)) {
    try {
      // Decode once without URL normalization so the host can reject traversal.
      const path = decodeURIComponent(url.slice(7));
      if (!/[?#]/.test(url) && !/[\p{Cc}\\]/u.test(path)) return { text, path };
    } catch { /* Invalid percent escape. */ }
  }
  if (/^https?:\/\//i.test(url) && !/[\s\p{Cc}\\]/u.test(url)) {
    try {
      const parsed = new URL(url);
      if (parsed.hostname && !parsed.username && !parsed.password) return { text, href: url };
    } catch { /* Invalid web URL. */ }
  }
  return { text };
}

// Inline links as written by board agents. Angle destinations support literal spaces;
// parentheses inside bare destinations may be escaped or balanced.
export function parseBoardLinks(value: string): BoardLinkPart[] {
  const pattern = /\[((?:\\[\[\]\\]|\\(?![\[\]\\])|[^\[\]\\\r\n])+)\]\((?:<([^<>\r\n]+)>|((?:\\[()]|\\(?![()])|\([^()\s]*\)|[^()\\\s])+))(?:[ \t]+"[^"\r\n]*")?\)/gu;
  const parts: BoardLinkPart[] = [];
  let end = 0;
  for (const match of value.matchAll(pattern)) {
    if (match.index && /[!\\]/.test(value[match.index - 1])) continue;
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
