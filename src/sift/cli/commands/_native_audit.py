"""Native directory output is separate from the workflow bundle protocol."""

from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import asdict
from hashlib import sha256

from sift.audit._native_run import Job, plan
from sift.audit._sessions import _discover, _iter_sessions
from sift.audit._skill_body import BODY_VERSION, UNIT_VERSION
from sift.errors import ExecutionError, InputError, SiftError


def _stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    wal = path.with_name(path.name + "-wal")
    try:
        log = wal.stat()
    except FileNotFoundError:
        return stat.st_ino, stat.st_size, stat.st_mtime_ns
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, log.st_ino, log.st_size, log.st_mtime_ns


def _digest(records):
    digest = sha256()
    for record in records:
        digest.update(json.dumps(record, sort_keys=True, ensure_ascii=False).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def _result(job: Job, base, supplied):
    return {
        **base, "job_id": job.identity(base["session_id"], base["transcript_hash"]),
        "skill": job.name, "scope": job.scope,
        "declaration_source": "supplied" if supplied else "historical",
        "body_hash": job.body.body_hash, "body_status": job.body.status,
        "calls": [{"invocation_id": c.invocation_id, "call_id": c.call_id, "form": c.form,
                   "message_id": c.message_id, "message_index": c.message_index, "part_index": c.part_index,
                   "path": c.path, "load_status": c.load_status, "observed_body_hash": c.body.body_hash}
                  for c in job.calls],
    }


def _execute(job, row, out, audit, write):
    target = out / row["job_id"]
    outputs = ("audit-report.json", "audit-report.html")
    if target.is_symlink() or any((target / name).is_symlink() for name in outputs):
        raise InputError("invalid job directory")
    report = audit(job, target)
    usage = report.token_usage
    row["model_calls"] = usage.get("calls", 0) + (report.suggestions.calls if report.suggestions else 0)
    row["total_cost_usd"] = usage.get("total_cost_usd") or 0
    if len(report.transcripts) != len(job.segments):
        row.update(status="failed", reason="incomplete_audit")
        return
    for index, call in enumerate(row["calls"]):
        call["transcript"] = report.transcripts[index if job.scope == "skill" else 0]
    report.run = {
        **row, "file_hash": job.body.file_hash, "body_version": BODY_VERSION, "unit_version": UNIT_VERSION,
        "declaration_units": [asdict(unit) for unit in job.body.units()],
    }
    report_path, _ = write(report, target)
    row.update(report=report_path.relative_to(out).as_posix(),
               report_sha256=sha256(report_path.read_bytes()).hexdigest())
    if report.findings and all(f.verdict == "UNRESOLVED" for f in report.findings):
        row.update(status="failed", reason="judge_unavailable")
    else:
        row.update(status="completed")


def run_directory(root, out, supplied, sliced, audit, write):
    root, out = root.resolve(), out.resolve()
    if root == out:
        raise InputError("输出目录不能与输入目录相同")
    paths = [p for p in _discover(root) if not (out.is_relative_to(root) and p.is_relative_to(out))]
    stamps = {p: _stamp(p) for p in paths}
    out.mkdir(parents=True, exist_ok=True)
    summary_path = out / "run-summary.json"
    results = out / "results.jsonl"
    if summary_path.is_symlink() or results.is_symlink():
        raise InputError("输出文件不能是符号链接")
    counts = Counter()
    failures = 0
    stopped = ""
    summary = {"schema_version": "2.0", "source_files": len(paths), "sessions": 0,
               "roots": 0, "children": 0, "duplicate_copies": 0, "conflicts": 0,
               "input_errors": 0, "model_calls": 0, "total_cost_usd": 0.0}

    def emit(row):
        counts[row["status"]] += 1
        summary["model_calls"] += row.get("model_calls", 0)
        summary["total_cost_usd"] += row.get("total_cost_usd", 0)
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        stream.flush()

    # Never leave a previous run's success summary next to a new partial journal.
    summary_path.unlink(missing_ok=True)
    with results.open("w", encoding="utf-8") as stream:
        for session in _iter_sessions(root, paths=paths):
            base = {"schema_version": "2.0", "session_id": session.session_id,
                    "sources": [p.relative_to(root).as_posix() for p in session.sources],
                    "parent_id": session.parent_id, "root_id": session.root_id,
                    "lineage_error": session.lineage_error}
            try:
                if session.error:
                    raise ValueError(session.error)
                summary["sessions"] += 1
                summary["children" if session.parent_id else "roots"] += 1
                summary["duplicate_copies"] += len(session.sources) - 1
                base["transcript_hash"] = _digest(session.records)
                jobs = plan(session, supplied, sliced)
            except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
                summary["input_errors"] += 1
                summary["conflicts"] += int(session.error.startswith("conflicting"))
                emit({**base, "status": "failed", "reason": session.error or "invalid_session"})
                continue
            for job in jobs:
                row = _result(job, base, supplied)
                if job.reason:
                    emit({**row, "status": "skipped", "reason": job.reason})
                    continue
                if stopped:
                    emit({**row, "status": "pending", "reason": stopped})
                    continue
                started = time.monotonic()
                try:
                    if any(stamps.get(p) is None or stamps[p] != _stamp(p) for p in session.sources):
                        row.update(status="failed", reason="source_changed")
                    else:
                        _execute(job, row, out, audit, write)
                except KeyboardInterrupt:
                    stopped = "cancelled"
                    row.update(status="failed", reason=stopped)
                except (ExecutionError, TimeoutError, ConnectionError):
                    row.update(status="failed", reason="judge_unavailable")
                except (SiftError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
                    row.update(status="failed", reason=type(exc).__name__)
                row["duration_seconds"] = round(time.monotonic() - started, 3)
                failures = failures + 1 if row.get("reason") == "judge_unavailable" else 0
                if failures >= 3:
                    stopped = "judge_unavailable"
                emit(row)
    for state in ("completed", "skipped", "failed", "pending"):
        summary[state] = counts[state]
    summary["session_copies"] = summary["sessions"] + summary["duplicate_copies"]
    summary["candidate_jobs"] = counts["completed"] + counts["pending"] + counts["failed"] - summary["input_errors"]
    if counts["failed"]:
        summary["status"] = stopped or "partial"
    elif counts["completed"]:
        summary["status"] = "completed"
    else:
        summary["status"] = "no_candidates" if paths else "empty"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary
