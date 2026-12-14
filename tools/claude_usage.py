"""Shared Claude Code usage snapshot rules."""


def message_identity(message, record):
    message_id = message.get("id")
    if isinstance(message_id, str) and message_id:
        return message_id, record.get("requestId") or None
    return None


def token_counts(usage):
    keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    return tuple(int(usage.get(key, 0) or 0) for key in keys)


def snapshot_rank(counts):
    return counts[3], sum(counts)
