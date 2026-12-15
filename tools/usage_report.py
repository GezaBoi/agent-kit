#!/usr/bin/env python3
"""Read-only AI token usage report from Paseo, Codex, Claude Code and OpenCode."""
import argparse
from bisect import bisect_left
import datetime as dt
import functools
import hashlib
import json
import math
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from tools import claude_usage, codex_usage
from tools.machine_setup import Snapshot, atomic_write
from tools.orchestrator import local_paseo_home
from tools.usage_paths import provider_directories
from tools.usage_pricing import (ReportCostBudget, coverage_status, covered_dollars,
                                 price_call, rate_table, reviewer_options)
from tools.usage_records import (ReadDiagnostics, agent_profiles, as_object, decode_row, display_id,
                                 jsonl_rows, object_row, regular_file, regular_streams, text, transcript_streams,
                                 valid_counts)
from tools.quota_log import history_path


def load(path, default=None):
    try:
        with regular_file(Path(path).expanduser().absolute()) as stream:
            return json.load(stream) if stream is not None else default
    except (OSError, ValueError, RecursionError):
        return default


def epoch(value):
    try:
        if isinstance(value, (int, float)):
            return value / 1000 if value > 10**11 else value
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def iso_day(value):
    try:
        timestamp = epoch(value)
        return dt.datetime.fromtimestamp(timestamp).date() if timestamp is not None else None
    except (ValueError, OSError, OverflowError):
        return None


def _cache_token_components(row, diagnostics=None):
    diagnostics = diagnostics if diagnostics is not None else ReadDiagnostics()
    b = row.get("breakdown", row.get("usage", row))
    if not isinstance(b, dict):
        diagnostics.invalid_counters += 1
        return None
    counts = valid_counts((
        b.get("uncachedInputTokens", b.get("input_tokens", b.get("inputTokens", 0))),
        b.get("cachedInputTokens", b.get("cache_read_input_tokens", b.get("cacheReadInputTokens", 0))),
        b.get("cacheCreationTokens", b.get("cache_creation_input_tokens", 0)),
        b.get("cacheCreationLongTtlTokens", 0),
        b.get("outputTokens", b.get("output_tokens", 0)),
    ), diagnostics)
    if counts is None:
        return None
    uncached, cached, cache_create, cache_long, output = counts
    return (uncached, cached, cache_create + cache_long, output), (
        cache_long if "cacheCreationLongTtlTokens" in b else None
    )


def tokens(row, diagnostics=None):
    components = _cache_token_components(row, diagnostics)
    return components[0] if components else None


def provider_family(provider):
    value = str(provider or "unknown").casefold()
    if value.startswith("claude") or value.startswith("anthropic"):
        return "claude"
    if value.startswith("codex") or value.startswith("openai"):
        return "codex"
    if value.startswith("opencode") or value.startswith("minimax"):
        return "opencode"
    return value


def model_key(provider, model):
    value = str(model or "").casefold()
    # OpenCode prefixes the model with its backend provider in configured profile IDs.
    return value.rsplit("/", 1)[-1] if provider_family(provider) == "opencode" else value


def normalize_role(value, candidates=(), *, review_aliases=True):
    compact = re.sub(r"[^a-z0-9]+", " ", text(value, "").casefold()).strip()
    candidates = set(candidates)
    direct = {
        "main orchestrator": "Main Orchestrator", "orchestrator": "Orchestrator", "project orchestrator": "Orchestrator",
        "lead": "Lead", "implementer": "Implementer", "focused worker": "Focused Worker", "scout": "Scout", "watcher": "Watcher",
        "advisor": "Advisor", "ui design copy": "UI / Design / Copy", "ui": "UI / Design / Copy",
        "minimax implementer": "MiniMax Implementer", "claude code user": "Claude Code User",
        "claude code subagent unlinked": "Claude Code Subagent (unlinked)",
        "risk reviewer": "Risk Reviewer",
    }
    if compact in direct:
        return direct[compact]
    if compact == "code reviewer" and not review_aliases:
        return "Code Reviewer"
    if review_aliases and "review" in compact:
        if "Risk Reviewer" in candidates and "Code Reviewer" not in candidates:
            return "Risk Reviewer"
        return "Code Reviewer"
    return "unknown"


def profile_maps(config):
    by_id, by_name, by_pair, by_triple, definitions = {}, {}, defaultdict(list), defaultdict(list), []
    for p in agent_profiles(config):
        name = text(p.get("name"))
        if not name:
            continue
        canonical = normalize_role(name, review_aliases=False)
        name = canonical if canonical != "unknown" else name
        by_name[name.casefold()] = name
        if profile_id := text(p.get("id")):
            by_id[profile_id] = name
        provider, model = text(p.get("provider")), text(p.get("model"))
        if provider and model:
            provider = provider_family(provider)
            model_name = model_key(provider, model)
            definitions.append((name, provider, model_name))
            by_pair[(provider, model_name)].append(name)
            thinking = p.get("thinkingOptionId")
            if thinking:
                by_triple[(provider, model_name, str(thinking).casefold())].append(name)
    return by_id, by_name, by_pair, by_triple, definitions


def role(agent, profiles):
    """Attribute from role/profile metadata or provider/model; title is last resort."""
    if not agent:
        return "unknown"
    by_id, by_name, by_pair, by_triple, definitions = profiles
    labels = as_object(agent.get("labels"))
    cfg, runtime = as_object(agent.get("config")), as_object(agent.get("runtimeInfo"))
    provider = provider_family(text(runtime.get("provider")) or text(agent.get("provider"))
                               or text(cfg.get("provider")))
    model = model_key(provider, text(runtime.get("model")) or text(cfg.get("model")) or text(agent.get("model")))
    candidates = [name for name, p, m in definitions if p == provider and m == model] if model else []
    label_role = explicit_role(agent, provider, candidates, definitions)
    if label_role != "unknown":
        return label_role
    for value in (labels.get("profile"), labels.get("profileId"), agent.get("profileId"), agent.get("profileName"), agent.get("profile"), cfg.get("profileId"), cfg.get("profileName"), runtime.get("profileId"), runtime.get("profileName")):
        if value:
            name = by_id.get(str(value), by_name.get(str(value).casefold()))
            if name and name in candidates:
                return name
    thinking = runtime.get("thinkingOptionId") or cfg.get("thinkingOptionId")
    if thinking and model:
        matches = [n for n in by_triple.get((provider, model, str(thinking).casefold()), []) if n in candidates]
        if len(matches) == 1:
            return matches[0]
    matches = [n for n in by_pair.get((provider, model), []) if n in candidates]
    if len(matches) == 1:
        return matches[0]
    return title_role(agent, candidates, provider, model, definitions)


def explicit_role(agent, provider, candidates, definitions):
    label = text(as_object(agent.get("labels")).get("role"), "").strip()
    if not label:
        return "unknown"
    configured = next((name for name, _, _ in definitions if name.casefold() == label.casefold()), None)
    normalized = normalize_role(label, candidates, review_aliases=False)
    if configured:
        normalized = configured
    elif re.fullmatch(r"(?:code[ -])?review(?:er)?", label, re.I):
        normalized = normalize_role(label, candidates)
    elif normalized == "unknown":
        normalized = label
    # A configured role can support multiple providers. An explicit label
    # supplies the role for older records or installations lacking that profile.
    providers = {p for name, p, _ in definitions if name == normalized}
    if not providers or provider in providers or provider == "unknown":
        return normalized
    return "unknown"


def title_role(agent, candidates=(), provider=None, model="", definitions=()):
    """Use established agent-title conventions only after profile metadata fails."""
    title = text(agent.get("title"), "").strip()
    lower = title.casefold()
    labels = as_object(agent.get("labels"))
    for key in ("phase", "kind", "task-kind", "review-kind"):
        if "review" in str(labels.get(key, "")).casefold():
            inferred = normalize_role(labels[key], candidates)
            return inferred if inferred in candidates else "unknown"
    inferred = "unknown"
    m = re.match(r"(Main Orchestrator|Project Orchestrator|Orchestrator|Lead|Implementer|Code Reviewer|Focused Worker|Scout|Watcher|Advisor|UI)\b", title, re.I)
    if m:
        inferred = normalize_role(m.group(1), candidates)
    elif re.match(r"(?:(?:final|section)[ -]review(?:er)?\b|re[- ]?review|review(?:er)?\b|code review\b|review pr\b)", lower):
        inferred = normalize_role("Reviewer", candidates)
    elif re.match(r"(?:you are to become the )?orchestrator\b", lower):
        inferred = "Orchestrator"
    elif re.match(r"(?:mockup|design\b|ui\b|visual|book design|brand\b)", lower) or "ui and motion" in lower:
        inferred = "UI / Design / Copy"
    elif provider_family(agent.get("provider")) == "claude" and re.match(r"(?:i would like to|i want to use this directory)", lower):
        inferred = "Claude Code User"
    elif re.match(r"(?:please analyze|analyze\b|estimate\b|plan\b|advisor\b)", lower):
        inferred = "Advisor"
    elif re.match(r"(?:agent v\d+\b|release\b|build\b|fix(?:[: -]|$)|tuc\d+\b|codex[: -]|implement(?:er|ation)?\b|add\b|create\b|port\b|refactor\b|update\b)", lower) or re.search(r"\blane\s+[a-z0-9]+\b", lower):
        inferred = "Implementer"
    allowed = {name for name, p, _ in definitions if p == provider}
    if inferred == "Code Reviewer" and ("Risk Reviewer" in candidates or ("Risk Reviewer" in allowed and "astra" in str(model).casefold())):
        inferred = "Risk Reviewer"
    if inferred == "Claude Code User":
        return inferred if provider == "claude" else "unknown"
    if candidates:
        return inferred if inferred in candidates else "unknown"
    return inferred if inferred in allowed else "unknown"


def effort(agent):
    for source in (agent or {}, (agent or {}).get("runtimeInfo", {}), (agent or {}).get("config", {})):
        for k in ("effort", "thinking", "thinkingOptionId"):
            v = source.get(k)
            if isinstance(v, (str, int, float)) and v:
                return str(v)
    return "unknown"


def parent_id(agent):
    labels = as_object(agent.get("labels"))
    return (text(labels.get("paseo.parent-agent-id")) or text(labels.get("parent")) or
            text(agent.get("parentAgentId")) or text(agent.get("ParentAgentId")))


ORCHESTRATOR_ROLES = {"Orchestrator", "Main Orchestrator"}


def deliverable_roots(agent_ids, profiles):
    """Map every agent ID to its deliverable lead, or None for orchestrators."""
    roots = {
        aid: None for aid, agent in agent_ids.items()
        if role(agent, profiles) in ORCHESTRATOR_ROLES
    }
    for aid in agent_ids:
        current = aid
        chain = {}
        while current not in roots:
            if current in chain:
                # A parent cycle has no natural lead. Pick a stable member.
                current = min(node for node, index in chain.items() if index >= chain[current])
                break
            chain[current] = len(chain)
            parent = parent_id(agent_ids[current])
            if parent not in agent_ids or (parent in roots and roots[parent] is None):
                break
            current = parent
        root = roots.get(current, agent_ids[current])
        roots.update(dict.fromkeys(chain, root))
    return roots


def explicit_deliverable(agent):
    return text(as_object(agent.get("labels")).get("deliverable"), "").strip()


def deliverable_groups(agent_ids, leads):
    """Join predecessor edges between roots and assign a common key to each component."""
    neighbors = {lead["id"]: set() for lead in leads.values() if lead is not None}
    successors = set()
    members = defaultdict(list)
    for aid, lead in leads.items():
        if lead is None:
            continue
        root_id = lead["id"]
        members[root_id].append(aid)
        predecessor = text(as_object(agent_ids[aid].get("labels")).get("predecessor"))
        previous_lead = leads.get(predecessor)
        if previous_lead is not None and previous_lead["id"] != root_id:
            previous_id = previous_lead["id"]
            neighbors[root_id].add(previous_id)
            neighbors[previous_id].add(root_id)
            successors.add(root_id)

    groups = {}
    for root_id in neighbors:
        if root_id in groups:
            continue
        component, pending = {root_id}, [root_id]
        while pending:
            for neighbor in neighbors[pending.pop()] - component:
                component.add(neighbor)
                pending.append(neighbor)
        # Prefer an explicit label from an original root. Break ties by ID,
        # including cycles, and keep descendant labels as fallback evidence.
        ordered = sorted(component, key=lambda aid: (aid in successors, aid))
        descendants = sorted(aid for root in component for aid in members[root] if aid != root)
        label = next((label for aid in (*ordered, *descendants)
                      if (label := explicit_deliverable(agent_ids[aid]))), "")
        key = f"label:{label}" if label else f"root:{min(component)}"
        title = text(agent_ids[ordered[0]].get("title"), "(untitled)")
        root_labeled = any(explicit_deliverable(agent_ids[aid])
                           or text(as_object(agent_ids[aid].get("labels")).get("predecessor"))
                           for aid in component)
        groups.update(dict.fromkeys(component, (key, label or title, root_labeled)))
    return groups


def deliverable_coverage(stats):
    multi = [x for x in stats if len(x["agents"]) > 1]
    single = [x for x in stats if len(x["agents"]) <= 1]
    total_cost = sum(x["cost"] for x in stats)
    labeled_cost = sum(x["cost"] for x in stats if x.get("rootLabeled"))
    return {
        "multiAgentDeliverables": {"count": len(multi), "cost": sum(x["cost"] for x in multi)},
        "singleAgentDeliverables": {"count": len(single), "cost": sum(x["cost"] for x in single)},
        "explicitRootLabelCostPercent": round(100*(labeled_cost/total_cost), 3) if total_cost else 0,
    }


def is_subscription(provider, model):
    plans = {"opencode-go", "minimax-token-plan", "minimax-coding-plan"}
    backend = provider.casefold().replace("_", "-").rsplit("/", 1)[-1]
    if backend in plans:
        return True
    model_backend, separator, _ = model.casefold().replace("_", "-").partition("/")
    return backend == "opencode" and bool(separator) and model_backend in plans


def benchmark_roots(benchmark_dir, temp_root=None):
    temp_root = temp_root or Path(tempfile.gettempdir())
    roots = {}
    if not benchmark_dir.is_dir():
        return roots
    for benchmark in benchmark_dir.iterdir():
        if not benchmark.is_dir():
            continue
        roots[os.path.realpath(benchmark)] = benchmark.name
        for mirror in temp_root.glob(benchmark.name + "-*"):
            if mirror.is_dir():
                roots[os.path.realpath(mirror)] = benchmark.name
    return roots


def role_for_usage(agent, row, profiles):
    if agent:
        return role(agent, profiles)
    if str(row.get("provider", "")).startswith("claude-code"):
        return "Claude Code Subagent (unlinked)" if row.get("subagent") else "Claude Code User"
    provider = "opencode" if row.get("provider", "").startswith("opencode/") else row.get("provider", "").split("/")[-1]
    mapped = role({"provider": provider, "config": {"model": row.get("model")}}, profiles)
    if mapped != "unknown":
        return mapped
    if row.get("model") == "codex-auto-review":
        return "Code Reviewer"
    return "unknown"


def profile_project_maps(home, paseo, benchmark_dir=None):
    config = load(paseo / "config.json", {}) or {}
    profiles = profile_maps(config)
    projects, project_names = {}, {}
    project_paths, primary_names = {}, defaultdict(set)
    managed_worktrees = Path(os.path.realpath(paseo / "worktrees"))
    pitems = load(paseo / "projects/projects.json", []) or []
    for item in pitems if isinstance(pitems, list) else []:
        item = as_object(item)
        name = text(item.get("customName")) or text(item.get("displayName")) or text(item.get("name"))
        if not name:
            continue
        name = str(name).split("/")[-1]
        project_id = text(item.get("projectId"))
        if project_id:
            project_names[project_id] = name
        if path := text(item.get("rootPath")):
            root = os.path.realpath(os.path.expanduser(path))
            key = text(item.get("projectKey"))
            projects[root] = name
            if project_id:
                project_paths[project_id] = root
            if key and not Path(root).is_relative_to(managed_worktrees):
                primary_names[key].add(name)
    # Some duplicate Paseo registrations outlive the worktree and its workspace record.
    for item in pitems if isinstance(pitems, list) else []:
        item = as_object(item)
        project_id = text(item.get("projectId"))
        root = project_paths.get(project_id)
        names = primary_names.get(text(item.get("projectKey")), ())
        if root and len(names) == 1 and Path(root).is_relative_to(managed_worktrees) and not os.path.isdir(root):
            name = next(iter(names))
            projects[root] = name
            project_names[project_id] = name
    git_roots = dict.fromkeys(projects)
    wdoc = load(paseo / "projects/workspaces.json", []) or []
    witems = wdoc.get("workspaces", []) if isinstance(wdoc, dict) else wdoc
    if isinstance(witems, dict):
        witems = list(witems.values())
    for item in witems if isinstance(witems, list) else []:
        if not isinstance(item, dict):
            continue
        main = text(item.get("mainRepoRoot"))
        main = os.path.realpath(os.path.expanduser(main)) if main else None
        # A worktree may have been registered independently under its own slug.
        project_id = text(item.get("projectId"))
        known_name = project_names.get(project_id)
        if main and project_paths.get(project_id) not in (None, main):
            known_name = Path(main).name
        name = (projects.get(main) or known_name or text(item.get("projectName")) or
                text(item.get("displayName")) or text(item.get("name")))
        if not name:
            continue
        name = str(name).split("/")[-1]
        if main:
            projects.setdefault(main, name)
            git_roots[main] = None
        for root in (text(item.get("worktreeRoot")), text(item.get("cwd"))):
            if root:
                root = os.path.realpath(os.path.expanduser(root))
                if main:
                    projects[root] = name
                else:
                    projects.setdefault(root, name)
    git_projects = {}
    for root in git_roots:
        identity = git_identity(root)
        if not identity:
            continue
        common, checkout, top = identity
        if top != root:
            continue
        if common == checkout:
            git_projects[common] = projects[root]
        elif Path(common).name != ".git":
            git_projects.setdefault(common, projects[root])
    # Optional benchmark workspaces can exist outside the Paseo project index.
    benchmarks = benchmark_roots(benchmark_dir) if benchmark_dir else {}
    projects.update(benchmarks)
    by_id, current_sessions, legacy_sessions = {}, {}, {}
    for _, stream in regular_streams(paseo, "agents", ".json"):
        try:
            agent = json.load(stream)
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(agent, dict):
            continue
        for key in ("labels", "config", "runtimeInfo"):
            agent[key] = as_object(agent.get(key))
        aid = text(agent.get("id"), "").strip()
        agent["id"] = aid or None
        if aid:
            by_id[aid] = agent
        sid = text(agent["runtimeInfo"].get("sessionId"))
        if sid:
            current_sessions[sid] = agent
        elif sid := text(agent.get("sessionId")) or text(agent.get("session_id")):
            legacy_sessions[sid] = agent
    agents = legacy_sessions | current_sessions
    return profiles, projects, agents, by_id, agents, git_projects, benchmarks


def usage_attribution(profiles, project_roots, agents, agent_ids, git_projects, benchmarks, *, private_metadata=False):
    @functools.cache
    def resolve_cwd(cwd):
        return project_for_cwd(cwd, project_roots, git_projects, benchmarks)

    def attribute(row):
        agent = agents.get(row["sid"])
        # A parent can supply project and deliverable context for its Claude
        # Code subagent. Role attribution stays with the child.
        role_name = role_for_usage(None if row.get("subagent") else agent, row, profiles)
        if not private_metadata:
            role_name = normalize_role(role_name)
        project = resolve_cwd(text(row.get("cwd")))
        current = agent
        seen_agents = set()
        while project == "unknown" and current and current.get("id") not in seen_agents:
            project = resolve_cwd(text(current.get("cwd")))
            if project == "unknown":
                name = text(current.get("projectName")) or text(current.get("project"))
                if name:
                    project = Path(name).name or "unknown"
            seen_agents.add(current.get("id"))
            current = agent_ids.get(parent_id(current))
        return agent, role_name, project

    return attribute


def git_identity(cwd):
    if not os.path.isdir(cwd):
        return None
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute",
             "--git-common-dir", "--absolute-git-dir", "--show-toplevel"],
            capture_output=True, text=True, timeout=3, check=True,
        )
        common, checkout, top = result.stdout.splitlines()
        return tuple(os.path.realpath(path) for path in (common, checkout, top))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def closest_project(cwd, roots):
    matches = ((root, name) for root, name in roots.items() if cwd == root or cwd.startswith(root + os.sep))
    return max(matches, key=lambda match: len(match[0]), default=(None, None))


def project_for_cwd(cwd, roots, git_projects=None, benchmarks=None):
    if not cwd:
        return "unknown"
    real = os.path.realpath(os.path.expanduser(str(cwd)))
    _, benchmark = closest_project(real, benchmarks or {})
    if benchmark:
        return benchmark
    root, project = closest_project(real, roots)
    identity = git_identity(real)
    if identity:
        common, _, top = identity
        if root and root.startswith(top + os.sep):
            return project
        name = (git_projects or {}).get(common)
        if not name and Path(common).name == ".git":
            main = Path(common).parent
            name = roots.get(str(main)) or main.name
        if name:
            return name
    return project or "unknown"


def _opencode_count(value):
    # OpenCode counters are JSON numbers written by JavaScript.
    if type(value) in (int, float) and 0 <= value <= 2**53 - 1 and value == int(value):
        return int(value)
    return None


def _opencode_usage(usage):
    if not isinstance(usage, dict) or not isinstance(cache := usage.get("cache", {}), dict):
        raise ValueError("Invalid OpenCode token counters")
    counts = (
        _opencode_count(usage.get("input", 0)),
        _opencode_count(cache.get("read", 0)),
        _opencode_count(cache.get("write", 0)),
        _opencode_count(usage.get("output", 0)),
        _opencode_count(usage.get("reasoning", 0)),
    )
    if None in counts:
        raise ValueError("Invalid OpenCode token count")
    uncached, read, write, output, reasoning = counts
    total = _opencode_count(usage.get("total"))
    subtotal = uncached + read + write + output
    # v1.3.0 stores the SDK's output; v1.19.0 subtracts reasoning first.
    # Both can pass through an SDK total. Use exact per-message reconciliation
    # as evidence for including separate reasoning. Otherwise keep the stored
    # subtotal and flag cases where an inclusive reading is uncorroborated.
    if reasoning and total == subtotal + reasoning:
        return (uncached, read, write, output + reasoning), False
    ambiguous = reasoning > 0 and (total != subtotal or reasoning > output)
    return (uncached, read, write, output), ambiguous


def read_opencode(path, start, end, missing):
    rows = []
    diagnostics = ReadDiagnostics()
    ambiguous = 0
    try:
        if not path.exists():
            return rows
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            columns = {column[1] for column in con.execute("PRAGMA table_info(session)")}
            agent_column = "s.agent" if "agent" in columns else "NULL"
            messages = con.execute(
                f"SELECT m.session_id, m.time_created, CAST(m.data AS BLOB), s.directory, {agent_column} "
                "FROM message m LEFT JOIN session s ON s.id = m.session_id"
            )
            for sid, created, payload, cwd, agent in messages:
                data = decode_row(payload, diagnostics)
                if data is None or data.get("role") != "assistant":
                    continue
                sid = text(sid)
                try:
                    time = data.get("time", {})
                    stamp = time.get("created", created) if isinstance(time, dict) else None
                    day = iso_day(stamp) if type(stamp) in (int, float, str) else None
                    if day is None or sid is None:
                        raise ValueError("Invalid OpenCode message metadata")
                    if not start <= day <= end or data.get("tokens") is None:
                        continue
                    tok, unresolved = _opencode_usage(data["tokens"])
                except (TypeError, ValueError, RecursionError):
                    diagnostics.malformed_rows += 1
                    continue
                ambiguous += unresolved
                if not any(tok) and not unresolved:
                    continue
                model = text(data.get("modelID"), "unknown")
                provider = text(data.get("providerID"), "opencode")
                rows.append(dict(provider=f"opencode/{provider}", model=model,
                                 day=day, source="opencode", sid=sid, ts=stamp, tok=tok,
                                 cwd=text(cwd, ""), opencode_agent=text(agent),
                                 ambiguous_reasoning=unresolved))
    except (OSError, sqlite3.Error):
        missing.append("OpenCode SQLite database could not be read")
    if diagnostics.malformed_rows:
        missing.append(f"OpenCode SQLite reader skipped {diagnostics.malformed_rows} malformed message row(s)")
    if ambiguous:
        print(
            "OpenCode usage coverage is incomplete. "
            f"Used the stored subtotal for {ambiguous} message(s) with ambiguous reasoning counters.",
            file=sys.stderr,
        )
    return rows


def read_quota_history(path, start, end, diagnostics):
    readings = []
    try:
        with regular_file(path) as stream:
            if stream is None:
                return readings
            for item in jsonl_rows(stream, diagnostics):
                day = iso_day(item.get("logged_at", item.get("timestamp")))
                if not day or not start <= day <= end or item.get("percent") is None:
                    continue
                percent = item["percent"]
                if text(item.get("provider")) and type(percent) in (int, float) and 0 <= percent <= 100:
                    readings.append(item)
                else:
                    diagnostics.malformed_rows += 1
    except OSError:
        pass
    return readings


def read_codex(root, start, end, missing, diagnostics=None, *, cache_rows=None):
    return codex_usage.read_codex(root, start, end, iso_day, missing, diagnostics, cache_rows=cache_rows)


CLAUDE_MATCH_SECONDS = 300


def _claude_match_key(row):
    return row["source"], row["model"], row["tok"]


class _ClaudeMatchIndex:
    def __init__(self, rows):
        entries = defaultdict(list)
        for group, identified, row in rows:
            key = _claude_match_key(row)
            entries[key, False].append((row["when"], group))
            if not identified:
                entries[key, True].append((row["when"], group))

        self.entries = {}
        for key, values in entries.items():
            values.sort()
            # A range has a unique group iff its first observation is in a
            # same-group run that reaches the end of the range.
            next_group = [len(values)] * len(values)
            for i in range(len(values) - 2, -1, -1):
                next_group[i] = next_group[i + 1] if values[i][1] == values[i + 1][1] else i + 1
            self.entries[key] = values, next_group

    def unique(self, identified, group):
        match = None
        for row in group:
            data = self.entries.get((_claude_match_key(row), identified))
            if not data:
                continue
            values, next_group = data
            end = row["when"] + CLAUDE_MATCH_SECONDS
            i = bisect_left(values, (row["when"] - CLAUDE_MATCH_SECONDS, -1))
            if i == len(values) or values[i][0] > end:
                continue
            if (next_group[i] < len(values) and values[next_group[i]][0] <= end
                    or match is not None and match != values[i][1]):
                return None
            match = values[i][1]
        return match


def _anonymous_claude_matches(groups):
    native, cached = {}, {}
    for i, group in enumerate(groups):
        identified = any(row.get("identity") for row in group)
        if all(row.get("native") for row in group):
            native[i] = identified, group
        elif not any(row.get("native") for row in group):
            cached[i] = identified, group

    def index(groups):
        return _ClaudeMatchIndex((i, identified, row)
                                 for i, (identified, group) in groups.items() for row in group)

    native_index, cached_index = index(native), index(cached)
    matches, reverse = {}, {}
    for i, (identified, group) in native.items():
        candidate = cached_index.unique(identified, group)
        if candidate is not None:
            if candidate not in reverse:
                reverse[candidate] = native_index.unique(*cached[candidate])
            if reverse[candidate] == i:
                matches[i] = candidate
    return matches


def _claude_history_keys(row, start, end):
    # Anonymous cache/native mirrors can straddle a day boundary. Keep the
    # neighboring time buckets available without loading those rows in memory.
    if not start.toordinal() - 1 <= row["day"].toordinal() <= end.toordinal() + 1:
        return ()
    bucket = int(row["when"] // CLAUDE_MATCH_SECONDS)
    offsets = (-1, 0, 1) if row["in_window"] else (0,)
    return tuple(("nearby", json.dumps((*_claude_match_key(row), bucket + offset))) for offset in offsets)


def read_claude(root, start, end, rows, missing, diagnostics):
    scanned, disk_days, digests = set(), set(), {}
    merged = []
    position = 0
    outside_diagnostics = ReadDiagnostics()
    with claude_usage.window_snapshots() as snapshots:
        for path, stream in transcript_streams(root, "projects", missing=missing):
            source = str(path)
            stem, parent = claude_usage.transcript_location(path)
            digest = hashlib.sha256()
            current_session = parent or stem
            snapshots.begin_transcript()
            has_anonymous = False
            try:
                scanned.add(source)
                for ordinal, item in enumerate(claude_usage.transcript_rows(stream, diagnostics, digest)):
                    timestamp = item.get("timestamp")
                    day = iso_day(timestamp)
                    if day is None:
                        continue
                    in_window = start <= day <= end
                    if in_window:
                        disk_days.add(day)
                    session_key, sid, subagent, origin = claude_usage.record_owner(
                        item, stem, parent, current_session)
                    if not subagent:
                        current_session = sid
                    cwd = snapshots.cwd(session_key, text(item.get("cwd")))
                    message = claude_usage.assistant_message(item)
                    components = claude_usage.assistant_usage(
                        message, diagnostics if in_window else outside_diagnostics)
                    if components is None:
                        continue
                    counts, long_ttl, present = components
                    row = dict(
                        provider="claude-code", model=text(message.get("model"), "unknown"), day=day,
                        source=source, sid=sid, session_key=session_key, ts=timestamp, when=epoch(timestamp),
                        tok=counts, cache_create_long=long_ttl, present=present,
                        cwd=cwd or "", subagent=subagent,
                        identity=claude_usage.message_identity(message, item), uuid=text(item.get("uuid")),
                        origin=origin, child_path=bool(parent), replay=bool(parent and not subagent), native=True,
                        in_window=in_window, ordinal=ordinal, position=position,
                    )
                    position += 1
                    extra_keys = _claude_history_keys(row, start, end)
                    has_anonymous |= bool(extra_keys) and not (row["identity"] or row["uuid"])
                    snapshots.add(row, extra_keys)
            except OSError:
                missing.append(source)
            else:
                if has_anonymous:
                    digests[source] = digest.digest()

        for row in rows:
            if provider_family(row["provider"]) != "claude":
                merged.append(row)
                continue
            when = epoch(row["ts"])
            if when is None or not math.isfinite(when) or (row["model"] == "<synthetic>" and not any(row["tok"])):
                continue
            row = dict(row, when=when, position=position, in_window=start <= row["day"] <= end)
            position += 1
            snapshots.add(row, _claude_history_keys(row, start, end))

        groups = claude_usage.snapshot_groups(snapshots.matching(), digests, diagnostics)

    matches = _anonymous_claude_matches(groups)
    absorbed = set(matches.values())
    added = 0
    for index, group in enumerate(groups):
        if index in absorbed:
            continue
        anonymous = groups[matches[index]] if index in matches else []
        # An anonymous cache match shadows a native snapshot. Keep the native
        # call's counters and timestamp, even if the cached snapshot was partial.
        selected, long_ttl = claude_usage.selected_usage(group, ttl_evidence=anonymous)
        first = min(group, key=lambda row: row["when"])
        if not first["in_window"]:
            continue
        evidence = group + anonymous
        native = [row for row in group if row.get("native")]
        owner = claude_usage.snapshot_owner(evidence)
        subagent = owner["subagent"] if owner.get("origin") else any(row.get("subagent") for row in evidence)
        merged.append(dict(
            provider="claude-code" if native else owner["provider"], model=selected["model"],
            day=first["day"], source=owner["source"], sid=owner["sid"], ts=first["ts"],
            tok=selected["tok"], cache_create_long=long_ttl, cwd=owner.get("cwd", ""),
            subagent=subagent,
        ))
        added += bool(native) and not any(not row.get("native") for row in evidence)
    return merged, added, scanned, disk_days


_UNAVAILABLE_QUOTA = object()


def quota_lines(readings, codex_weekly):
    lines = []
    weekly_seen = False
    providers = as_object(readings).get("providers")
    unavailable = not isinstance(providers, dict)
    rejected = int(unavailable and readings is not _UNAVAILABLE_QUOTA)
    for provider, data in as_object(providers).items():
        items = as_object(data).get("readings", [])
        if not text(provider) or not isinstance(data, dict) or not isinstance(items, list):
            rejected += 1
            continue
        for item in items:
            if not isinstance(item, dict) or not text(item.get("kind")):
                rejected += 1
                continue
            if item.get("kind") != "quota":
                continue
            label, reading_id, percent = item.get("label"), item.get("id"), item.get("percent")
            window = item.get("window")
            reset = as_object(window).get("resetsAt")
            if ((percent is not None and (type(percent) not in (int, float) or not 0 <= percent <= 100))
                    or (window is not None and not isinstance(window, dict))
                    or (label not in (None, "") and not text(label))
                    or (reading_id not in (None, "") and not text(reading_id))
                    or (reset is not None and (type(reset) not in (int, float, str) or iso_day(reset) is None))
                    or not (label or reading_id)):
                rejected += 1
                continue
            label = label or reading_id
            if provider == "codex" and (reading_id == "weekly" or label.casefold() == "weekly"):
                weekly_seen = True
                if percent is None:
                    lines.append(codex_weekly_line(codex_weekly, "Paseo supplied no percentage"))
                    continue
            if (provider == "codex" and (reading_id == "session" or label.casefold() == "session")
                    and codex_weekly and codex_weekly["primaryOnly"]):
                session_reset = epoch(reset)
                if session_reset is not None and session_reset == epoch(codex_weekly.get("resetsAt")):
                    lines.append(f"- codex {label}: unavailable (Paseo labeled the weekly reading as Session)")
                    continue
            value = f"{percent}%" if percent is not None else "unavailable (Paseo supplied no percentage)"
            lines.append(f"- {provider} {label}: {value}")
    if not weekly_seen:
        reason = ("Paseo quota cache unavailable" if unavailable
                  else "Paseo supplied no Codex weekly reading")
        lines.append(codex_weekly_line(codex_weekly, reason))
    if rejected:
        lines.append(f"- Malformed current quota entries skipped: {rejected}.")
    return lines


def codex_weekly_line(reading, reason):
    if reading is not None:
        return f"- codex Weekly: {reading['percent']:g}% (Codex session log, {reading['timestamp']})"
    return f"- codex Weekly: unavailable ({reason} and no Codex weekly reading was captured in this report window)"


def build(args):
    home = Path(args.home).expanduser() if args.home is not None else None
    claude, codex, opencode = provider_directories(home)
    paseo = Path(getattr(args, "paseo_home", None) or (home / ".paseo" if home else local_paseo_home())).expanduser()
    opencode_db = opencode / "opencode.db"
    missing = []
    missing_usage = []
    diagnostics = ReadDiagnostics()
    private_metadata = getattr(args, "private_metadata", False)
    cache_path = paseo / "usage-limits/scan-cache.json"
    cache = load(cache_path)
    if cache is None:
        missing.append(str(cache_path))
        if os.path.lexists(cache_path):
            missing_usage.append(str(cache_path))
    elif not isinstance(cache, dict) or not isinstance(cache.get("files", {}), dict):
        diagnostics.malformed_rows += 1
    rates = rate_table(load(paseo / "usage-limits/model-rates.json"))
    readings = load(paseo / "usage-limits/last-readings.json", _UNAVAILABLE_QUOTA)
    if readings is _UNAVAILABLE_QUOTA:
        missing.append(str(paseo / "usage-limits/last-readings.json"))
    profiles, project_roots, agents, agent_ids, _, git_projects, benchmarks = profile_project_maps(
        home or Path.home(), paseo, getattr(args, "benchmarks", None))
    attribute = usage_attribution(profiles, project_roots, agents, agent_ids, git_projects, benchmarks,
                                  private_metadata=private_metadata)

    def agent_title(aid):
        if private_metadata:
            agent = agent_ids.get(aid) or agents.get(aid) or {}
            return text(agent.get("title"), "(untitled)")
        return display_id("agent", aid)

    deliverable_leads = deliverable_roots(agent_ids, profiles)
    groups = deliverable_groups(agent_ids, deliverable_leads)
    reviewer = reviewer_options(load(paseo / "config.json", {}))
    start = dt.date.fromisoformat(args.since)
    end = dt.date.fromisoformat(args.until) if args.until else dt.datetime.now().date()
    seen = set()
    codex_cache, other_cache = [], []
    historical_diagnostics = ReadDiagnostics()
    for source, entry in as_object(as_object(cache).get("files")).items():
        if not text(source) or not isinstance(entry, dict) or not isinstance(entry.get("rows", []), list):
            diagnostics.malformed_rows += 1
            continue
        stem, parent = claude_usage.transcript_location(source)
        suffix = codex_usage.session_uuid(stem)
        for raw in entry.get("rows", []):
            r = object_row(raw, diagnostics)
            if r is None:
                continue
            provider = text(r.get("providerId"), "unknown")
            family = provider_family(provider)
            timestamp = r.get("timestampMs", r.get("timestamp"))
            day = iso_day(timestamp)
            if not day:
                diagnostics.malformed_rows += 1
                continue
            key = text(r.get("dedupKey"))
            in_window = start <= day <= end
            if family not in ("claude", "codex") and not in_window:
                continue
            if family not in ("claude", "codex") and key and (provider, key) in seen:
                continue
            components = _cache_token_components(r, diagnostics if in_window else historical_diagnostics)
            if components is None:
                continue
            counts, long_ttl = components
            row = dict(provider=provider, model=text(r.get("model"), "unknown"), day=day,
                       source=source, sid=suffix, ts=timestamp, tok=counts, cache_create_long=long_ttl or 0)
            if family == "claude":
                row.update(
                    sid=parent or text(r.get("sessionId")) or stem, cache_create_long=long_ttl,
                    cwd=text(r.get("cwd"), ""), subagent=claude_usage.is_sidechain(r, parent),
                    child_path=bool(parent), identity=claude_usage.cache_identity(r), cache_key=key,
                )
            elif family == "codex":
                cache_session_id = text(r.get("sessionId")) or suffix
                row.update(sid=cache_session_id or stem, cache_session_id=cache_session_id,
                           response_id=codex_usage.cache_response_id(r))
                codex_cache.append(row)
                continue
            elif key:
                seen.add((provider, key))
            other_cache.append(row)

    rows, codex_coverage = read_codex(codex, start, end, missing_usage, diagnostics, cache_rows=codex_cache)
    rows, claude_log_rows, claude_scanned, claude_disk_days = read_claude(
        claude, start, end, rows + other_cache, missing_usage, diagnostics)
    rows.extend(read_opencode(opencode_db, start, end, missing_usage))

    totals = defaultdict(lambda: [0, 0, 0, 0, 0.0, 0])
    provider_role_costs = defaultdict(float)
    labeled_role_providers = defaultdict(set)
    model_role_costs = defaultdict(float)
    agent_stats = defaultdict(lambda: {"tok": [0, 0, 0, 0], "cost": 0., "calls": 0, "peak": 0, "inputs": [], "outputs": [], "contexts": [], "times": [], "waste": 0})
    unattributed, unpriced = Counter(), Counter()
    all_call_rows = []
    cost_budget = ReportCostBudget()
    model_pricing = defaultdict(Counter)
    unpriced_components = Counter()
    ambiguous_calls = overflow_calls = 0
    deliverable_stats = {}
    fact_stats = defaultdict(Counter)
    dimensions = {name: defaultdict(Counter) for name in ("models", "providers", "roles", "projects", "days")}
    orchestrator_cost = missing_deliverable_cost = unattributed_cost = 0.0
    missing_deliverable_calls = 0
    for r in rows:
        a, ro, pr = attribute(r)
        model = r["model"]
        provider = r["provider"]
        u, c, cc, o = r["tok"]
        price = price_call(provider, model, r["tok"], rates,
                           long_write=r.get("cache_create_long"), **reviewer)
        included = cost_budget.include(price.known_subtotal)
        cost = price.known_subtotal if included else 0.0
        estimated = included and price.estimated
        ambiguous = r.get("ambiguous_reasoning", False)
        incomplete = not price.complete or not included or ambiguous
        known = included and bool(price.priced_components)
        key = (provider, model)
        model_pricing[key].update(known=int(known), incomplete=int(incomplete), estimated=int(estimated))
        ambiguous_calls += ambiguous
        overflow_calls += not included
        if not price.complete or not included:
            unpriced[model] += 1
            unpriced_components.update(price.missing_components)
        subscription = is_subscription(provider, model)
        t = totals[key]; t[0] += u; t[1] += c; t[2] += cc; t[3] += o; t[4] += cost; t[5] += 1
        if not a:
            unattributed[provider] += 1
        if a and not r.get("subagent") and ro != "unknown":
            labeled_role = explicit_role(a, provider_family(provider), [ro], profiles[4])
            if ro == (labeled_role if private_metadata else normalize_role(labeled_role)):
                labeled_role_providers[ro].add(provider_family(provider))
        provider_role_costs[(provider, ro)] += cost
        model_role_costs[(model, ro)] += cost
        lead = deliverable_leads.get(a["id"]) if a else None
        deliverable_id, deliverable_name = None, None
        if a and not r.get("subagent") and ro in ORCHESTRATOR_ROLES:
            orchestrator_cost += cost
        elif lead is None:
            if a and ro != "unknown":
                missing_deliverable_cost += cost
                missing_deliverable_calls += 1
            else:
                unattributed_cost += cost
        else:
            group_key, group_name, root_labeled = groups[lead["id"]]
            key = pr, group_key
            if private_metadata:
                deliverable_id = f"{pr}|{group_key}"
                deliverable_name = group_name
            else:
                deliverable_id = deliverable_name = display_id("deliverable", key)
            stat = deliverable_stats.setdefault(key, {
                "name": deliverable_name, "project": pr, "agents": set(), "roles": Counter(),
                "cost": 0.0, "prs": set(), "times": [], "rootLabeled": root_labeled,
            })
            stat["agents"].add(str((a or {}).get("id") or r["sid"]))
            stat["roles"][ro] += cost; stat["cost"] += cost
            pr_label = (lead.get("labels") or {}).get("pr") or (a.get("labels") or {}).get("pr")
            if pr_label:
                pr_label = str(pr_label).lstrip("#")
                if private_metadata or re.fullmatch(r"[0-9]+", pr_label):
                    stat["prs"].add(pr_label)
            stat["times"].append(r["day"].isoformat())
        fact_key = (r["day"].isoformat(), pr, deliverable_id, deliverable_name, ro, provider, model)
        amounts = dict(input=u, cached=c, cacheCreate=cc, output=o, context=u+c+cc,
                       totalTokens=u+c+cc+o, calls=1, cost=cost)
        fact_stats[fact_key].update(amounts)
        for dimension, name in (("models", model), ("providers", provider), ("roles", ro),
                                ("projects", pr), ("days", r["day"].isoformat())):
            dimensions[dimension][name].update(amounts)
        if a and not r.get("subagent"):
            ast = agent_stats[str(a.get("id") or r["sid"])]
            ast["tok"][0] += u; ast["tok"][1] += c; ast["tok"][2] += cc; ast["tok"][3] += o
            ast["cost"] += cost; ast["calls"] += 1; ast["peak"] = max(ast["peak"], u+c+cc); ast["inputs"].append(u); ast["outputs"].append(o)
            ast["contexts"].append(u+c+cc)
            ast["project"] = pr
            stamp = epoch(r.get("ts"))
            ast["times"].append(stamp if stamp is not None else dt.datetime.combine(r["day"], dt.time()).timestamp())
        all_call_rows.append({"provider": provider, "model": model, "role": ro, "project": pr, "input": u, "cached": c, "cacheCreate": cc, "output": o, "cost": cost, "estimated": estimated, "subscription": subscription, "day": r["day"].isoformat()})

    total_cost = sum(t[4] for t in totals.values())
    total_spend = sum(row["cost"] for row in all_call_rows)
    unknown_role = sum(x["cost"] for x in all_call_rows if x["role"] == "unknown")
    unknown_project = sum(x["cost"] for x in all_call_rows if x["project"] == "unknown")
    pricing = sum(model_pricing.values(), Counter())
    status = coverage_status(pricing["known"], pricing["incomplete"])
    cost_text = covered_dollars(total_spend, status)
    out = [f"# AI usage report: {start} to {end}", "",
           f"Usage at list-price equivalents: {cost_text}.", ""]
    if pricing["incomplete"]:
        out += [f"{pricing['incomplete']} of {len(rows)} calls have incomplete cost coverage. "
                "Dollar breakdowns and spend shares use the available pricing subtotal.", ""]
    if ambiguous_calls:
        out += [f"Usage and cost use the stored subtotal for {ambiguous_calls} OpenCode calls "
                "with ambiguous reasoning counters.", ""]
    if pricing["estimated"]:
        out += [f"{pricing['estimated']} calls use estimated rates.", ""]
    if overflow_calls:
        out += [f"{overflow_calls} call subtotals exceeded the report's numeric range.", ""]
    out += ["## Current quota readings", ""]
    out.extend(quota_lines(readings, codex_coverage.get("weeklyQuota")))
    out += ["", "## Provider and model", "", "| Provider | Model | Input | Cached | Cache create | Output | Total tokens | Cost | Spend share | Calls |", "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for (p, m), t in sorted(totals.items(), key=lambda x: -x[1][4]):
        component_coverage = model_pricing[p, m]
        tags = " (subscription (list-price comparison))" if is_subscription(p, m) else ""
        if component_coverage["estimated"]:
            tags += " (estimate)"
        model_cost = covered_dollars(t[4], coverage_status(component_coverage["known"], component_coverage["incomplete"]))
        out.append(f"| {p} | {m}{tags} | {t[0]} | {t[1]} | {t[2]} | {t[3]} | {sum(t[:4])} | {model_cost} | {100*(t[4]/total_cost) if total_cost else 0:.1f}% | {t[5]} |")
    for label, dimension in (("Role", "roles"), ("Project", "projects"), ("Day", "days")):
        out += ["", f"## By {label.lower()}", "",
                f"| {label} | Input | Cached | Cache create | Output | Total tokens | Cost |",
                "|---|---:|---:|---:|---:|---:|---:|"]
        for name, usage in sorted(dimensions[dimension].items()):
            out.append(f"| {name} | {usage['input']} | {usage['cached']} | {usage['cacheCreate']} "
                       f"| {usage['output']} | {usage['totalTokens']} | ${usage['cost']:.2f} |")
    out += ["", "## Top 15 agents by own cost", "", "| Title | Project | Model | Effort | Calls | Duration | Peak input | Cost |", "|---|---|---|---|---:|---:|---:|---:|"]
    for sid, ast in sorted(agent_stats.items(), key=lambda x: -x[1]["cost"])[:15]:
        a = agent_ids.get(sid, {})
        duration = (max(ast['times'])-min(ast['times']))/3600 if ast['times'] else 0
        model = (a.get('config') or {}).get('model') or (a.get('runtimeInfo') or {}).get('model', 'unknown')
        out.append(f"| {agent_title(sid)} | {ast['project']} | {model} | {effort(a)} | {ast['calls']} | {duration:.1f}h | {ast['peak']} | ${ast['cost']:.2f} |")
    deliverable_json = []
    for stat in sorted(deliverable_stats.values(), key=lambda x: -x["cost"]):
        deliverable_json.append({"name": stat["name"], "project": stat["project"], "agents": len(stat["agents"]),
                                 "costByRole": dict(sorted(stat["roles"].items())), "totalCost": stat["cost"],
                                 "pr": ", ".join(sorted(stat["prs"])) or None, "firstActivity": min(stat["times"]), "lastActivity": max(stat["times"])})
    out += ["", "## Deliverables (top 25 by cost)", "", "| Deliverable | Project | Agents | Cost by role | Total cost | PR | First activity | Last activity |", "|---|---|---:|---|---:|---|---|---|"]
    for d in deliverable_json[:25]:
        by_role = ", ".join(f"{k} ${v:.2f}" for k, v in d["costByRole"].items())
        out.append(f"| {d['name']} | {d['project']} | {d['agents']} | {by_role} | ${d['totalCost']:.2f} | {d['pr'] or '—'} | {d['firstActivity']} | {d['lastActivity']} |")
    out.append("")
    out.append("Single-agent roots usually indicate a missing parent or predecessor link; this is common for agents started before agent-kit v0.2.2.")
    waste_flags = []
    for sid, ast in agent_stats.items():
        a = agent_ids.get(sid, {})
        title = agent_title(sid)
        flags = []
        if ast['calls'] > 300: flags.append(f"{title}: {ast['calls']} calls")
        if ast['peak'] > 300000: flags.append(f"{title}: peak context {ast['peak']} tokens")
        if role(a, profiles) == "Code Reviewer" and ast['times'] and (max(ast['times'])-min(ast['times']))/3600 > 6: flags.append(f"Code Reviewer over 6 hours: {title}")
        model = (a.get('config') or {}).get('model') or (a.get('runtimeInfo') or {}).get('model', '')
        if role(a, profiles) in ("Lead", "Orchestrator") and ast['outputs'] and statistics.median(ast['outputs']) < 300 and any(x in str(model).lower() for x in ('opus', 'astra', 'gpt-6.1-sol')): flags.append(f"Polling-shaped output: {title} median output {statistics.median(ast['outputs']):.0f} tokens")
        ast['waste'] = len(flags)
        waste_flags.extend(flags)
    out += ["", "## Waste flags", ""] + [f"- {x}" for x in waste_flags]
    cheap = sum(x["cost"] for x in all_call_rows if any(y in x["model"].lower() for y in ('luna', 'sonnet', 'minimax')))
    cheap_share = 100*(cheap/total_cost) if total_cost else 0
    out.append(f"- Cheap-tier spend: ${cheap:.2f} ({cheap_share:.1f}%); expensive/other: ${total_cost-cheap:.2f}.")
    # List-price rates are used for comparison even when OpenCode/Token Plan usage is subscription-covered.
    subscriptions = sum(x["cost"] for x in all_call_rows if x["subscription"])
    # Explicit labels supplement the configured role/provider pairs.
    allowed_role_providers = labeled_role_providers
    for name, p, _ in profiles[4]:
        if not private_metadata:
            name = normalize_role(name)
        allowed_role_providers[name].add(p)
    allowed_role_providers["Claude Code User"].add("claude")
    allowed_role_providers["Claude Code Subagent (unlinked)"].add("claude")
    allowed_role_providers["Code Reviewer"].add("codex")  # codex-auto-review sentinel
    role_provider_totals = defaultdict(float)
    for (p, r), cost in provider_role_costs.items():
        role_provider_totals[(provider_family(p), r)] += cost
    impossible = [(p, r, cost) for (p, r), cost in role_provider_totals.items()
                  if r != "unknown" and p not in allowed_role_providers.get(r, set())]
    model_costs_by_provider = defaultdict(float)
    for (p, _), value in totals.items():
        model_costs_by_provider[provider_family(p)] += value[4]
    identified_cost = sum(d["totalCost"] for d in deliverable_json)
    deliverable_split = deliverable_coverage(list(deliverable_stats.values()))
    explicit_role_count = sum(bool((a.get("labels") or {}).get("role")) for a in agent_ids.values())
    parent_count = sum(bool(parent_id(a)) for a in agent_ids.values())
    multi = deliverable_split["multiAgentDeliverables"]
    single = deliverable_split["singleAgentDeliverables"]
    out += ["", "## Coverage", "", f"- Claude Code usage rows added from JSONL (after Claude call reconciliation): {claude_log_rows}.", f"- Unattributed API calls by provider: {dict(unattributed) or 'none'}.", f"- Missing component pricing by model and call count: {dict(unpriced) or 'none'}.", f"- Unknown role share: {100*(unknown_role/total_spend) if total_spend else 0:.1f}% of list-price cost ({sum(x['role']=='unknown' for x in all_call_rows)} calls).", f"- Unknown project share: {100*(unknown_project/total_spend) if total_spend else 0:.1f}% of list-price cost ({sum(x['project']=='unknown' for x in all_call_rows)} calls).", f"- Cost in an identified deliverable: {100*(identified_cost/total_spend) if total_spend else 0:.1f}% (${identified_cost:.2f}).", f"- Multi-agent deliverables: {multi['count']} deliverables, ${multi['cost']:.2f}.", f"- Single-agent deliverables: {single['count']} deliverables, ${single['cost']:.2f}.", f"- Deliverable cost whose root has an explicit deliverable or predecessor label: {deliverable_split['explicitRootLabelCostPercent']:.1f}%.", f"- Agents with explicit role label: {100*explicit_role_count/len(agent_ids) if agent_ids else 0:.1f}% ({explicit_role_count}/{len(agent_ids)}).", f"- Agents with parent link: {100*parent_count/len(agent_ids) if agent_ids else 0:.1f}% ({parent_count}/{len(agent_ids)}).", f"- Orchestrator bucket cost: ${orchestrator_cost:.2f}.", f"- Known role without deliverable linkage: {missing_deliverable_calls} calls, ${missing_deliverable_cost:.2f}.", f"- Unattributed cost: ${unattributed_cost:.2f}.", f"- Subscription usage shown at list-price comparison rates: ${subscriptions:.2f}.", "- Role cost consistency by provider (role sum / provider model-cost total):"]
    for p in sorted(set(model_costs_by_provider) | {p for p, _ in role_provider_totals}):
        role_sum = sum(cost for (provider, _), cost in role_provider_totals.items() if provider == p)
        model_sum = model_costs_by_provider[p]
        delta = round(role_sum - model_sum, 6)
        if delta == 0:
            delta = 0.0
        out.append(f"  - {p}: ${role_sum:.2f} / ${model_sum:.2f}; delta ${delta:+.6f}.")
    out.append("- Impossible role/provider pairs: " + (", ".join(f"{r}/{p} ${cost:.2f}" for p, r, cost in impossible) if impossible else "none" ) + ".")
    out.append(f"- Missing or unreadable source files: {len(set(missing + missing_usage))}.")
    data_coverage = {}
    for provider in sorted({provider_family(r['provider']) for r in rows} | {'codex', 'claude', 'opencode'}):
        subset = [r for r in rows if provider_family(r['provider']) == provider]
        days = {r['day'] for r in subset}
        files = (codex_coverage['filesScanned'] if provider == 'codex' else len(claude_scanned) if provider == 'claude'
                 else int(opencode_db.exists()))
        disk_days = codex_coverage['diskDays'] if provider == 'codex' else claude_disk_days if provider == 'claude' else set()
        gaps = sorted(str(d) for d in disk_days if d and start <= d <= end and d not in days)
        data_coverage[provider] = dict(filesScanned=files, daysWithData=len(days), zeroRowDays=gaps)
        out.append(f"- Data coverage — {provider}: {files} files scanned; {len(days)} days with data." + (f" **WARNING: session files but ZERO rows on {', '.join(gaps)}.**" if gaps else ''))
    usage_source_coverage = {
        "unavailableSources": len(set(missing_usage)),
        "malformedRows": diagnostics.malformed_rows,
        "invalidCounterRows": diagnostics.invalid_counters,
        "incompleteCodexObservations": diagnostics.incomplete_codex,
        "ambiguousClaudeSnapshots": getattr(diagnostics, "ambiguous_claude", 0),
        "ambiguousOpenCodeCalls": ambiguous_calls,
        "zeroRowProviderDays": sum(len(coverage["zeroRowDays"]) for coverage in data_coverage.values()),
    }
    qhistory = read_quota_history(history_path(home, getattr(args, "state_dir", None)), start, end, diagnostics)
    out.extend(f"- {line}" for line in diagnostics.summary())
    out += ["", "## Quota history (window)", ""]
    if qhistory:
        for provider in sorted({q['provider'] for q in qhistory}):
            qs = [q for q in qhistory if q['provider'] == provider]
            reset_count = sum(bool(q.get("resetsAt")) for q in qs)
            out.append(f"- {provider}: max {max(float(q['percent']) for q in qs):.0f}%; ≥90% {sum(float(q['percent']) >= 90 for q in qs)} readings; resetsAt visible in {reset_count}/{len(qs)} readings.")
    else: out.append("- No quota history in this window.")
    used_projects = {x["project"] for x in all_call_rows if x["project"] != "unknown"}
    merged = merged_pr_counts(project_roots, start, end, used_projects) if getattr(args, "github", False) else {}
    out += ["", "## Outcome linkage (rough proxy)", "", "List-price cost per merged PR is a rough window-level proxy, not causal attribution.", "", "| Project | Merged PRs | List-price cost | Cost / merged PR |", "|---|---:|---:|---:|"]
    for project in sorted(set(merged) | {x["project"] for x in all_call_rows if x["project"] != "unknown"}):
        cost = sum(x["cost"] for x in all_call_rows if x["project"] == project)
        count = merged.get(project)
        out.append(f"| {project} | {count if count is not None else 'unavailable'} | ${cost:.2f} | {'$%.2f' % (cost/count) if count else 'n/a'} |")
    snapshot = make_snapshot(start, end, dimensions, all_call_rows, waste_flags, cheap_share, qhistory, merged)
    snapshot["deliverables"] = deliverable_json
    snapshot["facts"] = [dict(day=k[0], project=k[1], deliverable=k[2], deliverableName=k[3], role=k[4], roleCategory=normalize_role(k[4]), provider=k[5], model=k[6],
                              tokens=v["totalTokens"], **v)
                          for k, v in sorted(fact_stats.items(), key=lambda item: tuple("" if x is None else x for x in item[0]))]
    snapshot["agents"] = [dict(id=sid if private_metadata else display_id("agent", sid), title=agent_title(sid),
                               cost=round(ast['cost'], 6), calls=ast['calls'], peakContext=ast['peak'],
                               firstActivity=dt.datetime.fromtimestamp(min(ast['times']), dt.timezone.utc).isoformat(),
                               lastActivity=dt.datetime.fromtimestamp(max(ast['times']), dt.timezone.utc).isoformat())
                          for sid, ast in sorted(agent_stats.items(), key=lambda item: -item[1]['cost']) if ast['times']]
    snapshot["dataCoverage"] = data_coverage
    snapshot["usageSourceCoverage"] = usage_source_coverage
    snapshot["unpricedModelCalls"] = sum(unpriced.values())
    snapshot["pricingCoverage"] = {
        "status": status, "incompleteCalls": pricing["incomplete"], "estimatedCalls": pricing["estimated"],
        "ambiguousOpenCodeCalls": ambiguous_calls, "missingComponents": dict(unpriced_components),
        "overflowCalls": overflow_calls,
    }
    snapshot["coverage"] = {"identifiedDeliverableCostPercent": round(100*(identified_cost/total_spend), 3) if total_spend else 0,
                            "explicitRoleAgentsPercent": round(100*explicit_role_count/len(agent_ids), 3) if agent_ids else 0,
                            "parentLinkedAgentsPercent": round(100*parent_count/len(agent_ids), 3) if agent_ids else 0,
                            "orchestratorCost": orchestrator_cost, "missingDeliverableCalls": missing_deliverable_calls,
                            "missingDeliverableCost": missing_deliverable_cost,
                            "unattributedCost": unattributed_cost, **deliverable_split}
    if args.compare:
        prev = as_object(load(args.compare))
        if prev:
            out += ["", "## Week over week", ""] + compare_snapshots(snapshot, prev)
    data = {"agent_stats": agent_stats, "agent_ids": agent_ids, "profiles": profiles, "totals": totals, "rows": rows, "claude_log_rows": claude_log_rows, "snapshot": snapshot, "unknown_role_share": 100*(unknown_role/total_spend) if total_spend else 0,
            "unknown_project_share": 100*(unknown_project/total_spend) if total_spend else 0,
            "provider_role_costs": {f"{p}|{r}": round(cost, 6) for (p, r), cost in provider_role_costs.items()},
            "model_role_costs": {f"{m}|{r}": round(cost, 6) for (m, r), cost in model_role_costs.items()}}
    return "\n".join(out)+"\n", data


def merged_pr_counts(roots, start, end, used_projects=None):
    result = {}
    try:
        first = dt.datetime.combine(start, dt.time.min).astimezone(dt.timezone.utc)
        next_day = dt.datetime.combine(end + dt.timedelta(days=1), dt.time.min).astimezone(dt.timezone.utc)
        status = subprocess.run(["gh", "api", "rate_limit", "--jq", ".rate.remaining"], capture_output=True, text=True, timeout=3)
        if status.returncode != 0:
            return result
    except (OSError, OverflowError, subprocess.SubprocessError):
        return result
    # GitHub's search range includes both endpoints and has second precision.
    last = next_day - dt.timedelta(seconds=1)
    window = f"{first.isoformat()}..{last.isoformat()}"
    seen_repos = set()
    for root, project in roots.items():
        if used_projects is not None and project not in used_projects:
            continue
        if not (Path(root) / ".git").exists() and not (Path(root).parent / ".git").exists():
            continue
        try:
            remote = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=5).stdout.strip()
            m = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?", remote, re.ASCII)
            if not m:
                continue
            repo = m.group(1).removesuffix(".git")
            if repo.lower() in seen_repos:
                continue
            seen_repos.add(repo.lower())
            search = f"repo:{repo} is:pr is:merged merged:{window}"
            # The total count covers all matches even when the API caps the item listing.
            res = subprocess.run(["gh", "api", "search/issues", "--method", "GET",
                                  "-f", f"q={search}", "-F", "per_page=1"],
                                 capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                response = json.loads(res.stdout)
                if isinstance(response, dict) and response.get("incomplete_results") is False:
                    count = response.get("total_count")
                    if type(count) is int and count >= 0:
                        result[project] = count
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return result


def make_snapshot(start, end, dimensions, rows, waste, cheap_share, qhistory, merged):
    peaks = defaultdict(list)
    for row in rows:
        peaks[row["role"]].append(row["input"] + row["cached"] + row["cacheCreate"])
    # The legacy model field describes input context. All dimensions now
    # expose totalTokens with a consistent input-plus-output definition.
    for model in dimensions["models"].values():
        model["tokens"] = model["context"]
    return {
        "schemaVersion": 1, "since": start.isoformat(), "until": end.isoformat(), **dimensions,
        "totalCost": sum(r["cost"] for r in rows),
        "totalTokens": sum(v["totalTokens"] for v in dimensions["models"].values()),
        "cheapTierSharePercent": round(cheap_share, 3), "wasteFlagCount": len(waste),
        "peakContextByRole": {k: {"p50": statistics.median(v), "p90": percentile(v, .9)}
                              for k, v in peaks.items()},
        "quota": quota_aggregates(qhistory), "mergedPrs": merged,
    }


def percentile(values, p):
    values = sorted(values)
    if not values: return 0
    index = (len(values)-1)*p
    lo = int(index); hi = min(lo+1, len(values)-1)
    return values[lo] + (values[hi]-values[lo])*(index-lo)


def quota_aggregates(rows):
    result = {}
    for provider in {x["provider"] for x in rows}:
        values = [float(x["percent"]) for x in rows if x["provider"] == provider]
        result[provider] = {"maxPercent": max(values), "over90Readings": sum(v >= 90 for v in values), "resetReadings": sum(bool(x.get("resetsAt")) for x in rows if x["provider"] == provider)}
    return result


def compare_snapshots(current, previous):
    lines = [f"Compared with {previous.get('since')} to {previous.get('until')}:", "", f"- Cost: ${current['totalCost']:.2f} vs ${previous.get('totalCost', 0):.2f} ({current['totalCost']-previous.get('totalCost', 0):+.2f}).", f"- Cheap-tier share: {current['cheapTierSharePercent']:.1f}% vs {previous.get('cheapTierSharePercent', 0):.1f}%.", f"- Waste flags: {current['wasteFlagCount']} vs {previous.get('wasteFlagCount', 0)}.", "", "| Dimension | Name | Current share | Previous share | Cost change |", "|---|---|---:|---:|---:|"]
    for label, snapshot in (("Current", current), ("Previous", previous)):
        if snapshot.get("pricingCoverage", {}).get("incompleteCalls", snapshot.get("unpricedModelCalls", 0)):
            lines.insert(2, f"{label} dollar figures use the available pricing subtotal.")
    movers = []
    for dimension in ("models", "roles", "projects"):
        now, old = current.get(dimension, {}), previous.get(dimension, {})
        for name in set(now) | set(old):
            nc, oc = now.get(name, {}).get("cost", 0), old.get(name, {}).get("cost", 0)
            ns, os = nc/current["totalCost"]*100 if current["totalCost"] else 0, oc/previous.get("totalCost", 0)*100 if previous.get("totalCost", 0) else 0
            movers.append((abs(nc-oc), dimension, name, ns, os, nc-oc))
    for _, dim, name, ns, os, change in sorted(movers, reverse=True)[:15]: lines.append(f"| {dim[:-1].title()} | {name} | {ns:.1f}% | {os:.1f}% | ${change:+.2f} |")
    lines += ["", "Top movers are the largest absolute cost changes.", "", "| Role | Context tokens p50 / p90 | Previous p50 / p90 |", "|---|---:|---:|"]
    pnow, pold = current.get("peakContextByRole", {}), previous.get("peakContextByRole", {})
    for k in sorted(set(pnow) | set(pold)):
        n, o = pnow.get(k, {}), pold.get(k, {})
        lines.append(f"| {k} | {n.get('p50', 0):.0f} / {n.get('p90', 0):.0f} | {o.get('p50', 0):.0f} / {o.get('p90', 0):.0f} |")
    lines += ["", f"Quota readings: {json.dumps(current.get('quota', {}), sort_keys=True)}", f"Previous quota readings: {json.dumps(previous.get('quota', {}), sort_keys=True)}"]
    return lines


def main(argv=None):
    p = argparse.ArgumentParser(prog="agent-kit usage report", description=__doc__, allow_abbrev=False)
    p.add_argument('--since', default=(dt.date.today()-dt.timedelta(days=6)).isoformat())
    p.add_argument('--until')
    p.add_argument('--format', choices=('md', 'json'), default='md')
    p.add_argument('--out')
    p.add_argument('--save-snapshot', metavar='DIR')
    p.add_argument('--compare')
    p.add_argument('--home', type=Path, help='user data directory (default: current home)')
    p.add_argument('--paseo-home', type=Path, help='local Paseo data directory')
    p.add_argument('--state-dir', type=Path, help='agent-kit state directory')
    p.add_argument('--benchmarks', type=Path, help='optional benchmark directory for project attribution')
    p.add_argument('--private-metadata', action='store_true', help='include original agent titles, IDs and deliverable labels')
    p.add_argument('--github', action='store_true', help='query GitHub for merged PR counts')
    a = p.parse_args(argv)
    try:
        if dt.date.fromisoformat(a.since) > dt.date.fromisoformat(a.until or dt.date.today().isoformat()):
            p.error('--since must be on or before --until')
    except ValueError:
        p.error('dates must be in YYYY-MM-DD format')
    report, data = build(a)
    if a.save_snapshot:
        dest = Path(a.save_snapshot).expanduser().absolute() / f"{data['snapshot']['until']}.json"
        snapshot = json.dumps(data['snapshot'], indent=2, sort_keys=True, allow_nan=False) + '\n'
        atomic_write(dest, Snapshot(snapshot.encode(), 0o600))
    if a.format == 'json':
        report = json.dumps({"markdown": report, "claudeLogRowsAdded": data['claude_log_rows'],
                             "calls": len(data['rows']), "snapshot": data['snapshot'],
                             "facts": data['snapshot']["facts"]}, indent=2, allow_nan=False) + '\n'
    if a.out:
        atomic_write(Path(a.out).expanduser().absolute(), Snapshot(report.encode(), 0o600))
    else:
        sys.stdout.write(report)
