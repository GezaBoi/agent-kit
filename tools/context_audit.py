#!/usr/bin/env python3
"""Privacy-preserving context cost audit for Codex and Claude Code transcripts."""
from bisect import bisect_right
import collections
import datetime as dt
import hashlib
import json
import math
import os
import random
import re
import shlex
import statistics
import time
from itertools import chain
from pathlib import Path

from tools import claude_usage, codex_usage, usage_report
from tools.machine_setup import Snapshot, atomic_write
from tools.orchestrator import local_paseo_home
from tools.quota_log import state_directory
from tools.usage_paths import provider_directories
from tools.usage_pricing import (ReportCostBudget, coverage_status, covered_dollars,
                                 price_call, rate_table, reviewer_options, token_cost)
from tools.usage_records import ReadDiagnostics, as_object, display_id, text, transcript_streams

START = END = dt.date.today()


TEST_WORDS = ("test", "qa", "check", "lint", "e2e", "spec", "verify")

NAMED_TOOLS = {"askuserquestion":"user:ask","websearch":"web:search","webfetch":"web:fetch","toolsearch":"agent:meta","skill":"agent:meta","agent":"agent:delegate","sendmessage":"agent:message","taskstop":"agent:control","schedulewakeup":"agent:control","monitor":"agent:control","listagents":"paseo:agent","wait":"agent:wait","sleep":"agent:wait","spawn_agent":"agent:delegate","followup_task":"agent:delegate","send_message":"agent:message"}
READ_TOOLS = ("read", "readfile", "cat", "sed", "head", "tail")
WRITE_TOOLS = ("edit", "write", "apply_patch", "patch")
SEARCH_TOOLS = ("grep", "rg", "glob", "find")
SHELL_TOOLS = ("bash", "shell", "exec")


def command_parts(command):
    """Return argv groups after unwrapping common shell wrappers and cd chains."""
    chunks = [str(command or "")]
    result = []
    while chunks:
        chunk=chunks.pop(0)
        try:
            argv = shlex.split(chunk, posix=True)
        except ValueError:
            continue
        if not argv:
            continue
        if Path(argv[0]).name in ("bash", "zsh", "sh"):
            flag = next((i for i, x in enumerate(argv) if x in ("-c", "-lc", "-cl")), None)
            if flag is None or flag + 1 >= len(argv):
                continue
            chunks[0:0]=re.split(r"\s*(?:&&|\|\||;)\s*",argv[flag+1])
            continue
        if re.search(r"&&|\|\||;",chunk):
            chunks[0:0]=re.split(r"\s*(?:&&|\|\||;)\s*",chunk)
            continue
        if Path(argv[0]).name == "cd":
            continue
        result.append(argv)
    return result


def classify(name, command=""):
    n = str(name or "").casefold()
    if n.startswith("mcp__paseo__"):
        method=n.removeprefix("mcp__paseo__")
        if method.startswith("browser_"): return "browser"
        if any(x in method for x in ("agent", "heartbeat", "send_agent")): return "paseo:agent"
        if "workspace" in method or "terminal" in method: return "paseo:workspace"
        if "schedule" in method: return "paseo:schedule"
        return "paseo:other"
    if n in NAMED_TOOLS: return NAMED_TOOLS[n]
    if n in READ_TOOLS:
        return "read:cat/sed"
    if n in WRITE_TOOLS:
        return "patch"
    if n in SEARCH_TOOLS:
        return "search:rg"
    if n in SHELL_TOOLS or n == "exec_command":
        fallback=None
        for a in command_parts(command):
            while a and Path(a[0]).name in ("env", "command", "sudo"):
                a.pop(0)
            exe = Path(a[0]).name.casefold() if a else ""
            sub = Path(a[1]).name.casefold() if len(a) > 1 else ""
            if exe in ("pytest", "vitest", "jest", "playwright", "unittest"):
                return {"vitest":"test:vitest","jest":"test:jest","playwright":"test:playwright","pytest":"test:pytest","unittest":"test:unittest"}[exe]
            if exe == "go" and sub == "test": return "test:go"
            if exe == "swift" and sub == "test": return "test:swift"
            if exe == "xcodebuild" and "test" in a[1:]: return "test:xcodebuild"
            if exe == "cargo" and sub == "test": return "test:cargo"
            if exe in ("python", "python3", "python3.11", "python3.12", "python3.13") and "pytest" in a[1:]:return "test:pytest"
            if exe in ("python", "python3", "python3.11", "python3.12", "python3.13"):return "run:python"
            if exe=="node":return "run:node"
            if exe in ("npx", "pnpm") and ((sub == "exec" and len(a)>2 and Path(a[2]).name in ("vitest","jest","playwright")) or (exe=="npx" and sub in ("vitest","jest","playwright"))):
                runner = Path(a[2] if sub=="exec" else a[1]).name
                return "test:"+runner
            if exe in ("npm", "pnpm", "yarn", "bun"):
                if sub == "test": return "test:"+exe
                if sub == "run" and len(a)>2:
                    script=a[2].casefold()
                    if any(word in script for word in TEST_WORDS): return "test:"+exe
                    if "build" in script: return "build:"+exe
                if sub == "build": return "build:"+exe
            if exe in ("paseo","agent-kit"):return "paseo:cli" if exe=="paseo" else "agent-kit"
            if exe in ("ls","pwd","tree","stat","du","wc"):return "read:filesystem"
            if exe in ("mkdir","cp","mv","rm","touch"):return "filesystem:change"
            if exe=="jq":return "read:json"
            if exe in ("launchctl","plutil","defaults","open","osascript"):return "system"
            if exe in ("curl","wget"):return "network"
            if exe in ("make","cmake","ninja"):return "build:system"
            if exe == "git":return "git:diff"
            if exe in ("rg", "grep", "find"): return "search:rg"
            if exe in ("cat", "sed", "head", "tail"): return "read:cat/sed"
            if exe == "gh": return "gh"
            if exe:fallback="shell:command"
        if fallback:return fallback
    return "other"


def context_size(call):
    return int(call.get("input", 0)) + int(call.get("cached", 0)) + int(call.get("cacheCreate", 0))


def sharp_context_drop(previous, current):
    return previous >= 4096 and current < previous * 0.7 and previous-current >= 2048


def attribute_carry(calls, tools, cost_budget=None):
    """Use measured context growth and cached-token budgets to bound carried output."""
    cost_budget = cost_budget if cost_budget is not None else ReportCostBudget()
    contexts = [context_size(c) for c in calls]
    by_call = collections.defaultdict(list)
    call_orders = [call.get("order") for call in calls]
    for t in tools:
        t.update(carryCost=0.0, attributedSize=0, pricedCarry=False, unpricedCarry=False)
        source = t.get("callIndex", -1)
        if not 0 <= source < len(calls) - 1:
            continue
        receipt = source + 1
        output_order = t.get("outputOrder")
        if output_order is not None and call_orders[source] is not None:
            receipt = bisect_right(call_orders, output_order, lo=receipt)
        origin = calls[source].get("epoch")
        if (receipt < len(calls) and calls[receipt].get("epoch") == origin
                and t.get("epoch", origin) == origin and t.get("outputEpoch", origin) == origin):
            by_call[receipt].append(t)
    active = []
    total = cached_total = 0.0
    for i, call in enumerate(calls):
        if i and (call.get("epoch") != calls[i-1].get("epoch") or sharp_context_drop(contexts[i-1], contexts[i])):
            active = []
        if i in by_call:
            growth = max(0, contexts[i]-contexts[i-1]) if i else 0
            for t in by_call[i]:
                size = min(max(0, int(t.get("size", 0))), growth)
                t["attributedSize"] = size
                growth -= size
                if size:
                    active.append(t)
        budget = call["cached"]
        cached_rate = call["cacheReadRate"]
        cached_cost = token_cost(budget, cached_rate)
        if cached_cost is not None and not cost_budget.include(cached_cost):
            cached_cost = None
        call["cachedInputCost"] = cached_cost
        call["carriedTokens"] = 0
        remaining_cost = cached_cost
        cached_total += cached_cost or 0
        for t in active:
            if not budget:
                break
            amount = min(t["attributedSize"], budget)
            budget -= amount
            call["carriedTokens"] += amount
            if remaining_cost is None:
                t["unpricedCarry"] = True
                continue
            t["pricedCarry"] = True
            cost = min(token_cost(amount, cached_rate), remaining_cost)
            remaining_cost -= cost
            t["carryCost"] += cost
            total += cost
    # The per-call cap bounds dollars. Clamp accumulated floating-point drift.
    return min(total, cached_total), cached_total


def day(value):
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().date()
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def approx_size(value):
    if isinstance(value, str):
        return max(1, len(value) // 4)
    if value is None:
        return 0
    return max(1, len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) // 4)


def shell_read_paths(command):
    """Recognize simple literal reads with an unambiguous file operand."""
    command = text(command, "")
    if re.search(r"[\n\r;&|<>$`*?\[\]{}~\\#]", command):
        return ()
    try:
        args = shlex.split(command)
    except ValueError:
        return ()
    if len(args) < 2:
        return ()
    exe, *operands = args
    exe = Path(exe).name
    if exe == "sed":
        if operands and operands[0] == "-n":
            operands.pop(0)
        if not operands or not re.fullmatch(r"(?:[0-9]+(?:,[0-9]+)?)?p", operands.pop(0)):
            return ()
    elif exe in ("head", "tail"):
        if len(operands) >= 2 and operands[0] in ("-n", "-c") and operands[1].isdigit():
            del operands[:2]
    elif exe != "cat":
        return ()
    if operands and operands[0] == "--":
        operands.pop(0)
    elif any(path.startswith("-") for path in operands):
        return ()
    return tuple(operands) if "-" not in operands else ()


def read_hashes(paths, cwd, workdir):
    cwd = text(cwd, "")
    if workdir := text(workdir):
        cwd = os.path.join(cwd, workdir)
    hashes = set()
    for path in paths:
        path = text(path)
        if not path or (not os.path.isabs(path) and not os.path.isabs(cwd)):
            return set()
        resolved = os.path.normpath(os.path.join(cwd, path))
        hashes.add(hashlib.sha256(resolved.encode("utf-8")).hexdigest())
    return hashes


def safe_tool(name, command, output, path_hint=None, *, cwd=None, workdir=None):
    tool = text(name, "").casefold()
    category = classify(tool, command)
    if tool in SHELL_TOOLS:
        tool = "shell"
    elif tool.startswith("mcp__paseo__"):
        tool = "paseo"
    elif (tool not in NAMED_TOOLS and tool not in READ_TOOLS and tool not in WRITE_TOOLS
          and tool not in SEARCH_TOOLS and tool != "exec_command"):
        tool = "other"
    paths = ()
    if category == "read:cat/sed":
        paths = (path_hint,) if tool in READ_TOOLS else shell_read_paths(command)
    return {"name": tool, "category": category,
            "size": approx_size(output), "sizeBasis": "chars/4",
            "fileHashes": read_hashes(paths, cwd, workdir),
            "explicitTruncationMarker": output_has_truncation_marker(output)}


def output_has_truncation_marker(value):
    if not isinstance(value, str):
        value=json.dumps(value,ensure_ascii=False) if value is not None else ""
    return bool(re.search(r"(?:\[.{0,30}(?:truncated|output omitted|content omitted).{0,30}\]|(?:output|content) (?:was )?truncated|\.\.\.\s*\(truncated\))",value,re.I))


def session_attribution(attribute, row):
    if attribute:
        return attribute(row)
    return None, usage_report.role_for_usage(None, row, usage_report.profile_maps({})), "unknown"


def _claude_tool_key(sid, tool_id):
    return "tool_result", json.dumps((sid, tool_id))


def _read_claude_audit_events(streams, diagnostics):
    bounds, digests = [], {}
    position = 0
    outside_diagnostics = ReadDiagnostics()
    with claude_usage.window_snapshots() as history:
        for path, stream in streams:
            source = str(path)
            stem, parent = claude_usage.transcript_location(path)
            digest = hashlib.sha256()
            history.begin_transcript()
            current_session = parent or stem
            needs_digest = False
            try:
                for ordinal, record in enumerate(claude_usage.transcript_rows(stream, diagnostics, digest)):
                    timestamp = record.get("timestamp")
                    record_day = day(timestamp)
                    when = usage_report.epoch(timestamp)
                    if record_day is None or when is None:
                        continue
                    kind = record.get("type")
                    sid, attribution_sid, subagent, origin = claude_usage.record_owner(
                        record, stem, parent, current_session)
                    if not subagent:
                        current_session = attribution_sid
                    cwd = history.cwd(sid, text(record.get("cwd")))
                    in_window = START <= record_day <= END
                    order = (when, source, ordinal)
                    uuid = text(record.get("uuid"))
                    if kind == "system" and record.get("subtype") == "compact_boundary" and in_window:
                        bounds.append((sid, uuid, order))
                        needs_digest |= uuid is None

                    message = as_object(record.get("message"))
                    blocks = message.get("content")
                    blocks = [block for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []
                    if kind == "user":
                        for block in blocks:
                            tool_id = text(block.get("tool_use_id"))
                            if block.get("type") == "tool_result" and tool_id:
                                content = block.get("content")
                                history.add(dict(
                                    result=True, position=position, in_window=in_window, sid=sid, order=order,
                                    tool_id=tool_id, source_uuid=text(record.get("sourceToolAssistantUUID")),
                                    size=approx_size(content), explicitTruncationMarker=output_has_truncation_marker(content),
                                ), (_claude_tool_key(sid, tool_id),))
                                position += 1
                        continue

                    message = claude_usage.assistant_message(record)
                    if not message:
                        continue
                    identity = claude_usage.message_identity(message, record)
                    components = claude_usage.assistant_usage(
                        message, diagnostics if in_window else outside_diagnostics)
                    if components is None and (not (identity and in_window and blocks)
                                               or message.get("model") == "<synthetic>"):
                        continue
                    counts, long_ttl, present = components or (None, None, ())
                    tools = []
                    if in_window:
                        for block in blocks:
                            if block.get("type") == "tool_use":
                                inp = as_object(block.get("input"))
                                tools.append((text(block.get("id")), safe_tool(
                                    block.get("name", "unknown"), inp.get("command", ""), "",
                                    inp.get("file_path") or inp.get("path"), cwd=cwd,
                                    workdir=text(inp.get("workdir")) or text(inp.get("cwd")),
                                )))
                    history.add(dict(
                        identity=identity, uuid=uuid, tok=counts, cache_create_long=long_ttl, present=present,
                        model=text(message.get("model"), "unknown"), when=when, order=order, ordinal=ordinal,
                        sid=sid, session_key=sid, attribution_sid=attribution_sid, cwd=cwd,
                        subagent=subagent, child_path=bool(parent), replay=bool(parent and not subagent),
                        origin=origin, source=source,
                        tools=tools, position=position, in_window=in_window, native=True,
                    ), tuple(_claude_tool_key(sid, tool_id) for tool_id, _ in tools if tool_id))
                    position += 1
                    needs_digest |= in_window and not (identity or uuid)
            except OSError:
                pass
            else:
                if needs_digest:
                    digests[source] = digest.digest()

        events = history.matching()

    boundaries = collections.defaultdict(list)
    seen_boundaries = set()
    for sid, uuid, order in sorted(bounds, key=lambda event: event[2]):
        _, source, ordinal = order
        key = sid, uuid or (digests.get(source, source), ordinal)
        if key not in seen_boundaries:
            seen_boundaries.add(key)
            boundaries[sid].append(order)
    snapshots = [event for event in events if not event.get("result")]
    results = [event for event in events if event.get("result")]
    return claude_usage.snapshot_groups(snapshots, digests, diagnostics), results, boundaries


def _match_claude_tool_results(invocations, results, boundaries):
    pending, by_record = {}, {}
    timeline = [(order, (sid, tool_id, uuid, tool), None) for order, sid, tool_id, uuid, tool in invocations]
    timeline.extend((result["order"], None, result) for result in results)
    for order, invocation, result in sorted(timeline, key=lambda event: event[0]):
        if invocation:
            sid, tool_id, uuid, tool = invocation
            if tool["invocationOrder"] == order:
                pending[sid, tool_id] = tool
            if uuid:
                by_record[sid, tool_id, uuid] = tool
            continue
        sid, tool_id, uuid = result["sid"], result["tool_id"], result["source_uuid"]
        tool = by_record.get((sid, tool_id, uuid)) if uuid else pending.get((sid, tool_id))
        if tool is not None and "outputOrder" not in tool:
            tool.update(size=result["size"], explicitTruncationMarker=result["explicitTruncationMarker"],
                        outputOrder=order, outputEpoch=bisect_right(boundaries[sid], order))


def parse_claude(streams, attribute, diagnostics):
    groups, results, boundaries = _read_claude_audit_events(streams, diagnostics)
    owned = []
    for group in groups:
        usage = [snapshot for snapshot in group if snapshot["tok"] is not None]
        first = min(usage, key=lambda row: row["order"], default=None)
        if first and first["in_window"]:
            owner = claude_usage.snapshot_owner(usage)
            # A replay can provide a final counter or content block. Place
            # the call on its owner's timeline using that session's first observation.
            first = min((row for row in usage if row["sid"] == owner["sid"]), key=lambda row: row["order"])
            owned.append((first["order"], owner, group, usage))

    sessions, invocations = {}, []
    for order, owner, group, usage in sorted(owned, key=lambda item: item[0]):
        sid = owner["sid"]
        selected, long_ttl = claude_usage.selected_usage(usage)
        if sid not in sessions:
            agent, role, project = session_attribution(attribute, dict(
                provider="claude-code", sid=owner["attribution_sid"], subagent=owner["subagent"],
                cwd=owner["cwd"], model=selected["model"],
            ))
            sessions[sid] = dict(
                provider="claude-code", calls=[], tools=[], compactions=len(boundaries[sid]), project=project,
                role=role, metadataTitle=text((agent or {}).get("title")),
            )
        rec = sessions[sid]
        call = dict(zip(("input", "cached", "cacheCreate", "output"), selected["tok"]),
                    model=selected["model"], epoch=bisect_right(boundaries[sid], order),
                    cacheCreateLong=long_ttl, order=order)
        call_index = len(rec["calls"])
        rec["calls"].append(call)
        rec["model"] = call["model"]
        seen_tools = {}
        for snapshot in sorted(group, key=lambda row: row["order"]):
            if snapshot["sid"] != sid:
                continue
            for tool_id, tool in snapshot["tools"]:
                if tool_id in seen_tools:
                    tool = seen_tools[tool_id]
                else:
                    tool.update(callIndex=call_index, invocationOrder=snapshot["order"],
                                epoch=bisect_right(boundaries[sid], snapshot["order"]))
                    rec["tools"].append(tool)
                if tool_id:
                    seen_tools[tool_id] = tool
                    invocations.append((snapshot["order"], sid, tool_id, snapshot["uuid"], tool))
    _match_claude_tool_results(invocations, results, boundaries)
    return sessions


def parse_codex(streams, attribute, diagnostics):
    decoded = codex_usage.decode(streams, START, END, day, diagnostics, safe_tool=safe_tool)
    sessions, indices = {}, {}
    for call in decoded.calls:
        event = call.event
        if event.sid not in sessions:
            agent, role, project = session_attribution(attribute, dict(
                provider="codex", sid=event.sid, cwd=event.cwd, model=call.model,
            ))
            sessions[event.sid] = {
                "provider": "codex", "calls": [], "tools": [], "project": project,
                "role": role, "compactions": decoded.compactions[event.sid],
                "metadataTitle": text((agent or {}).get("title")),
            }
        session = sessions[event.sid]
        indices[call] = len(session["calls"])
        session["model"] = call.model
        keys = ("input", "cached", "cacheCreate", "output")
        session["calls"].append(dict(zip(keys, call.tokens), model=call.model, epoch=event.epoch,
                                     order=getattr(event, "sequence", None)))
    for call, sid, tool in decoded.tools:
        if call is not None:
            sid = call.event.sid
        index = indices.get(call, -1)
        if sid in sessions:
            tool["callIndex"] = index
            sessions[sid]["tools"].append(tool)
    return sessions


def price_calls(calls, provider, rates, cost_budget, reviewer):
    for call in calls:
        counts = tuple(call[key] for key in ("input", "cached", "cacheCreate", "output"))
        price = price_call(provider, call["model"], counts, rates,
                           long_write=call.get("cacheCreateLong"), **reviewer)
        included = cost_budget.include(price.known_subtotal)
        call["cacheReadRate"] = price.cache_read_rate
        call["ownCost"] = price.total if included else None
        call["knownOwnCost"] = price.known_subtotal if included else 0.0
        call["pricedUsage"] = included and bool(price.priced_components)
        call["estimated"] = included and price.estimated
        call["missingComponents"] = price.missing_components
        call["subtotalOverflow"] = not included


def pricing_counts(calls):
    return collections.Counter(
        pricedUsage=sum(c["pricedUsage"] for c in calls),
        unpricedCalls=sum(c["ownCost"] is None for c in calls),
        estimatedCalls=sum(c["estimated"] for c in calls),
        pricedCachedCalls=sum(c["cached"] > 0 and c["cachedInputCost"] is not None for c in calls),
        unpricedCachedCalls=sum(c["cachedInputCost"] is None for c in calls),
        pricedCarryCalls=sum(c["carriedTokens"] > 0 and c["cachedInputCost"] is not None for c in calls),
        unpricedCarryCalls=sum(c["carriedTokens"] > 0 and c["cachedInputCost"] is None for c in calls),
    )


def coverage_fields(pricing):
    return {
        "ownPricingCoverage": coverage_status(pricing["pricedUsage"], pricing["unpricedCalls"]),
        "cachedInputPricingCoverage": coverage_status(pricing["pricedCachedCalls"], pricing["unpricedCachedCalls"]),
        "carryPricingCoverage": coverage_status(pricing["pricedCarryCalls"], pricing["unpricedCarryCalls"]),
    }


def reported_cost(amount, status):
    return round(amount, 6) if status != "unavailable" else None


def main(argv=None):
    global START, END
    import argparse
    ap = argparse.ArgumentParser(prog='agent-kit usage context-audit',
                                 description=__doc__, allow_abbrev=False)
    ap.add_argument('--until', type=dt.date.fromisoformat, default=dt.date.today())
    ap.add_argument('--since', type=dt.date.fromisoformat, help='default: six days before --until')
    ap.add_argument('--seed', type=int, help='default: --until as YYYYMMDD')
    ap.add_argument('--out-md', type=Path, help='write text to this file (default: standard output)')
    ap.add_argument('--out-json', type=Path, help='write detailed JSON to this file (default: local state)')
    ap.add_argument('--home', type=Path, help='user data directory (default: current home)')
    ap.add_argument('--paseo-home', type=Path, help='local Paseo data directory')
    ap.add_argument("--private-metadata", action="store_true", help="include original agent titles")
    args = ap.parse_args(argv)
    START = args.since or args.until - dt.timedelta(days=6)
    END = args.until
    if START > END:
        ap.error('--since must be on or before --until')
    seed = args.seed if args.seed is not None else int(END.strftime('%Y%m%d'))
    home = args.home.expanduser() if args.home else None
    claude_root, codex_root, _ = provider_directories(home)
    paseo = (args.paseo_home or (home / '.paseo' if home else local_paseo_home())).expanduser()
    state = home / '.local/state/agent-kit' if home else state_directory()
    out_md = args.out_md
    out_json = args.out_json or state / f'usage/context-audit-{END}.json'
    started = time.monotonic()
    rates = rate_table(usage_report.load(paseo / 'usage-limits/model-rates.json'))
    reviewer = reviewer_options(usage_report.load(paseo / "config.json", {}))
    profiles, roots, agents, agent_ids, _, git_projects, benchmarks = usage_report.profile_project_maps(home, paseo)
    attribute = usage_report.usage_attribution(
        profiles, roots, agents, agent_ids, git_projects, benchmarks, private_metadata=args.private_metadata,
    )
    diagnostics = ReadDiagnostics()
    claude = parse_claude(transcript_streams(claude_root, 'projects'), attribute, diagnostics)
    codex_streams = chain(transcript_streams(codex_root, 'archived_sessions', recursive=False),
                          transcript_streams(codex_root, 'sessions'))
    codex = parse_codex(codex_streams, attribute, diagnostics)
    all_s = {(s['provider'], sid): s for sessions in (claude, codex) for sid, s in sessions.items()}
    # Distinct tool outputs are carried through calls until the next compaction. Transcript formats
    # do not expose per-item inclusion, so this is an upper-bound persistence estimate.
    eligible = [(identity, s) for identity, s in all_s.items() if len(s["calls"]) >= 30]
    own_budget, cached_budget = ReportCostBudget(), ReportCostBudget()
    for identity, s in eligible:
        s["title"] = (s["metadataTitle"] if args.private_metadata else None) or display_id("session", identity)
        calls = s["calls"]
        price_calls(calls, s["provider"], rates, own_budget, reviewer)
        s["ownCost"] = sum(c["knownOwnCost"] for c in calls)
        s["peakContext"] = max(context_size(c) for c in calls)
        s["carryCost"], s["cachedInputCost"] = attribute_carry(calls, s["tools"], cached_budget)
        s["pricing"] = pricing_counts(calls)
        s["baseContextCost"] = max(0., s["cachedInputCost"] - s["carryCost"])
        s["callsCount"] = len(calls)
        s["carry"] = s["tools"]

    def rank_key(entry):
        session = entry[1]
        status = coverage_fields(session["pricing"])["ownPricingCoverage"]
        return status == "unavailable", -session["ownCost"]

    ranked = sorted(eligible, key=rank_key)
    top=ranked[:10]; rest=ranked[10:]; rng=random.Random(seed); chosen=rng.sample(rest,min(20,len(rest)))
    selected=top+chosen
    out={"window":{"start":START.isoformat(),"end":END.isoformat()},"seed":seed,"selection":{"top10":[{k:s[k] for k in ("title","project","role","model","callsCount")} for _,s in top],"random20":[{k:s[k] for k in ("title","project","role","model","callsCount")} for _,s in chosen]},"sessions":[],"groups":{},"runtimeSeconds":0,"limitations":["Carry is estimated from observed context growth at the first model call after a tool result, then persists until a sharp context drop or compaction; exact item inclusion is not exposed.","Tool output sizes use chars/4 where transcript records have no token count; Codex output records do not expose a reliable completeness flag.","Session metadata and incomplete cached attribution can leave project or role unknown."]}
    read_notes = diagnostics.summary()
    out["limitations"].extend(read_notes)
    eligible_pricing = sum((s["pricing"] for _, s in eligible), collections.Counter())
    eligible_calls = sum(s["callsCount"] for _, s in eligible)
    unpriced = eligible_pricing["unpricedCalls"]
    estimates = eligible_pricing["estimatedCalls"]
    out["pricingCoverage"] = {
        "eligibleSessions": len(eligible), "eligibleCalls": eligible_calls,
        "unpricedCalls": unpriced, "estimatedCalls": estimates,
        "unpricedCachedCalls": eligible_pricing["unpricedCachedCalls"],
        "unpricedCarryCalls": eligible_pricing["unpricedCarryCalls"],
        **coverage_fields(eligible_pricing),
    }
    pricing_notes = []
    if unpriced:
        pricing_notes.append(f"Own cost is incomplete for {unpriced} of {eligible_calls} eligible calls. "
                             "Ranking uses available own-cost subtotals.")
    if estimates:
        pricing_notes.append(f"{estimates} of {eligible_calls} eligible calls use estimated rates.")
    if eligible_pricing["unpricedCarryCalls"]:
        pricing_notes.append(f"Carry pricing is incomplete for {eligible_pricing['unpricedCarryCalls']} "
                             f"of {eligible_calls} eligible calls.")
    out["limitations"].extend(pricing_notes)
    for _, s in selected:
        coverage = coverage_fields(s["pricing"])
        out["sessions"].append({
            "title": s["title"], "project": s["project"], "role": s["role"], "model": s["model"],
            "calls": s["callsCount"], "unpricedCalls": s["pricing"]["unpricedCalls"],
            "estimatedCalls": s["pricing"]["estimatedCalls"], "peakContext": s["peakContext"],
            "ownCost": reported_cost(s["ownCost"], coverage["ownPricingCoverage"]),
            "cachedInputCost": reported_cost(s["cachedInputCost"], coverage["cachedInputPricingCoverage"]),
            "carryCost": reported_cost(s["carryCost"], coverage["carryPricingCoverage"]),
            "baseContextCost": reported_cost(s["baseContextCost"], coverage["cachedInputPricingCoverage"]),
            "compactions": s["compactions"], **coverage,
            "modelCalls": [
                {"model": c["model"], "input": c["input"], "cachedInput": c["cached"],
                 "cacheCreate": c["cacheCreate"], "cacheCreateLong": c.get("cacheCreateLong"),
                 "output": c["output"], "context": context_size(c),
                 "ownCost": round(c["ownCost"], 6) if c["ownCost"] is not None else None,
                 "knownOwnCost": round(c["knownOwnCost"], 6), "estimated": c["estimated"],
                 "missingComponents": c["missingComponents"], "subtotalOverflow": c["subtotalOverflow"]}
                for c in s["calls"]
            ],
            "tools": [
                {**{k: v for k, v in t.items()
                    if k not in ("fileHashes", "callIndex", "epoch", "outputEpoch", "pricedCarry", "unpricedCarry",
                                 "invocationOrder", "outputOrder", "invocationTs", "outputTs")},
                 "carryPricingCoverage": coverage_status(t["pricedCarry"], t["unpricedCarry"])}
                for t in s["carry"]
            ],
        })
    for name,group in (("top10",top),("random20",chosen)):
        cats = collections.Counter()
        outputs = collections.Counter()
        reread_cost = 0.0
        reread_files = 0
        for _, s in group:
            seen, repeated = set(), set()
            for t in sorted(s["carry"], key=lambda tool: (tool.get("invocationOrder") is None,
                                                          tool.get("invocationOrder"))):
                cats[t["category"]] += t["carryCost"]
                outputs[(t["name"],t["category"])] += t["carryCost"]
                hashes = t["fileHashes"]
                overlap = seen & hashes
                repeated.update(overlap)
                if hashes and hashes <= seen:
                    reread_cost += t["carryCost"]
                seen.update(hashes)
            reread_files += len(repeated)
        session_cost = sum(s["ownCost"] for _, s in group)
        cached_total = sum(s["cachedInputCost"] for _, s in group)
        totals = sum(s["carryCost"] for _, s in group)
        pricing = sum((s["pricing"] for _, s in group), collections.Counter())
        coverage = coverage_fields(pricing)
        out["groups"][name] = {
            "sessionCost": reported_cost(session_cost, coverage["ownPricingCoverage"]),
            "cachedInputCost": reported_cost(cached_total, coverage["cachedInputPricingCoverage"]),
            "unpricedCalls": pricing["unpricedCalls"], "estimatedCalls": pricing["estimatedCalls"],
            "unpricedCarryCalls": pricing["unpricedCarryCalls"], **coverage,
            "carryCost": reported_cost(totals, coverage["carryPricingCoverage"]),
            "baseContextCost": reported_cost(max(0, cached_total - totals), coverage["cachedInputPricingCoverage"]),
            "carryInvariantPass": totals <= cached_total,
            "carryByCategory": {k: round(v, 6) for k, v in cats.items()},
            "carryShareOfCachedInputCostPercent": round(100 * (totals / cached_total), 2) if cached_total else 0,
            "carryShareOfSessionCostPercent": (
                round(100 * (totals / session_cost), 2)
                if session_cost and all(status == "complete" for status in coverage.values()) else 0
            ),
            "topOutputTypes": [{"tool": k[0], "category": k[1], "carryCost": round(v, 6)}
                               for k, v in outputs.most_common(10)],
            "rereadCarryCost": round(reread_cost, 6), "rereadFiles": reread_files,
        }
    selected_tools=[t for _,s in selected for t in s["tools"]]
    distribution=collections.Counter(t["category"] for t in selected_tools)
    size_stats={}
    for category in sorted(distribution):
        vals=sorted(t["size"] for t in selected_tools if t["category"]==category)
        size_stats[category]={"count":len(vals),"medianSize":statistics.median(vals),"p90Size":vals[max(0,math.ceil(.9*len(vals))-1)]}
    codex_tools=[t for _,s in selected if s["provider"]=="codex" for t in s["tools"]]
    codex_truncated=sum(bool(t.get("explicitTruncationMarker")) for t in codex_tools)
    out["sampleToolCalls"]={"total":len(selected_tools),"categoryCounts":dict(distribution),"categorySharesPercent":{k:round(100*v/len(selected_tools),2) for k,v in distribution.items()} if selected_tools else {},"outputSizeByCategory":size_stats}
    out["codexOutputStorage"]={"toolOutputs":len(codex_tools),"explicitTruncationMarkers":codex_truncated,"assessment":"Transcript records store tool output as output strings; no reliable full-versus-truncated flag is present. Explicit truncation markers were counted where detectable; absence does not prove the source command output was complete."}
    out["invariant"]={"sessionsChecked":len(selected),"allSessionsPass":all(s["carryCost"] <= s["cachedInputCost"] for _, s in selected),"definition":"Each call's carried tool-output tokens are budgeted against that call's cached input tokens."}
    out["runtimeSeconds"]=round(time.monotonic()-started,3)
    atomic_write(out_json.expanduser().absolute(), Snapshot((json.dumps(out, indent=2, allow_nan=False) + '\n').encode(), 0o600))
    md=[f"# Context audit — {END}","",f"Window: {START} through {END}. Sample: up to 10 sessions ranked by available own cost plus 20 random eligible sessions (seed {seed}); eligible means at least 30 model calls. OpenCode excluded.","","Method: A tool output is eligible only up to the observed positive context growth on the first model call after the result (or the next call after invocation when receipt order is unavailable). It carries until a sharp context drop (at least 30% and 2,048 tokens) or compaction. On each call, attribution is capped at observed cached-input tokens; unassigned cached cost is base context. Output sizes are chars/4 estimates. The JSON companion (outside the repository by default) includes each model call and tool output. The per-call cap guarantees carry cannot exceed cached-input cost.",""]
    if read_notes:
        md += read_notes + [""]
    if pricing_notes:
        md += pricing_notes + [""]
    md += ["| Session | Project | Role | Model | Calls | Peak context | Own cost |",
           "|---|---|---|---|---:|---:|---:|"]
    for x in out["sessions"]:
        cost = covered_dollars(x["ownCost"], x["ownPricingCoverage"], 4)
        md.append(f"| {x['title']} | {x['project']} | {x['role']} | {x['model']} | {x['calls']} | {x['peakContext']:,} | {cost} |")
    md += ["","## Carry cost and re-reads",""]
    for g in ("top10","random20"):
        x=out["groups"][g]
        status = x["carryPricingCoverage"]
        carry = covered_dollars(x["carryCost"], status, 4)
        base = covered_dollars(x["baseContextCost"], x["cachedInputPricingCoverage"], 4)
        carry_line = f"Carry: {carry}. Base context: {base}. Known-dollar invariant: {'PASS' if x['carryInvariantPass'] else 'FAIL'}."
        if status == "complete" and x["cachedInputPricingCoverage"] == "complete":
            carry_line += f" Carry accounts for {x['carryShareOfCachedInputCostPercent']:.1f}% of cached-input cost."
        if status == "complete" and x["ownPricingCoverage"] == "complete":
            carry_line += f" Carry accounts for {x['carryShareOfSessionCostPercent']:.1f}% of own cost."
        if status != "unavailable":
            reread_amount = covered_dollars(x["rereadCarryCost"], status, 4)
            carry_line += f" Re-read files: {x['rereadFiles']}, carrying {reread_amount}."
        category_rows = sorted(x["carryByCategory"].items(), key=lambda kv: -kv[1])
        md += [f"### {g}", "", carry_line]
        if status != "unavailable":
            label = "Carry by category" if status == "complete" else "Known carry subtotals by category"
            category_text = ", ".join(f"{cat} ${val:.2f}" for cat, val in category_rows[:6])
            md += [f"{label} (top six): {category_text}. Full category breakdown is in the JSON companion."]
            md.append("Top outputs: " + ", ".join(f"{t['tool']}/{t['category']} ${t['carryCost']:.3f}" for t in x["topOutputTypes"]) + ".")
    md += ["## Tool-call distribution and output sizes","","| Category | Calls | Share | Median size (tokens est.) | P90 size (tokens est.) |","|---|---:|---:|---:|---:|"]
    for cat,v in sorted(size_stats.items(),key=lambda kv:-distribution[kv[0]]):md.append(f"| {cat} | {v['count']} | {out['sampleToolCalls']['categorySharesPercent'][cat]:.1f}% | {v['medianSize']:.0f} | {v['p90Size']:.0f} |")
    md += [
        "", "Codex output storage: transcript records hold tool output in output strings; no reliable "
        "full/truncated flag is available. Explicit truncation markers were found in "
        f"{codex_truncated}/{len(codex_tools)} sampled Codex outputs. Marker absence does not establish "
        "completeness; observed context deltas cap carry attribution.",
        "", "## Composition and rule candidates", "",
        "System/instruction vs user/agent vs tool-output shares at median and peak calls are not consistently "
        "attributable in both transcript schemas; this split is unavailable. JSON has each call's input, "
        "cached-input, output and context sizes.",
        "", "Rule candidates (observed carry, not causal savings):",
    ]
    sampled_pricing = sum((s["pricing"] for _, s in selected), collections.Counter())
    carry_status = coverage_fields(sampled_pricing)["carryPricingCoverage"]
    groups = out["groups"].values()
    test_carry = sum(v for x in groups for k, v in x["carryByCategory"].items() if k.startswith("test:"))
    read_carry = sum(v for x in groups for k, v in x["carryByCategory"].items() if k.startswith("read:"))
    reread_carry = sum(x["rereadCarryCost"] for x in groups)
    md += [
        f"- Suppress test output. Test category carry: {covered_dollars(test_carry, carry_status)}.",
        f"- Avoid unchanged file re-reads. Re-read carry: {covered_dollars(reread_carry, carry_status)}.",
        f"- Cap large reads. Read category carry: {covered_dollars(read_carry, carry_status)}.",
        f"- Bound unrelated tool output. The other category represents "
        f"{out['sampleToolCalls']['categorySharesPercent'].get('other', 0):.1f}% of sampled calls.",
        "", f"Runtime: {out['runtimeSeconds']:.3f}s.",
    ]
    markdown = "\n".join(md) + "\n"
    if out_md:
        atomic_write(out_md.expanduser().absolute(), Snapshot(markdown.encode(), 0o600))
    else:
        print(markdown, end='')
