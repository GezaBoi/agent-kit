"""Shared Claude Code usage snapshot rules."""
from collections import defaultdict
from contextlib import closing, contextmanager
from pathlib import Path
import pickle
import sqlite3

from tools.usage_records import as_object, jsonl_rows, text, token_fields, valid_counts


COUNTERS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")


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


def snapshot_groups(snapshots, digests, diagnostics):
    """Group IDs and resolve incomplete identities only with unique evidence."""
    explicit = defaultdict(set)
    signatures = defaultdict(set)
    for row in snapshots:
        identity = row.get("identity")
        if not identity or not all(identity):
            continue
        for partial in ((identity[0], None), (None, identity[1])):
            explicit[partial].add(identity)
            if row["tok"] is not None:
                signatures[partial, row["tok"]].add(identity)

    groups = {}
    for index, row in enumerate(snapshots):
        identity = row.get("identity")
        candidates = explicit.get(identity, ())
        if len(candidates) == 1:
            identity = next(iter(candidates))
        elif candidates:
            exact = signatures.get((identity, row["tok"]), ())
            if len(exact) == 1:
                identity = next(iter(exact))
            elif not row.get("native"):
                diagnostics.ambiguous_claude += row["in_window"]
                continue

        if identity:
            key = "identity", identity
        elif row.get("uuid"):
            key = "record", row["uuid"]
        elif row.get("native") and row["source"] in digests:
            key = "copy", row["session_key"], digests[row["source"]], row["ordinal"]
        elif row.get("cache_key"):
            key = "cache", row["cache_key"]
        else:
            key = "anonymous", index
        groups.setdefault(key, []).append(row)
    return list(groups.values())


class WindowSnapshots:
    """Keep window rows in memory and look up matching history on disk."""

    def __init__(self, database):
        self.database = database
        self.active = []
        self.ready = False
        self.has_cwds = False

    def begin_transcript(self):
        self.last_sid = None
        self.last_cwd = None
        if self.has_cwds:
            self.database.execute("DELETE FROM working_directories")

    def cwd(self, sid, cwd):
        """Carry cwd within each logical session, spilling interleaved sessions."""
        if self.last_sid != sid:
            if self.last_cwd:
                if not self.has_cwds:
                    self.database.execute("CREATE TABLE working_directories (sid BLOB PRIMARY KEY, cwd TEXT)")
                    self.has_cwds = True
                self.database.execute("INSERT OR REPLACE INTO working_directories VALUES (?, ?)",
                                      (pickle.dumps(self.last_sid), self.last_cwd))
            self.last_cwd = None
            self.last_sid = sid
            if not cwd and self.has_cwds:
                previous = self.database.execute("SELECT cwd FROM working_directories WHERE sid = ?",
                                                 (pickle.dumps(sid),)).fetchone()
                if previous:
                    self.last_cwd = previous[0]
        if cwd:
            self.last_cwd = cwd
        return self.last_cwd

    def add(self, row, extra_keys=()):
        message, request = row.get("identity") or (None, None)
        keys = tuple((kind, value) for kind, value in (
            ("message", message), ("request", request), ("record", row.get("uuid")),
            ("cache", row.get("cache_key")),
        ) if value) + extra_keys
        if row["in_window"]:
            self.active.append((row, keys))
        elif keys:
            if not self.ready:
                self.database.executescript("""
                    CREATE TABLE snapshots (data BLOB);
                    CREATE TABLE evidence (kind, value, snapshot);
                    CREATE INDEX evidence_lookup ON evidence (kind, value);
                    CREATE TABLE wanted (kind, value, PRIMARY KEY (kind, value)) WITHOUT ROWID;
                """)
                self.ready = True
            # This private temporary database contains only snapshots serialized
            # by this process, never serialized input from a transcript.
            index = self.database.execute("INSERT INTO snapshots VALUES (?)", (pickle.dumps(row),)).lastrowid
            self.database.executemany("INSERT INTO evidence VALUES (?, ?, ?)",
                                      ((kind, value, index) for kind, value in keys))

    def matching(self):
        rows = [row for row, _ in self.active]
        if self.ready and rows:
            self.database.executemany("INSERT OR IGNORE INTO wanted VALUES (?, ?)",
                                      (key for _, keys in self.active for key in keys))
            history = self.database.execute("""
                SELECT data FROM snapshots WHERE rowid IN (
                    SELECT evidence.snapshot FROM wanted CROSS JOIN evidence USING (kind, value)
                )
            """)
            rows.extend(pickle.loads(blob) for (blob,) in history)
        return sorted(rows, key=lambda row: row["position"])


@contextmanager
def window_snapshots():
    # An empty database filename gives SQLite a private, automatically removed
    # temporary database. Keep its page cache bounded as history grows.
    with closing(sqlite3.connect("")) as database:
        database.execute("PRAGMA cache_size = -512")
        yield WindowSnapshots(database)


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


def record_owner(record, stem, parent, current_session):
    explicit = text(record.get("sessionId"))
    session = explicit or current_session
    agent = text(record.get("agentId"))
    marked_child = is_sidechain(record, None)
    if marked_child or (parent and (not explicit or explicit == parent)):
        sid = parent or session
        child = (agent or stem).removeprefix("agent-") if parent or agent else None
        # A child path can contain replayed parent records with the same session ID.
        origin = marked_child and bool(explicit and explicit in (parent, stem))
        return (sid, child), sid, True, origin
    return session, session, False, explicit == stem


def snapshot_owner(group):
    return min(group, key=lambda row: (
        not row.get("origin"), not row.get("native"), row.get("replay", False),
        not row.get("child_path"), row["when"], row["position"],
    ))


def assistant_message(record):
    message = as_object(record.get("message"))
    if record.get("type") not in (None, "assistant") or message.get("role") not in (None, "assistant"):
        return {}
    return message


def token_components(usage, diagnostics):
    """Return counts, explicit TTL evidence, and which aggregate fields exist."""
    counts = token_fields(usage, COUNTERS, diagnostics)
    if counts is None:
        return None
    present = tuple(key in usage for key in COUNTERS)
    creation = as_object(usage.get("cache_creation"))
    ttl_keys = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
    if not any(key in creation for key in ttl_keys):
        return (counts, None, present) if any(present) else None
    ttl = valid_counts(tuple(creation.get(key, 0) for key in ttl_keys), diagnostics)
    if ttl is None:
        return None
    short, long_ttl = ttl
    uncached, read, writes, output = counts
    return (uncached, read, max(writes, short + long_ttl), output), long_ttl, (*present[:2], True, present[3])


def assistant_usage(message, diagnostics):
    raw = message.get("usage")
    components = token_components(raw, diagnostics) if raw is not None else None
    if components and message.get("model") == "<synthetic>" and not any(components[0]):
        return None
    return components


def selected_usage(snapshots, *, ttl_evidence=()):
    """Choose the strongest snapshot and fill omitted fields from earlier evidence."""
    def rank(row):
        return row["tok"][3], sum(row["tok"]), bool(row.get("native"))

    selected = max(reversed(snapshots), key=rank)
    candidates = sorted((row for row in snapshots if row["when"] <= selected["when"]),
                        key=lambda row: (row["when"], rank(row)), reverse=True)
    model = selected["model"]
    if model == "unknown":
        model = next((row["model"] for row in candidates if row["model"] != "unknown"), model)
    compatible = [row for row in candidates if row["model"] in (model, "unknown")]
    counts = tuple(
        value if present else next((row["tok"][i] for row in compatible
                                    if row.get("present", (True,) * 4)[i]), value)
        for i, (value, present) in enumerate(zip(selected["tok"], selected.get("present", (True,) * 4)))
    )
    long_ttl = selected.get("cache_create_long")
    if long_ttl is None:
        source = max((row for row in (*reversed(snapshots), *ttl_evidence)
                      if row["model"] in (model, "unknown") and row["tok"][2] == counts[2]
                      and row.get("cache_create_long") is not None), key=rank, default=None)
        if source is not None:
            long_ttl = source["cache_create_long"]
    return dict(selected, tok=counts, model=model), long_ttl or 0
