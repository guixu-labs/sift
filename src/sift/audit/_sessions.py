"""Read-only session discovery and Skill evidence. No model or CLI dependency."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from sift.audit._session_db import READ_ERRORS, Database, InvalidSource, SessionRef
from sift.audit._skill_body import Body, explicit_body, injection, text_of
from sift.audit._skill_reads import READ_TOOLS, merge_reads, reads
from sift.evals.opencode import normalize_opencode_session, opencode_records, skill_input_name
from sift.evals.structured import load_structured_records
from sift.evals.transcript import _records_from_cc


@dataclass(frozen=True)
class Session:
    """One independent session or a diagnostic. Sources include equivalent copies."""

    session_id: str
    sources: tuple[Path, ...]
    records: list[dict]
    parent_id: str | None = None
    root_id: str | None = None
    error: str = ""
    lineage_error: str = ""
    created: int | None = None
    opencode_info: dict | None = None


@dataclass(frozen=True)
class Invocation:
    session_id: str
    message_id: str
    message_index: int
    part_index: int
    call_id: str
    skill: str
    load_status: str
    output: object
    reason: str
    sources: tuple[Path, ...]
    form: str
    body: Body
    path: str = ""
    version: str = ""
    target_index: int = 0
    parent_tool_use_id: str | None = None

    @property
    def invocation_id(self) -> str:
        # Paths and iterator order are not stable across exports.
        key = (self.session_id, self.message_id, self.message_index, self.part_index, self.call_id)
        if self.form.startswith("b-"):
            key += (self.form, self.target_index, self.path)
        return sha256(json.dumps(key).encode()).hexdigest()


def _blocks(records):
    for index, record in enumerate(records):
        message = record.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            for pos, block in enumerate(content):
                if isinstance(block, dict):
                    yield index, record, message, pos, block


def _analyze_session(record: Session) -> list[Invocation]:
    """Collect evidence only. A successful read does not imply a Skill invocation."""
    if record.error:
        raise ValueError(record.error)

    results = defaultdict(list)
    calls = Counter()
    attempts = []
    for i, rec, message, pos, block in _blocks(record.records):
        sid = rec.get("native_session_id") or record.session_id
        if block.get("type") == "tool_result" and message.get("role") == "user":
            results[sid, block.get("tool_use_id")].append(block)
        elif block.get("type") == "tool_use":
            tid = block.get("id")
            calls[sid, tid] += 1
            tool = str(block.get("name")).lower()
            if block.get("_sift_legacy_anchor") or (
                message.get("role") == "assistant" and (tool == "skill" or tool in READ_TOOLS)
            ):
                attempts.append((sid, tid, i, rec, message, pos, block))

    events = []
    anchors = Counter()
    for sid, tid, index, rec, msg, pos, block in attempts:
        inp = block["input"] if isinstance(block.get("input"), dict) else {}
        skill = skill_input_name(inp).rsplit(":", 1)[-1]
        matches = results[sid, tid]
        ambiguous = calls[sid, tid] > 1 or len(matches) > 1
        result = matches[0] if tid and len(matches) == 1 and not ambiguous else {}
        status = block.get("_sift_inactive_skill") or block.get("_sift_status")
        if result.get("is_error") or block.get("_sift_is_error"):
            status = "error"
        elif not status:
            status = "completed" if result else "unknown"
        elif status == "missing_status":
            status = "unknown"
        location = (sid, msg.get("id") or rec.get("event_id") or rec.get("uuid") or "",
                    rec.get("_sift_message_index", index), block.get("_sift_part_index", pos), str(tid or ""))
        output = result.get("content")
        reason = ""
        if not tid:
            reason = "missing_call_id"
        elif ambiguous:
            reason = "ambiguous_call_id"
        elif status != "completed":
            reason = status
        elif not output:
            reason = "missing_output"
        tool = str(block.get("name")).lower()
        if tool == "skill":
            legacy = block.get("_sift_legacy_anchor")
            if legacy:
                anchors[index, skill] += 1
            events.append(Invocation(
                *location, skill, status, output, reason if skill else "missing_name", record.sources,
                "legacy" if legacy else "a", explicit_body(skill, output),
            ))
        else:
            for n, read in enumerate(reads(tool, inp, output)):
                if anchors[index, read.skill]:
                    anchors[index, read.skill] -= 1
                    continue
                events.append(Invocation(
                    *location, read.skill, status if status != "completed" else "observed_read", output,
                    reason or "read_intent_unconfirmed", record.sources, "b-read" if tool == "read" else "b-shell",
                    read.body if not reason else Body("missing"), read.path, read.version, n, rec.get("parent_tool_use_id"),
                ))
    events.extend(_injections(record, anchors))
    events.sort(key=lambda e: (e.message_index, e.part_index))
    _merge_fragments(events)
    return events


def _injections(session, anchors):
    for i, rec in enumerate(session.records):
        msg = rec.get("message") or {}
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            continue
        text = text_of(content)
        tag = re.search(r"<command-name>\s*([^<>]+?)\s*</command-name>", text)
        command = re.match(r"^/(?:[\w.-]+:)?([\w.-]+)(?:\s|$)", tag[1] if tag else text)
        sid = rec.get("native_session_id") or session.session_id
        if command and i + 1 < len(session.records):
            found = None
            for following in session.records[i + 1:i + 3]:
                system = following.get("message") or {}
                if (system.get("role") != "system" or (following.get("native_session_id") or session.session_id) != sid
                        or following.get("parent_tool_use_id") != rec.get("parent_tool_use_id")):
                    break
                text = text_of(system.get("content"))
                if "Base directory for this skill:" in text:
                    found = injection(text, command[1])
                    break
        elif i == 0:
            found = injection(text, None)
        else:
            continue
        if found:
            name, path, body = found
            if anchors[i, name]:
                continue
            yield Invocation(sid, msg.get("id") or rec.get("event_id") or rec.get("uuid") or "",
                             rec.get("_sift_message_index", i), 0, "", name, "injected", text,
                             "" if body.status == "complete" else body.status, session.sources, "c", body, path)


def _merge_fragments(events):
    # Keep each call's evidence independent. Only the closing read can complete a declaration.
    groups = defaultdict(list)
    for i, event in enumerate(events):
        if event.version and event.load_status == "observed_read":
            groups[event.session_id, event.parent_tool_use_id, event.path, event.version].append(i)
    for indices in groups.values():
        if len(indices) < 2:
            continue
        merged = merge_reads([events[i].body for i in indices])
        if merged.status == "conflict":
            for i in indices:
                events[i] = replace(events[i], body=replace(events[i].body, status="conflict"))
        elif merged.status == "complete":
            last = indices[-1]
            body = events[last].body
            if body.status == "partial" and body.lines and not body.truncated:
                events[last] = replace(events[last], body=merged)



_DB = {".db", ".sqlite", ".sqlite3"}


def _identity(data):
    info = data["info"]
    sid = info.get("id")
    if not sid:
        # A filename is not proof that two exports share an identity.
        sid = "anonymous:" + sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return sid, info.get("parentID") or info.get("parent_id")


def _native(
    data: dict, sources: tuple[Path, ...], *, ordered: bool = False, sequence: dict[str, int] | None = None
) -> Session:
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list) or not isinstance(data.get("info"), dict):
        raise InvalidSource("invalid export")
    if any(not isinstance(m, dict) or ("info" not in m and not m.get("type")) for m in data["messages"]):
        raise InvalidSource("invalid native message")
    if sequence is not None:
        # Align before assigning agents, fallback call IDs and message indices.
        def position(message):
            mid = (message.get("info") or message).get("id")
            return sequence.get(mid, len(sequence))

        data = {**data, "messages": sorted(data["messages"], key=position)}
        ordered = True
    session = normalize_opencode_session(data, ordered=ordered, keep_context=True)
    sid, parent = _identity(data)
    created = (data["info"].get("time") or {}).get("created")
    return Session(sid, sources, opencode_records(session, locations=True), parent, created=created,
                   opencode_info={"agent": session["info"].get("agent")})


def _file_ref(path: Path) -> SessionRef:
    """Index identity only. Defer transcript normalization until duplicate checks."""
    if path.stat().st_size > 128 * 1024**2:
        raise InvalidSource("file too large")
    if path.suffix == ".jsonl":
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    row = json.loads(line)
                    if "parts" in row:
                        return SessionRef(path, row["info"]["sessionID"], None)
                    if path.parent.name == "subagents":
                        return SessionRef(path, path.stem, path.parent.parent.name.removesuffix(".native"))
                    sid = row.get("sessionId") or row.get("session_id")
                    if sid:
                        return SessionRef(path, sid, None)
        return SessionRef(path, path.stem, None)
    data = json.loads(path.read_bytes())
    if data.get("format") == "sift-records":
        sid = (data.get("session") or {}).get("id") or data.get("session_id") or path.stem
        return SessionRef(path, sid, None, structured=True)
    return SessionRef(path, *_identity(data))


def _file(ref: SessionRef, sequence: dict[str, int] | None = None) -> Session:
    path = ref.path
    if ref.structured:
        return Session(ref.sid, (path,), load_structured_records(path, preserve_calls=True))
    if path.suffix == ".jsonl":
        rows = _records_from_cc(path, strict=True)
        if not rows:
            raise InvalidSource("empty jsonl")
        if "parts" in rows[0]:
            ids = {r["info"]["sessionID"] for r in rows}
            if len(ids) != 1:
                raise InvalidSource("mixed sessions")
            return _native({"info": {"id": ids.pop()}, "messages": rows}, (path,), sequence=sequence)
        ids = {r.get("sessionId") or r.get("session_id") for r in rows} - {None}
        if len(ids) > 1 or not any(isinstance(r.get("message"), dict) for r in rows):
            raise InvalidSource("invalid jsonl")
        sid = ref.sid if ref.parent else next(iter(ids), path.stem)
        return Session(sid, (path,), rows, ref.parent)
    return _native(json.loads(path.read_bytes()), (path,), sequence=sequence)


def _is_index(path: Path) -> bool:
    return path.name == "index.json" and (path.parent.name == "native" or path.parent.name.endswith(".native"))


def _discover(root: Path):
    if root.is_file():
        if root.suffix in _DB | {".json", ".jsonl"}:
            yield root
        return
    if not root.is_dir():
        raise FileNotFoundError(root)
    for path in sorted(root.iterdir()):
        if path.is_symlink() or path.name in {".extracted", ".lake", ".git"}:
            continue
        if path.is_dir():
            yield from _discover(path)
        elif not path.is_file():
            continue
        elif path.suffix in _DB | {".jsonl"} or path.match("ses_*.json") or _is_index(path):
            yield path


def _index(path: Path) -> dict[str, str | None]:
    if path.stat().st_size > 128 * 1024**2:
        raise InvalidSource("index too large")
    data = json.loads(path.read_bytes())
    entries = data if isinstance(data, list) else data["sessions"]
    result = {}
    for row in entries:
        sid = row["id"]
        parent = row.get("parentID") or row.get("parent_id")
        if not isinstance(sid, str) or not sid or Path(sid).name != sid or sid in result:
            raise InvalidSource("invalid index id")
        if parent is not None and not isinstance(parent, str):
            raise InvalidSource("invalid parent id")
        result[sid] = parent
    return result


def _lineage(sid, groups):
    seen = set()
    while sid:
        if sid in seen:
            return None, "parent_cycle"
        seen.add(sid)
        if sid not in groups:
            return None, "missing_parent"
        parents = {ref.parent for ref in groups[sid] if ref.parent}
        if len(parents) > 1:
            return None, "ambiguous_parent"
        if not parents:
            return sid, ""
        sid = parents.pop()


def _diagnostic(paths, exc, sid=""):
    reason = str(exc) if isinstance(exc, InvalidSource) else type(exc).__name__
    return Session(sid, paths, [], error=reason)


def _read_group(sid, entries, databases, groups):
    parents = {r.parent for r in groups[sid] if r.parent}
    if len(parents) > 1:
        raise InvalidSource("conflicting parents")
    first = None
    sequence = None
    # Prefer the DB sequence over export timestamps regardless of discovery order.
    # Two databases with different sequences must still conflict.
    for entry in sorted(entries.values(), key=lambda ref: not ref.v2):
        path = entry.path
        if path in databases:
            data = databases[path].read(entry)
            if entry.v2 and len(entries) > 1:
                sequence = {m["id"]: i for i, m in enumerate(data["messages"])}
            current = _native(data, (path,), ordered=entry.v2)
        else:
            current = _file(entry, sequence)
        if current.session_id != sid or (current.parent_id and current.parent_id not in parents):
            raise InvalidSource("session id mismatch")
        if first is not None and first.records != current.records:
            raise InvalidSource("conflicting copies")
        first = current
    root, issue = _lineage(sid, groups)
    return replace(first, sources=tuple(entries), parent_id=next(iter(parents), None), root_id=root, lineage_error=issue)


def _iter_sessions(source: Path, *, paths: Iterable[Path] | None = None) -> Iterator[Session]:
    """Resolve identities first, then normalize each session copy once."""
    groups = defaultdict(list)
    databases = {}
    with ExitStack() as stack:
        for path in (_discover(source) if paths is None else paths):
            try:
                if path.suffix in _DB:
                    db = Database(path, stack)
                    databases[path] = db
                    refs = db.refs()
                elif _is_index(path):
                    for sid, parent in _index(path).items():
                        member = path.with_name(sid + ".json")
                        if not member.is_file() or member.is_symlink():
                            yield Session(sid, (path,), [], error="missing_export")
                        else:
                            groups[sid].append(SessionRef(member, sid, parent))
                    continue
                else:
                    refs = [_file_ref(path)]
                for ref in refs:
                    if not isinstance(ref.sid, str) or not ref.sid or (
                        ref.parent is not None and not isinstance(ref.parent, str)
                    ):
                        raise InvalidSource("invalid session id")
                    groups[ref.sid].append(ref)
            except READ_ERRORS as exc:
                yield _diagnostic((path,), exc)

        for sid, refs in groups.items():
            entries = {r.path: r for r in refs}
            try:
                yield _read_group(sid, entries, databases, groups)
            except READ_ERRORS as exc:
                yield _diagnostic(tuple(entries), exc, sid)
