export async function collectPages<T>(load: (cursor?: string) => Promise<{
  entries: T[];
  pageInfo: { hasMore: boolean; nextCursor: string | null };
}>) {
  const entries: T[] = [];
  const seen = new Set<string>();
  let cursor: string | undefined;
  for (;;) {
    const page = await load(cursor);
    entries.push(...page.entries);
    if (!page.pageInfo.hasMore) return entries;
    const next = page.pageInfo.nextCursor;
    if (!next || seen.has(next)) throw new Error("Paseo returned an incomplete directory.");
    seen.add(next);
    cursor = next;
  }
}
