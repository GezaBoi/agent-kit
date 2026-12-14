"""Shared Claude Code usage snapshot rules."""
from tools.usage_records import text, token_fields


def message_identity(message, record):
    message_id = message.get("id")
    if isinstance(message_id, str) and message_id:
        return message_id, text(record.get("requestId"))
    return None


def token_counts(usage, diagnostics):
    keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    return token_fields(usage, keys, diagnostics)


def snapshot_rank(counts):
    return counts[3], sum(counts)
