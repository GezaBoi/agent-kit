"""Shared Claude Code usage snapshot rules."""
from collections import defaultdict
from pathlib import Path

from tools.usage_records import as_object, jsonl_rows, text, token_fields, valid_counts


def message_identity(message, record):
    message_id = text(message.get("id"))
    request_id = text(record.get("requestId"))
    return (message_id, request_id) if message_id or request_id else None


def cache_identity(record):
    key = text(record.get("dedupKey"), "")
    kind, _, value = key.partition(":")
    message_id = text(record.get("messageId")) or (text(value) if kind == "message" else None)
    request_id = text(record.get("requestId")) or (text(value) if kind == "request" else None)
    return (message_id, request_id) if message_id or request_id else None


def snapshot_groups(snapshots):
    """Group immutable IDs across sources, resolving a missing ID only if unique."""
    requests_by_message = defaultdict(set)
    messages_by_request = defaultdict(set)
    for snapshot in snapshots:
        message, request = snapshot.get("identity") or (None, None)
        if message and request:
            requests_by_message[message].add(request)
            messages_by_request[request].add(message)

    groups = {}
    for index, snapshot in enumerate(snapshots):
        message, request = snapshot.get("identity") or (None, None)
        if message and not request and len(requests_by_message[message]) == 1:
            request = next(iter(requests_by_message[message]))
        if request and not message and len(messages_by_request[request]) == 1:
            message = next(iter(messages_by_request[request]))
        if message or request:
            key = "identity", message, request
        elif snapshot.get("copy_key") is not None:
            key = "copy", snapshot["copy_key"]
        elif snapshot.get("cache_key"):
            key = "cache", snapshot["cache_key"]
        else:
            key = "anonymous", index
        groups.setdefault(key, []).append(snapshot)
    return list(groups.values())


def transcript_rows(stream, diagnostics, digest):
    def lines():
        for line in stream:
            digest.update(line if isinstance(line, bytes) else line.encode("utf-8", "surrogatepass"))
            yield line

    return jsonl_rows(lines(), diagnostics)


def transcript_location(source):
    path = Path(source)
    parent = path.parent.parent.name if path.parent.name == "subagents" else None
    return path.stem, parent


def is_sidechain(record, parent):
    return bool(parent or record.get("isSidechain") is True or record.get("sidechain") is True
                or text(record.get("agentId")))


def token_components(usage, diagnostics):
    keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    counts = token_fields(usage, keys, diagnostics)
    if counts is None:
        return None
    creation = as_object(usage.get("cache_creation"))
    ttl_keys = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
    if not any(key in creation for key in ttl_keys):
        return counts, None
    ttl = valid_counts(tuple(creation.get(key, 0) for key in ttl_keys), diagnostics)
    if ttl is None:
        return None
    short, long_ttl = ttl
    uncached, read, writes, output = counts
    return (uncached, read, max(writes, short + long_ttl), output), long_ttl


def token_counts(usage, diagnostics):
    components = token_components(usage, diagnostics)
    return components[0] if components else None


def snapshot_rank(counts):
    return counts[3], sum(counts)


def selected_usage(snapshots, *, ttl_evidence=()):
    """Keep the most complete usage and a compatible explicit TTL breakdown."""
    def rank(row):
        return snapshot_rank(row["tok"]), bool(row.get("native"))

    selected = max(reversed(snapshots), key=rank)
    long_ttl = selected.get("cache_create_long")
    if long_ttl is None:
        compatible = (row for row in (*reversed(snapshots), *ttl_evidence)
                      if row["tok"][2] == selected["tok"][2] and row.get("cache_create_long") is not None)
        source = max(compatible, key=rank, default=None)
        if source is not None:
            long_ttl = source["cache_create_long"]
    return selected, long_ttl or 0
