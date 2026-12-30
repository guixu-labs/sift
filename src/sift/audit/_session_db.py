"""Read OpenCode 1.x, 2.x and mixed databases in a single snapshot."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from sift.errors import InputError


class InvalidSource(ValueError):
    """Safe to report without including transcript contents."""


_SESSION_BYTES = 128 * 1024**2
READ_ERRORS = (InputError, OSError, sqlite3.Error, ValueError, TypeError, AttributeError, KeyError, RecursionError)
_V1 = {
    "session": {"id", "time_created"},
    "message": {"id", "session_id", "time_created", "data"},
    "part": {"id", "session_id", "message_id", "time_created", "data"},
}
_V2 = {
    "session_v2": {"id", "time_created"},
    "session_message": {"id", "session_id", "seq", "type", "time_created", "data"},
}


# Project inline 2.x blocks before transferring them to Python. Keep tool
# inputs, errors and text results intact. Diff metadata and reasoning are
# unused by the normalizer and must not consume the session evidence budget.
_V2_EVIDENCE = """
CASE WHEN json_valid(data) THEN
  CASE WHEN json_type(data) != 'object' THEN NULL
  WHEN type != 'assistant' THEN json_object(
    'text', json_extract(data, '$.text'), 'summary', json_extract(data, '$.summary'))
  WHEN json_type(data, '$.content') IN ('array', 'null') OR json_type(data, '$.content') IS NULL
  THEN json_object('agent', json_extract(data, '$.agent'), 'content', (
    SELECT json_group_array(CASE
      WHEN block.type != 'object' THEN NULL
      WHEN json_extract(block.value, '$.type') = 'text' THEN
        json_object('type', 'text', 'text', json_extract(block.value, '$.text'))
      ELSE json_object(
        'type', 'tool', 'name', json_extract(block.value, '$.name'),
        'id', json_extract(block.value, '$.id'), 'callID', json_extract(block.value, '$.callID'),
        'state', json_object(
          'status', json_extract(block.value, '$.state.status'),
          'input', json_extract(block.value, '$.state.input'),
          'error', json_extract(block.value, '$.state.error'),
          'content', (SELECT json_group_array(json_object('type', 'text', 'text', json_extract(r.value, '$.text')))
                      FROM json_each(block.value, '$.state.content') AS r
                      WHERE r.type = 'object' AND json_extract(r.value, '$.type') = 'text')
        ))
      END)
    FROM json_each(data, '$.content') AS block
    WHERE json_type(data, '$.content') = 'array'
      AND (block.type != 'object' OR json_extract(block.value, '$.type') IN ('tool', 'text'))
  )) END
END
"""


@dataclass(frozen=True)
class SessionRef:
    path: Path
    sid: str
    parent: str | None
    created: int = 0
    v2: bool = False
    structured: bool = False


def _snapshot(path: Path, stack: ExitStack) -> Path:
    # SQLite may create -shm/-wal even for mode=ro. If no live shared memory
    # exists, open a private copy including any uncheckpointed WAL instead.
    with path.open("rb") as f:
        header = f.read(20)
    if len(header) < 20 or not header.startswith(b"SQLite format 3\0"):
        raise InvalidSource("invalid SQLite header")
    if header[18] != 2 or Path(str(path) + "-shm").exists():
        return path
    dest = Path(stack.enter_context(TemporaryDirectory())) / path.name
    wal = Path(str(path) + "-wal")

    def stamp():
        return [(p.stat().st_size, p.stat().st_mtime_ns) for p in (path, wal) if p.exists()]

    before = stamp()
    shutil.copyfile(path, dest)
    if wal.exists():
        shutil.copyfile(wal, Path(str(dest) + "-wal"))
    if before != stamp():
        raise InvalidSource("snapshot changed")
    return dest


class Database:
    def __init__(self, path: Path, stack: ExitStack):
        self.path = path
        snapshot = _snapshot(path, stack)
        db = sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)
        self.db = stack.enter_context(closing(db))
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.schemas = {}
        for table, schema in (("session", _V1), ("session_v2", _V2)):
            if table not in tables:
                continue
            for name, required in schema.items():
                columns = {r[1] for r in db.execute(f"PRAGMA table_info({name})")}
                if name not in tables or not required <= columns:
                    raise InvalidSource(f"unsupported schema: {name}")
                if name == table:
                    self.schemas[table] = "parent_id" if "parent_id" in columns else "NULL"
        if not self.schemas:
            raise InvalidSource("unsupported schema: session")

        # Message metadata can contain hundreds of MB of file diffs. Only
        # role, agent and time affect canonical evidence. Older SQLite builds
        # without JSON1 use the bounded Python decoder.
        try:
            self.db.execute("SELECT json_valid('{}')")
        except sqlite3.OperationalError:
            self.v1_projection = self.v2_projection = "data"
        else:
            self.v2_projection = _V2_EVIDENCE
            self.v1_projection = """CASE WHEN json_valid(data) THEN json_object(
                'role', json_extract(data, '$.role'), 'agent', json_extract(data, '$.agent'),
                'time', json_extract(data, '$.time')) END"""

    def refs(self):
        # A 2.x backfill can be stale after 1.x continues writing. Compare
        # message clocks per identity, never the session's modification time.
        if len(self.schemas) == 1:
            table, parent = next(iter(self.schemas.items()))
            sql = f"SELECT id, {parent}, time_created FROM {table} ORDER BY time_created, id"
            for row in self.db.execute(sql):
                yield SessionRef(self.path, *row, v2=table == "session_v2")
            return

        # Aggregate once per table, including on unindexed database copies.
        sql = f"""
            WITH copies AS (
                SELECT id, {self.schemas['session']} AS parent, time_created, 0 AS v2, latest
                FROM session LEFT JOIN (
                    SELECT session_id, MAX(time_created) AS latest FROM message GROUP BY session_id
                ) ON session_id = id
                UNION ALL
                SELECT id, {self.schemas['session_v2']}, time_created, 1, latest
                FROM session_v2 LEFT JOIN (
                    SELECT session_id, MAX(time_created) AS latest FROM session_message GROUP BY session_id
                ) ON session_id = id
            ), ranked AS (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY latest DESC, v2) AS priority
                FROM copies
            )
            SELECT id, parent, time_created, v2 FROM ranked WHERE priority=1 ORDER BY time_created, id
        """
        for sid, parent, created, v2 in self.db.execute(sql):
            yield SessionRef(self.path, sid, parent, created, bool(v2))

    def read(self, ref: SessionRef) -> dict:
        remaining = _SESSION_BYTES

        def decode(raw, location):
            nonlocal remaining
            if not isinstance(raw, (str, bytes)):
                raise InvalidSource(location)
            remaining -= len(raw.encode() if isinstance(raw, str) else raw)
            if remaining < 0:
                raise InvalidSource("session too large")
            try:
                data = json.loads(raw)
            except ValueError:
                raise InvalidSource(location) from None
            if not isinstance(data, dict):
                raise InvalidSource(location)
            return data

        info = {"id": ref.sid, "parentID": ref.parent, "time": {"created": ref.created}}
        reader = self._v2_messages if ref.v2 else self._v1_messages
        return {"info": info, "messages": reader(ref.sid, decode)}

    def _v2_messages(self, sid, decode):
        sql = f"""SELECT id, type, time_created, {self.v2_projection} FROM session_message
                 WHERE session_id=? AND type IN ('user','assistant','system','skill','synthetic','compaction')
                 ORDER BY seq, id"""
        messages = []
        for mid, kind, created, raw in self.db.execute(sql, (sid,)):
            data = decode(raw, f"invalid message {mid}")
            if not mid:
                raise InvalidSource("missing message id")
            if kind == "assistant":
                content = data.get("content") or []
                if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
                    raise InvalidSource(f"invalid message {mid}")
            data.update(id=mid, type=kind)
            data.setdefault("time", {"created": created})
            messages.append(data)
        return messages

    def _v1_messages(self, sid, decode):
        messages = {}
        sql = f"SELECT id, {self.v1_projection} FROM message WHERE session_id=? ORDER BY time_created,id"
        for mid, raw in self.db.execute(sql, (sid,)):
            info = decode(raw, f"invalid message {mid}")
            if mid in messages or not mid or not info.get("role"):
                raise InvalidSource(f"invalid message {mid}")
            messages[mid] = {"info": {**info, "id": mid}, "parts": []}
        sql = """SELECT id, message_id,
                 CASE WHEN length(CAST(data AS BLOB)) <= 134217728 THEN data END
                 FROM part WHERE session_id=? ORDER BY time_created,id"""
        for pid, mid, raw in self.db.execute(sql, (sid,)):
            part = decode(raw, f"invalid part {pid}")
            if mid not in messages or not part.get("type"):
                raise InvalidSource(f"invalid part {pid}")
            part.setdefault("id", pid)
            messages[mid]["parts"].append(part)
        return list(messages.values())
