import { execFile } from 'node:child_process';
import { accessSync, constants, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { isAbsolute, join } from 'node:path';
import { parseReport, rangeSchema, type Range, type ReportResult } from '../shared/report.ts';
function reportRunner(): string {
    const override = process.env.AGENT_KIT_RUNNER;
    const link = join(homedir(), '.local', 'bin', 'agent-kit');
    if (override && isAbsolute(override)) return override;
    try {
        accessSync(link, constants.X_OK);
        if (statSync(link).isFile()) return link;
    } catch { }
    return 'agent-kit';
}

export function runReport(range: Range, signal?: AbortSignal, executable = reportRunner()): Promise<string> {
    return new Promise((resolve, reject) => {
        execFile(executable, ['usage', 'report', '--since', range.since, '--until', range.until, '--format', 'json'], { shell: false, timeout: 120000, maxBuffer: 32 * 1024 * 1024, encoding: 'utf8', signal }, (error, stdout) => {
            // Child stderr may contain paths or secrets. Never forward it or Error.message.
            if (error)
                reject(new Error('Usage report process failed or timed out.'));
            else
                resolve(stdout);
        });
    });
}
export function createReportService(run: (r: Range) => Promise<string> = runReport, now: () => number = Date.now) {
    const cache = new Map<string, ReportResult & {
        at: number;
    }>();
    const pending = new Map<string, Promise<ReportResult>>();
    let queue: Promise<unknown> = Promise.resolve();
    return { async get(input: Range): Promise<ReportResult> {
            const range = rangeSchema.parse(input), key = range.since + '/' + range.until;
            const cached = cache.get(key);
            if (!range.refresh && cached && now() - cached.at < 900000)
                return { report: cached.report, fetchedAt: cached.fetchedAt, error: cached.error };
            // Refresh never reuses a normal in-flight request. A simultaneous refresh is coalesced.
            const flight = key + (range.refresh ? '/refresh' : '');
            const existing = pending.get(flight);
            if (existing)
                return existing;
            const task = queue.then(async () => {
                try {
                    const report = parseReport(JSON.parse(await run(range)));
                    if (report.since !== range.since || report.until !== range.until)
                        throw new Error('Report range mismatch');
                    const at = now(), result = { report, fetchedAt: new Date(at).toISOString(), error: null };
                    cache.delete(key);
                    cache.set(key, { ...result, at });
                    while (cache.size > 24)
                        cache.delete(cache.keys().next().value!);
                    return result;
                }
                catch {
                    const last = cache.get(key);
                    const error = 'Usage report failed, timed out, or returned invalid data. Try Refresh; check the script locally if this persists.';
                    if (last)
                        last.error = error;
                    return { report: last?.report ?? null, fetchedAt: last?.fetchedAt ?? null, error };
                }
            });
            queue = task.catch(() => { });
            pending.set(flight, task);
            try {
                return await task;
            }
            finally {
                pending.delete(flight);
            }
        } };
}
