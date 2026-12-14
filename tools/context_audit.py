#!/usr/bin/env python3
"""Privacy-preserving context cost audit for Codex and Claude Code transcripts."""
import collections
import datetime as dt
import glob
import hashlib
import json
import random
import re
import shlex
import statistics
import time
from itertools import chain
from pathlib import Path

from tools import claude_usage, codex_usage
from tools.machine_setup import Snapshot, atomic_write
from tools.orchestrator import local_paseo_home
from tools.quota_log import state_directory
from tools.usage_paths import provider_directories
from tools.usage_records import ReadDiagnostics, as_object, display_id, jsonl_rows, text, transcript_streams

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


def carry_cost(size, later_calls, cached_rate):
    return max(0, int(size)) * max(0, int(later_calls)) * float(cached_rate or 0)


def context_size(call):
    return int(call.get("input", 0)) + int(call.get("cached", 0)) + int(call.get("cacheCreate", 0))


def sharp_context_drop(previous, current):
    return previous >= 4096 and current < previous * 0.7 and previous-current >= 2048


def attribute_carry(calls, tools):
    """Use measured context growth and cached-token budgets to bound carried output."""
    contexts=[context_size(c) for c in calls]
    by_call=collections.defaultdict(list)
    for t in tools:
        t["carryCost"]=0.
        source=t.get("callIndex", -1); receipt=source+1
        if source < 0 or receipt >= len(calls):
            t["attributedSize"]=0; t["carryCost"]=0.; continue
        by_call[receipt].append(t)
    active=[]; total=0.; cached_total=0.
    for i,call in enumerate(calls):
        if i and (call.get("epoch") != calls[i-1].get("epoch") or sharp_context_drop(contexts[i-1],contexts[i])):
            active=[]
        if i in by_call:
            growth=max(0,contexts[i]-contexts[i-1]) if i else 0
            for t in by_call[i]:
                size=min(max(0,int(t.get("size",0))),growth)
                t["attributedSize"]=size
                growth-=size
                if size: active.append(t)
        budget=max(0,int(call.get("cached",0)))
        cached_rate=call["cacheReadRate"]
        cached_total+=budget*cached_rate
        for t in active:
            amount=min(int(t.get("attributedSize",0)),budget)
            cost=amount*cached_rate
            t["carryCost"] = t.get("carryCost",0.) + cost
            total+=cost; budget-=amount
            if not budget: break
    return total, cached_total


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def day(value):
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().date()
    except (ValueError, TypeError):
        return None


def approx_size(value):
    if isinstance(value, str):
        return max(1, len(value) // 4)
    if value is None:
        return 0
    return max(1, len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) // 4)


def safe_tool(name, command, output, path_hint=None):
    tool = text(name, "").casefold()
    category = classify(tool, command)
    if tool in SHELL_TOOLS:
        tool = "shell"
    elif tool.startswith("mcp__paseo__"):
        tool = "paseo"
    elif (tool not in NAMED_TOOLS and tool not in READ_TOOLS and tool not in WRITE_TOOLS
          and tool not in SEARCH_TOOLS and tool != "exec_command"):
        tool = "other"
    if not path_hint and command:
        try:
            argv=shlex.split(str(command), posix=True)
            exe=Path(argv[0]).name if argv else ""
            if exe in ("cat","sed","head","tail") and len(argv)>1: path_hint=argv[-1]
        except ValueError: pass
    return {"name": tool, "category": category,
            "size": approx_size(output), "sizeBasis": "chars/4",
            "fileHash": hashlib.sha256(str(path_hint).encode("utf-8", "surrogatepass")).hexdigest() if path_hint else None,
            "explicitTruncationMarker": output_has_truncation_marker(output)}


def output_has_truncation_marker(value):
    if not isinstance(value, str):
        value=json.dumps(value,ensure_ascii=False) if value is not None else ""
    return bool(re.search(r"(?:\[.{0,30}(?:truncated|output omitted|content omitted).{0,30}\]|(?:output|content) (?:was )?truncated|\.\.\.\s*\(truncated\))",value,re.I))


def parse_claude(streams, metadata, diagnostics):
    snapshots = []
    compactions = collections.Counter()
    copies = set()
    for path, stream in streams:
        stem, parent = claude_usage.transcript_location(path)
        digest = hashlib.sha256()
        file_snapshots = []
        pending_tools, tools_by_record = {}, {}
        file_compactions = collections.Counter()
        try:
            for record in claude_usage.transcript_rows(stream, diagnostics, digest):
                timestamp = record.get("timestamp")
                record_day = day(timestamp)
                if record_day is None:
                    continue
                in_window = START <= record_day <= END
                kind = record.get("type")
                message = as_object(record.get("message"))
                blocks = message.get("content")
                blocks = [block for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []
                subagent = claude_usage.is_sidechain(record, parent)
                sid = (stem, text(record.get("agentId"))) if subagent and not parent else stem
                session = text(record.get("sessionId"), parent or stem)
                if kind == "system" and record.get("subtype") == "compact_boundary" and in_window:
                    file_compactions[sid] += 1
                if kind == "user" and in_window:
                    for block in blocks:
                        tool_id = text(block.get("tool_use_id"))
                        if block.get("type") != "tool_result" or not tool_id:
                            continue
                        # Explicit assistant links can disambiguate reused IDs.
                        source_uuid = text(record.get("sourceToolAssistantUUID"))
                        if source_uuid:
                            snapshot = tools_by_record.get((sid, tool_id, source_uuid))
                        else:
                            snapshot = pending_tools.get((sid, session, tool_id))
                        if snapshot is not None:
                            content = block.get("content")
                            snapshot["tool_results"][tool_id] = dict(
                                size=approx_size(content), sizeBasis="chars/4",
                                explicitTruncationMarker=output_has_truncation_marker(content),
                            )
                if kind != "assistant":
                    continue
                identity = claude_usage.message_identity(message, record)
                raw_usage = message.get("usage")
                components = (claude_usage.token_components(raw_usage, diagnostics)
                              if raw_usage not in (None, {}) else None)
                if components is None and not (identity and in_window and blocks):
                    continue
                counts, long_ttl = components or (None, None)
                tools = []
                if in_window:
                    for block in blocks:
                        if block.get("type") == "tool_use":
                            inp = as_object(block.get("input"))
                            tools.append((text(block.get("id")), safe_tool(
                                block.get("name", "unknown"), inp.get("command", ""), "",
                                inp.get("file_path") or inp.get("path"),
                            )))
                snapshot = dict(
                    identity=identity, tok=counts,
                    cache_create_long=long_ttl, model=text(message.get("model"), "unknown"),
                    day=record_day, when=dt.datetime.fromisoformat(str(timestamp).replace("Z", "+00:00")).timestamp(),
                    sid=sid, parent=parent or stem, subagent=subagent, child_path=bool(parent),
                    origin=text(record.get("sessionId")) == (parent or stem), source=path,
                    epoch=file_compactions[sid], tools=tools, tool_results={},
                    order=len(snapshots) + len(file_snapshots),
                )
                file_snapshots.append(snapshot)
                record_uuid = text(record.get("uuid"))
                for tool_id, _ in tools:
                    if tool_id:
                        pending_tools[(sid, session, tool_id)] = snapshot
                        if record_uuid:
                            tools_by_record[(sid, tool_id, record_uuid)] = snapshot
        except OSError:
            pass
        else:
            copy = stem, parent, digest.digest()
            if copy in copies:
                continue
            copies.add(copy)
        snapshots.extend(file_snapshots)
        compactions.update(file_compactions)

    owned = []
    for group in claude_usage.snapshot_groups(snapshots):
        usage = [snapshot for snapshot in group if snapshot["tok"] is not None]
        first = min(usage, key=lambda row: row["when"], default=None)
        if first and START <= first["day"] <= END:
            owner = min(usage, key=lambda row: (
                not row["child_path"], not row["subagent"], not row["origin"], row["when"],
            ))
            owned.append((owner, group, usage))

    sessions = {}
    for owner, group, usage in sorted(owned, key=lambda item: item[0]["order"]):
        sid = owner["sid"]
        project = metadata.get(sid, {}).get("project", metadata.get(owner["parent"], {}).get("project", "unknown"))
        role = ("Claude Code Subagent (unlinked)" if owner["subagent"]
                else metadata.get(sid, {}).get("role", "Claude Code User"))
        rec = sessions.setdefault(sid, dict(
            provider="claude-code", calls=[], tools=[], compactions=compactions[sid], project=project, role=role,
        ))
        selected, long_ttl = claude_usage.selected_usage(usage)
        call = dict(zip(("input", "cached", "cacheCreate", "output"), selected["tok"]),
                    model=selected["model"], epoch=owner["epoch"], cacheCreateLong=long_ttl)
        call_index = len(rec["calls"])
        rec["calls"].append(call)
        rec["model"] = call["model"]
        seen_tools = set()
        results = {}
        for snapshot in group:
            for tool_id, result in snapshot["tool_results"].items():
                if tool_id not in results or snapshot["source"] == owner["source"]:
                    results[tool_id] = result
        for snapshot in group:
            for tool_id, tool in snapshot["tools"]:
                if tool_id and tool_id in seen_tools:
                    continue
                if tool_id:
                    seen_tools.add(tool_id)
                tool.update(results.get(tool_id, {}), callIndex=call_index, epoch=call["epoch"])
                rec["tools"].append(tool)
    return sessions


def parse_codex(streams, metadata, diagnostics):
    decoded = codex_usage.decode(streams, START, END, day, diagnostics, safe_tool=safe_tool)
    sessions, indices = {}, {}
    for call in decoded.calls:
        event = call.event
        meta = metadata.get(event.sid, {})
        project = meta.get("project", "unknown")
        if project == "unknown":
            project = Path(event.cwd).name or "unknown"
        session = sessions.setdefault(event.sid, {
            "provider": "codex", "calls": [], "tools": [], "project": project,
            "role": meta.get("role", "unknown"), "compactions": decoded.compactions[event.sid],
        })
        indices[call] = len(session["calls"])
        session["model"] = call.model
        keys = ("input", "cached", "cacheCreate", "output")
        session["calls"].append(dict(zip(keys, call.tokens), model=call.model, epoch=event.epoch))
    for call, sid, tool in decoded.tools:
        if call is not None:
            sid = call.event.sid
        index = indices.get(call, -1)
        if sid in sessions:
            tool.update(callIndex=index, epoch=call.event.epoch if call is not None else 0)
            sessions[sid]["tools"].append(tool)
    return sessions


def price_calls(calls, rates):
    for call in calls:
        rate = rates.get(call["model"]) or {}
        call["cacheReadRate"] = float(rate.get("cacheReadPerToken") or 0)
        call["ownCost"] = (
            call["input"] * (rate.get("inputPerToken") or 0)
            + call["cached"] * call["cacheReadRate"]
            + call["cacheCreate"] * (rate.get("cacheWritePerToken") or 0)
            + call["output"] * (rate.get("outputPerToken") or 0)
        ) if rate else None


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
    rates_doc = load_json(paseo / 'usage-limits/model-rates.json', {}) or {}
    rates = dict(rates_doc.get('rates', {}))
    profiles=((load_json(paseo/"config.json",{}) or {}).get("daemon",{}).get("agentProfiles",[]))
    reviewer=next((p.get("model") for p in profiles if str(p.get("name","")).casefold()=="code reviewer" and p.get("model")),None)
    rates["codex-auto-review"]=rates.get(reviewer) or rates.get("gpt-6.1-sol") or rates.get("azure_ai/gpt-6.1-sol") or {}
    metadata={}
    for ap in glob.glob(str(paseo/"agents/**/*.json"),recursive=True):
        a=load_json(ap,{}) or {}
        if not isinstance(a,dict): continue
        sid=a.get("sessionId") or a.get("session_id")
        sid=sid or (a.get("runtimeInfo") or {}).get("sessionId")
        if sid:metadata[str(sid)]={"project":a.get("projectName",a.get("project","unknown")),"role":(a.get("labels") or {}).get("role","unknown")}
    diagnostics = ReadDiagnostics()
    claude = parse_claude(transcript_streams(claude_root, 'projects'), metadata, diagnostics)
    codex_streams = chain(transcript_streams(codex_root, 'archived_sessions', recursive=False),
                          transcript_streams(codex_root, 'sessions'))
    codex = parse_codex(codex_streams, metadata, diagnostics)
    all_s = {(s['provider'], sid): s for sessions in (claude, codex) for sid, s in sessions.items()}
    # Distinct tool outputs are carried through calls until the next compaction. Transcript formats
    # do not expose per-item inclusion, so this is an upper-bound persistence estimate.
    for identity, s in all_s.items():
        s["title"] = display_id("session", identity)
        calls = s["calls"]
        price_calls(calls, rates)
        s["ownCost"] = sum(c["ownCost"] for c in calls if c["ownCost"] is not None)
        s["unpricedCalls"] = sum(c["ownCost"] is None for c in calls)
        s["peakContext"] = max((context_size(c) for c in calls), default=0)
        s["carryCost"], s["cachedInputCost"] = attribute_carry(calls, s["tools"])
        s["baseContextCost"]=max(0.,s["cachedInputCost"]-s["carryCost"])
        assert s["carryCost"] <= s["cachedInputCost"] + 1e-9
        n=len(s["calls"]); carry=s["tools"]
        s["callsCount"]=n; s["carry"]=carry
    eligible=[(sid,s) for sid,s in all_s.items() if s["callsCount"]>=30]
    ranked=sorted(eligible,key=lambda x:-x[1]["ownCost"])
    top=ranked[:10]; rest=ranked[10:]; rng=random.Random(seed); chosen=rng.sample(rest,min(20,len(rest)))
    selected=top+chosen
    out={"window":{"start":START.isoformat(),"end":END.isoformat()},"seed":seed,"selection":{"top10":[{k:s[k] for k in ("title","project","role","model","callsCount")} for _,s in top],"random20":[{k:s[k] for k in ("title","project","role","model","callsCount")} for _,s in chosen]},"sessions":[],"groups":{},"runtimeSeconds":0,"limitations":["Carry is estimated from observed context growth between a tool call and the next model call, then persists until a sharp context drop or compaction; exact item inclusion is not exposed.","Tool output sizes use chars/4 where transcript records have no token count; Codex output records do not expose a reliable completeness flag.","Session metadata and incomplete cached attribution can leave project or role unknown."]}
    read_notes = diagnostics.summary()
    out["limitations"].extend(read_notes)
    unpriced = sum(s["unpricedCalls"] for _, s in selected)
    if unpriced:
        pricing_note = f"Cost figures and cost rankings exclude {unpriced} sampled calls with missing model rates."
        out["limitations"].append(pricing_note)
    for _, s in selected:
        out["sessions"].append({
            "title": s["title"], "project": s["project"], "role": s["role"], "model": s["model"],
            "calls": s["callsCount"], "unpricedCalls": s["unpricedCalls"], "peakContext": s["peakContext"],
            "ownCost": round(s["ownCost"], 6) if s["unpricedCalls"] < s["callsCount"] else None,
            "cachedInputCost": round(s["cachedInputCost"], 6), "carryCost": round(s["carryCost"], 6),
            "baseContextCost": round(s["baseContextCost"], 6), "compactions": s["compactions"],
            "modelCalls": [
                {"model": c["model"], "input": c["input"], "cachedInput": c["cached"],
                 "output": c["output"], "context": context_size(c),
                 "ownCost": round(c["ownCost"], 6) if c["ownCost"] is not None else None}
                for c in s["calls"]
            ],
            "tools": [{k: v for k, v in t.items() if k not in ("fileHash", "callIndex", "epoch")}
                      for t in s["carry"]],
        })
    for name,group in (("top10",top),("random20",chosen)):
        cats=collections.Counter(); totals=0; outputs=collections.Counter(); reread=collections.defaultdict(list); cached_total=0
        for _,s in group:
            cached_total+=s["cachedInputCost"]
            for t in s["carry"]:
                cats[t["category"]]+=t["carryCost"]; totals+=t["carryCost"]; outputs[(t["name"],t["category"])]+=t["carryCost"]
                if t.get("fileHash"): reread[t["fileHash"]].append(t["carryCost"])
        reread_cost=sum(sum(vals) for vals in reread.values() if len(vals)>1)
        session_cost = sum(s["ownCost"] for _, s in group)
        out["groups"][name] = {
            "sessionCost": round(session_cost, 6), "cachedInputCost": round(cached_total, 6),
            "unpricedCalls": sum(s["unpricedCalls"] for _, s in group),
            "carryCost": round(totals, 6), "baseContextCost": round(max(0, cached_total - totals), 6),
            "carryInvariantPass": totals <= cached_total + 1e-9,
            "carryByCategory": {k: round(v, 6) for k, v in cats.items()},
            "carryShareOfCachedInputCostPercent": round(100 * totals / cached_total, 2) if cached_total else 0,
            "carryShareOfSessionCostPercent": round(100 * totals / session_cost, 2) if session_cost else 0,
            "topOutputTypes": [{"tool": k[0], "category": k[1], "carryCost": round(v, 6)}
                               for k, v in outputs.most_common(10)],
            "rereadCarryCost": round(reread_cost, 6), "rereadFiles": sum(len(v) > 1 for v in reread.values()),
        }
    selected_tools=[t for _,s in selected for t in s["tools"]]
    distribution=collections.Counter(t["category"] for t in selected_tools)
    size_stats={}
    for category in sorted(distribution):
        vals=sorted(t["size"] for t in selected_tools if t["category"]==category)
        size_stats[category]={"count":len(vals),"medianSize":statistics.median(vals),"p90Size":vals[max(0,__import__("math").ceil(.9*len(vals))-1)]}
    codex_tools=[t for _,s in selected if s["provider"]=="codex" for t in s["tools"]]
    codex_truncated=sum(bool(t.get("explicitTruncationMarker")) for t in codex_tools)
    out["sampleToolCalls"]={"total":len(selected_tools),"categoryCounts":dict(distribution),"categorySharesPercent":{k:round(100*v/len(selected_tools),2) for k,v in distribution.items()} if selected_tools else {},"outputSizeByCategory":size_stats}
    out["codexOutputStorage"]={"toolOutputs":len(codex_tools),"explicitTruncationMarkers":codex_truncated,"assessment":"Transcript records store tool output as output strings; no reliable full-versus-truncated flag is present. Explicit truncation markers were counted where detectable; absence does not prove the source command output was complete."}
    out["invariant"]={"sessionsChecked":len(selected),"allSessionsPass":all(s["carryCost"]<=s["cachedInputCost"]+1e-9 for _,s in selected),"definition":"Each call's carried tool-output tokens are budgeted against that call's cached input tokens."}
    out["runtimeSeconds"]=round(time.monotonic()-started,3)
    atomic_write(out_json.expanduser().absolute(), Snapshot((json.dumps(out, indent=2) + '\n').encode(), 0o600))
    md=[f"# Context audit — {END}","",f"Window: {START} through {END}. Sample: 10 highest own-cost sessions plus 20 random eligible sessions (seed {seed}); eligible means at least 30 model calls. OpenCode excluded.","","Method: A tool output is eligible only up to the observed positive context growth between its call and the next model call. It carries until a sharp context drop (at least 30% and 2,048 tokens) or compaction. On each call, attribution is capped at observed cached-input tokens; unassigned cached cost is base context. Output sizes are chars/4 estimates. The JSON companion (outside the repository by default) includes each model call and tool output. The per-call cap guarantees carry cannot exceed cached-input cost.",""]
    if read_notes:
        md += read_notes + [""]
    if unpriced:
        md += [pricing_note, ""]
    md += ["| Session | Project | Role | Model | Calls | Peak context | Own cost |",
           "|---|---|---|---|---:|---:|---:|"]
    for x in out["sessions"]:
        cost = "Unknown"
        if x["ownCost"] is not None:
            cost = f"${x['ownCost']:.4f}"
            if x["unpricedCalls"]:
                cost += " (priced subtotal)"
        md.append(f"| {x['title']} | {x['project']} | {x['role']} | {x['model']} | {x['calls']} | {x['peakContext']:,} | {cost} |")
    md += ["","## Carry cost and re-reads",""]
    for g in ("top10","random20"):
        x=out["groups"][g]
        carry_line=f"Carry: ${x['carryCost']:.4f} ({x['carryShareOfCachedInputCostPercent']:.1f}% cached-input cost; {x['carryShareOfSessionCostPercent']:.1f}% own cost); base context: ${x['baseContextCost']:.4f}. Re-read files: {x['rereadFiles']}, carrying ${x['rereadCarryCost']:.4f} ({100*x['rereadCarryCost']/x['carryCost'] if x['carryCost'] else 0:.1f}% of carry). Invariant: {'PASS' if x['carryInvariantPass'] else 'FAIL' }."
        category_rows=sorted(x["carryByCategory"].items(),key=lambda kv:-kv[1]); shown=category_rows[:6]; remaining=sum(v for _,v in category_rows[6:])
        category_text="; ".join(f"{cat} ${val:.2f} ({100*val/x['carryCost'] if x['carryCost'] else 0:.1f}%; {100*val/x['sessionCost'] if x['sessionCost'] else 0:.2f}%)" for cat,val in shown)
        if remaining: category_text += f"; remaining categories ${remaining:.2f} ({100*remaining/x['carryCost'] if x['carryCost'] else 0:.1f}% carry)"
        md += [f"### {g}","",carry_line,"Carry by category (top six; amount, % carry, % own cost): " + category_text + ". Full category breakdown is in the JSON companion."]
        md.append("Top outputs: " + "; ".join(f"{t['tool']}/{t['category']} ${t['carryCost']:.3f}" for t in x["topOutputTypes"]) + ".")
        md.append("")
    md += ["## Tool-call distribution and output sizes","","| Category | Calls | Share | Median size (tokens est.) | P90 size (tokens est.) |","|---|---:|---:|---:|---:|"]
    for cat,v in sorted(size_stats.items(),key=lambda kv:-distribution[kv[0]]):md.append(f"| {cat} | {v['count']} | {out['sampleToolCalls']['categorySharesPercent'][cat]:.1f}% | {v['medianSize']:.0f} | {v['p90Size']:.0f} |")
    md += ["","Codex output storage: transcript records hold tool output in output strings; no reliable full/truncated flag is available. Explicit truncation markers were found in " + str(codex_truncated) + f"/{len(codex_tools)} sampled Codex outputs. Marker absence does not establish completeness; observed context deltas cap carry attribution.","","## Composition and rule candidates","","System/instruction vs user/agent vs tool-output shares at median and peak calls are not consistently attributable in both transcript schemas; this split is unavailable. JSON has each call's input, cached-input, output and context sizes.","","Rule candidates (observed carry, not causal savings):",f"- Suppress test output: test categories account for ${sum(v for k,v in out['groups']['top10']['carryByCategory'].items() if k.startswith('test:'))+sum(v for k,v in out['groups']['random20']['carryByCategory'].items() if k.startswith('test:')):.2f} measured carry; evidence: category tables.",f"- Avoid unchanged file re-reads: repeated-read carry is ${sum(x['rereadCarryCost'] for x in out['groups'].values()):.2f}; evidence: group rows.",f"- Cap large reads: read categories account for ${sum(v for x in out['groups'].values() for k,v in x['carryByCategory'].items() if k.startswith('read:')):.2f} measured carry; evidence: category tables.","- Bound unrelated tool output: 'other' calls are " + f"{out['sampleToolCalls']['categorySharesPercent'].get('other',0):.1f}% of sampled calls; classify the largest remaining tools before adopting a global quiet-output rule.","","",f"Runtime: {out['runtimeSeconds']:.3f}s."]
    markdown = "\n".join(md) + "\n"
    if out_md:
        atomic_write(out_md.expanduser().absolute(), Snapshot(markdown.encode(), 0o600))
    else:
        print(markdown, end='')
