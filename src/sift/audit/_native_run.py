"""Plan isolated audits from a single pass over native session snapshots."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256

from sift.audit._sessions import Invocation, Session, _analyze_session
from sift.audit._skill_body import Body
from sift.audit.slice import opencode_skill_anchor, slice_records
from sift.evals.opencode import RecordTranscript, skill_span_has_execution


@dataclass
class Job:
    name: str
    body: Body
    scope: str
    calls: list[Invocation] = field(default_factory=list)
    segments: list[RecordTranscript] = field(default_factory=list)
    reason: str = ""

    def identity(self, session_id, snapshot):
        key = [session_id, snapshot, self.name, self.body.body_hash, self.body.file_hash, self.scope,
               [call.invocation_id for call in self.calls]]
        return sha256(json.dumps(key).encode()).hexdigest()


def _audit_records(session, events, active):
    """Use only successful Skill boundaries. Never manufacture tool calls."""
    inactive = {e.call_id for e in events if e.form == "a" and e.call_id not in active}
    if session.opencode_info is not None and not inactive:
        return session.records
    records = []
    for record in session.records:
        msg = record.get("message") or {}
        content = msg.get("content")
        if not isinstance(content, list):
            records.append(record)
            continue
        blocks = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result" and block.get("tool_use_id") in inactive:
                continue
            if block.get("type") == "tool_use" and str(block.get("name")).lower() == "skill":
                event = active.get(block.get("id"))
                if not event:
                    continue
                block = {**block, "name": "Skill", "input": {**block["input"], "skill": event.skill}}
            blocks.append(block)
        records.append({**record, "message": {**msg, "content": blocks}})
    return records


def plan(session: Session, supplied: tuple[str, Body] | None, sliced: bool) -> list[Job]:
    """Group the same declaration within one session. Reads remain diagnostic only."""
    events = _analyze_session(session)
    active = {e.call_id: e for e in events if e.form == "a" and e.load_status == "completed"
              and e.skill and e.call_id and e.reason in ("", "missing_output")}
    records = _audit_records(session, events, active) if active else []
    scope = "skill" if sliced else "session"
    spans = {}
    if sliced:
        target = supplied[0] if supplied else None
        spans = {s[0]["_sift_slice_anchor_id"]: s for s in slice_records(records, target, "skill")}
    else:
        whole_has_execution = skill_span_has_execution(records)

    jobs = {}
    skipped = []
    versions = defaultdict(set)
    for event in active.values():
        versions[event.message_index, event.skill].add((event.body.body_hash, event.body.file_hash))
    for event in events:
        if supplied and event.skill != supplied[0]:
            continue
        body = supplied[1] if supplied else event.body
        segment = spans.get(event.call_id) if sliced else records
        reason = ""
        if active.get(event.call_id) is not event:
            reason = event.reason or "no_anchor"
        elif not supplied and len(versions[event.message_index, event.skill]) > 1:
            reason = "body_conflict"
        elif body.status != "complete":
            reason = "body_" + body.status
        elif not segment:
            reason = "no_anchor"
        elif not (skill_span_has_execution(segment) if sliced else whole_has_execution):
            reason = "no_execution_evidence"
        if reason:
            skipped.append(Job(event.skill, body, scope, [event], reason=reason))
            continue
        key = event.skill, body.body_hash, body.file_hash
        job = jobs.setdefault(key, Job(event.skill, body, scope))
        job.calls.append(event)
        if sliced or not job.segments:
            info = session.opencode_info
            if info is not None and sliced:
                info = {**info, "_sift_skill_slice": opencode_skill_anchor(segment, event.skill)}
            job.segments.append(RecordTranscript(f"segment-{len(job.segments) + 1}.jsonl", segment, info))
    if not jobs and not skipped:
        name, body = supplied or ("", Body("missing"))
        skipped.append(Job(name, body, scope, reason="no_anchor"))
    return [*jobs.values(), *skipped]
