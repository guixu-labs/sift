"""Exercise native runs through the public CLI with a deterministic offline judge."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from jsonschema import Draft7Validator
from typer.testing import CliRunner

from sift.cli import app
from sift.errors import ExecutionError
from sift.evals.opencode import RecordTranscript
from sift.models.audit_models import AuditReport


SCHEMA = Draft7Validator(json.loads((Path(__file__).parents[2] / "docs/native-run.schema.json").read_text()))


def call(cid, name="docs", body="read first", status="completed"):
    return {"type": "tool", "tool": "skill", "callID": cid, "state": {
        "input": {"name": name}, "status": status,
        "output": f'<skill_content name="{name}">{body}</skill_content>' if body else ""}}


def action(cid="cmd"):
    return {"type": "tool", "tool": "bash", "callID": cid,
            "state": {"input": {"command": "pwd"}, "status": "completed", "output": "/tmp"}}


def export(root, sid, *groups):
    messages = [{"info": {"id": str(i), "role": "assistant"}, "parts": list(parts)}
                for i, parts in enumerate(groups)]
    p = root / (sid + ".json")
    p.write_text(json.dumps({"info": {"id": sid}, "messages": messages}))
    return p


def database(path, sid, parent=None):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE session(id TEXT PRIMARY KEY, parent_id TEXT, time_created INT);
            CREATE TABLE message(id TEXT, session_id TEXT, time_created INT, data TEXT);
            CREATE TABLE part(id TEXT, session_id TEXT, message_id TEXT, time_created INT, data TEXT);
        """)
        db.execute("INSERT INTO session VALUES(?,?,1)", (sid, parent))
        db.execute("INSERT INTO message VALUES('0',?,2,?)", (sid, '{"role":"assistant"}'))
        for i, part in enumerate([call("c"), action()]):
            db.execute("INSERT INTO part VALUES(?,?, '0',?,?)", (str(i), sid, i, json.dumps(part)))


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "sessions"
    folder.mkdir()
    return folder


@pytest.fixture
def skill(tmp_path):
    path = tmp_path / "SKILL.md"
    path.write_text("---\nname: docs\ndescription: test\n---\n\nprovided")
    return path


@pytest.fixture
def audits(monkeypatch):
    calls = []

    def fake(self, skill_name, skill_body, transcripts, options):
        data = [json.dumps(p.records) if isinstance(p, RecordTranscript) else p.read_text() for p in transcripts]
        calls.append((skill_name, skill_body, data))
        return AuditReport(skill_name=skill_name, skill_body=skill_body, transcripts=[p.name for p in transcripts],
                           findings=[], summary={"total": 0, "pass": 0, "fail": 0, "na": 0},
                           token_usage={"calls": 2, "total_cost_usd": 0.125})

    monkeypatch.setattr("sift.cli.commands.audit.TranscriptAuditor.audit", fake)
    return calls


def run(root, *args, code=0):
    out = root.parent / "out"
    result = CliRunner().invoke(app, ["audit", *map(str, args), "--run", str(root), "-o", str(out)])
    assert result.exit_code == code, (result.output, result.exception)
    summary = json.loads((out / "run-summary.json").read_text())
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines()]
    SCHEMA.validate(summary)
    for row in rows:
        SCHEMA.validate(row)
        if row["status"] == "completed":
            path = out / row["report"]
            assert sha256(path.read_bytes()).hexdigest() == row["report_sha256"]
            report = json.loads(path.read_text())
            SCHEMA.validate(report)
            assert report["run"]["calls"] == row["calls"]
    return summary, rows


def test_multi_db_dedup_lineage_and_costs(root, audits):
    database(root / "a.db", "ses_a")
    nested = root / "nested"
    nested.mkdir()
    database(nested / "b.db", "ses_b", "ses_a")
    export(root, "ses_a", [call("c"), action()])
    (root / "ignored.zip").write_bytes(b"x")
    summary, rows = run(root)
    assert summary["completed"] == len(audits) == 2
    assert summary["model_calls"] == 4 and summary["total_cost_usd"] == 0.25
    assert summary["duplicate_copies"] == summary["roots"] == summary["children"] == 1
    assert {r["root_id"] for r in rows} == {"ses_a"}
    assert len({r["job_id"] for r in rows}) == 2
    assert all(r["scope"] == "skill" and r["declaration_source"] == "historical" for r in rows)


def test_versions_and_same_message(root, audits):
    export(root, "ses_a", [call("a"), call("b", "other")], [action("one")],
           [call("bad", status="error")], [action("still_one")],
           [call("c", body="new")], [action("two")], [call("d")], [action("three")])
    summary, rows = run(root)
    assert summary["completed"] == 3 and summary["skipped"] == 1
    old = next(x for n, body, x in audits if n == "docs" and body == "read first")
    assert len(old) == 2 and "still_one" in old[0] and "three" in old[1]
    assert "two" not in "".join(old) and '"bad"' not in old[0]
    assert [c["call_id"] for c in rows[0]["calls"]] == ["a", "d"]
    assert rows[-1]["reason"] == "error"


def test_parallel_calls_rebuild_with_their_own_opencode_anchor(root):
    from sift.audit._native_run import plan
    from sift.audit._sessions import _iter_sessions
    from sift.audit.rebuild import rebuild

    export(root, "ses_a", [action("before")], [call("a"), call("b", "other")], [action("after")])
    session, = _iter_sessions(root)
    jobs = plan(session, None, sliced=True)
    assert [job.name for job in jobs] == ["docs", "other"]
    for job in jobs:
        segment, = job.segments
        _, _, digest = rebuild(segment, locate_turns=True)
        assert digest.skill_used == job.name
        assert digest.evidence_metadata["opencode_skill_slice"] == {
            "name": job.name, "call_id": job.calls[0].call_id, "message_indices": [1, 2], "has_execution": True,
        }
        assert digest.tool_trace[-1].turn == 5


def test_missing_body_execution_and_unverified_reads(root, audits):
    export(root, "ses_a", [call("a", body="")], [action()], [call("last")])
    read = action()
    read["state"]["input"]["command"] = "cat /skills/docs/SKILL.md"
    export(root, "ses_b", [read])
    summary, rows = run(root)
    assert not audits and summary["status"] == "no_candidates"
    assert {r["reason"] for r in rows} == {"body_missing", "no_execution_evidence", "read_intent_unconfirmed"}


def test_supplied_declaration_and_scope(root, skill, audits):
    export(root, "ses_a", [action("before")], [call("a", body="")], [action()])
    export(root, "ses_b", [call("b", "other")], [action()])
    _, rows = run(root, skill)
    assert len(audits) == 1 and audits[0][1] == "provided" and "before" in audits[0][2][0]
    assert rows[0]["declaration_source"] == "supplied"
    run(root, skill, "--kind", "skill")
    assert len(audits) == 2 and "before" not in audits[1][2][0]


@pytest.mark.parametrize("marker", ["workflow.json", "workflow.schema.json"])
def test_partial_bundle_never_falls_back(root, audits, skill, marker):
    export(root, "ses_a", [call("a"), action()])
    (root / marker).write_text("{}")
    for args in ([], [str(skill)]):
        result = CliRunner().invoke(app, ["audit", *args, "--run", str(root)])
        assert result.exit_code == 2
    assert not audits


def test_conflicting_copies_and_bad_db_do_not_block_good_jobs(root, audits):
    database(root / "a.db", "ses_a")
    export(root, "ses_a", [call("c", body="different")])
    (root / "bad.db").write_bytes(b"bad")
    export(root, "ses_b", [call("b"), action()])
    summary, rows = run(root, code=1)
    assert summary["conflicts"] == 1 and summary["input_errors"] == 2
    assert len(audits) == 1 and len(rows) == 3


def test_empty_and_interrupted_runs(root, monkeypatch):
    assert run(root)[0]["status"] == "empty"
    for i in range(5):
        export(root, f"ses_{i}", [call("a"), action()])

    def fail(*args, **kwargs):
        raise ExecutionError("private model error")

    monkeypatch.setattr("sift.cli.commands.audit.TranscriptAuditor.audit", fail)
    summary, rows = run(root, code=1)
    assert summary["failed"] == 3 and summary["pending"] == 2
    assert "private" not in str(rows)


def test_change_before_second_dispatch(root, audits, monkeypatch):
    source = export(root, "ses_a", [call("a"), call("b", "other"), action()])
    from sift.cli.commands import audit
    original = audit._execute_audit

    def mutate(*args):
        source.write_text("{}")
        return original(*args)

    monkeypatch.setattr(audit, "_execute_audit", mutate)
    _, rows = run(root, code=1)
    assert len(audits) == 1 and rows[-1]["reason"] == "source_changed"


def test_legacy_markers_without_results_still_slice_once(skill, tmp_path, audits):
    marker = {"name": "skill", "input": {"skill": "docs"}}
    args = ["audit", str(skill), "--kind", "skill", "--turn-refs", "-o", str(tmp_path / "out")]
    for i, tool in enumerate([None, {"name": "read", "input": {"filePath": "/x/docs/SKILL.md"}},
                              {"name": "bash", "input": {"command": "cat /x/docs/SKILL.md"}}]):
        path = tmp_path / f"legacy{i}.json"
        path.write_text(json.dumps({"format": "sift-records", "records": [
            {"role": "assistant", "tool_calls": [marker, tool] if tool else [marker]}]}))
        args.extend(["--transcript", str(path)])
    path = tmp_path / "command.json"
    path.write_text(json.dumps({"format": "sift-records", "records": [
        {"role": "user", "text": "/docs", "tool_calls": [marker]},
        {"role": "system", "text": "Base directory for this skill: /x/docs\nprovided"}]}))
    result = CliRunner().invoke(app, [*args, "--transcript", str(path)])
    assert result.exit_code == 0, result.output
    assert len(audits) == 1 and len(audits[0][2]) == 4
    assert (tmp_path / "out/audit-report.json").is_file()
    assert not (tmp_path / "out/results.jsonl").exists()


def test_only_native_directories_allow_omitted_declaration(root, skill, audits):
    for args in (["--transcript", str(skill)], ["--db", str(skill)], ["--run", str(root), "--session", "ses"],
                 ["--run", str(root), "--kind", "agent"]):
        assert CliRunner().invoke(app, ["audit", *args]).exit_code == 2
    assert not audits


def test_ambiguous_versions_and_same_named_agent(root, audits):
    export(root, "ses_a", [call("a"), call("b", body="other"), action()])
    other = export(root, "ses_b", [action()])
    data = json.loads(other.read_text())
    data["messages"][0]["info"]["agent"] = "docs"
    other.write_text(json.dumps(data))
    _, rows = run(root)
    assert sorted(r["reason"] for r in rows) == ["body_conflict", "body_conflict", "no_anchor"]
    assert not audits


def test_native_v2_lake_and_cancel(root, audits, monkeypatch):
    (root / "ses_v2.json").write_text(json.dumps({"info": {"id": "ses_v2"}, "messages": [
        {"id": "m", "type": "assistant", "content": [
            {"type": "tool", "id": "v", "name": "skill", "state": {
                "status": "completed", "input": {"name": "docs"},
                "content": [{"type": "text", "text": call("v")["state"]["output"]}]}},
            {"type": "tool", "id": "a", "name": "bash", "state": action()["state"]}]}]}))
    lake = [{"role": "assistant", "content": [
        {"type": "tool_use", "id": "a", "name": "Skill", "input": {"skill": "docs"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a",
          "content": json.dumps([{"type": "text", "text": call("a")["state"]["output"]}])}]},
        {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash", "id": "b",
                                            "input": {"command": "pwd"}}]}]
    (root / "lake.jsonl").write_text("\n".join(json.dumps({"sessionId": "lake", "message": m}) for m in lake))
    assert run(root)[0]["completed"] == 2
    assert {body for _, body, _ in audits} == {"read first"}

    def cancel(*args, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr("sift.cli.commands.audit.TranscriptAuditor.audit", cancel)
    summary, rows = run(root, code=130)
    assert summary["status"] == "cancelled" and rows[1]["status"] == "pending"


def test_directory_and_single_db_same_declaration(tmp_path, root, skill, monkeypatch):
    """Run the real auditor and report writers, replacing only the judge and external DB export."""
    database(root / "input.db", "ses_x")
    skill.write_text("---\nname: docs\ndescription: test\n---\n- 禁止删除文件。\n- 必须检查输入。")
    raw = export(tmp_path, "ses_x", [call("c"), action()]).read_text()
    monkeypatch.setattr("sift.cli.commands.audit.list_sessions", lambda db: [{"id": "ses_x"}])
    monkeypatch.setattr("sift.cli.commands.audit.export_session", lambda db, sid: raw)
    answers = [{"index": i, "applicable": True, "violated": False, "verdict": "pass", "evidence": "ok"}
               for i in range(12)]
    monkeypatch.setattr("sift.audit.auditor.call_claude", lambda *a, **kw: json.dumps(answers))
    args = ["--no-refine-instructions", "--no-headline", "--turn-refs", "--kind", "skill"]
    single = tmp_path / "single"
    result = CliRunner().invoke(app, ["audit", str(skill), "--db", str(root / "input.db"),
                                     "--session", "ses_x", *args, "-o", str(single)])
    assert result.exit_code == 0, result.output
    expected = json.loads((single / "audit-report.json").read_text())
    _, rows = run(root, skill, *args)
    actual = json.loads((tmp_path / "out" / rows[0]["report"]).read_text())
    assert actual["findings"] and actual["text_coverage"]["units"]
    assert actual["transcript_sources"] == expected["transcript_sources"] == ["opencode"]
    for key in ("text_coverage", "summary", "skill_body"):
        assert actual[key] == expected[key]
    assert actual["run"]["declaration_units"][0]["start_line"] == 5

    unit = actual["text_coverage"]["units"][0]
    del unit["evidence_status"]
    assert not SCHEMA.is_valid(actual)
    unit.update(state="covered", evidence_status="conservative")
    assert not SCHEMA.is_valid(actual)


def test_all_skills_preserve_scope_order_after_late_agent_records():
    from sift.audit.slice import slice_records

    def record(scope, block):
        return {"parent_tool_use_id": scope, "message": {"content": [block]}}

    def skill(scope, tid):
        return record(scope, {"type": "tool_use", "name": "Skill", "input": {"skill": "docs"}, "id": tid})

    records = [
        record(None, {"type": "tool_use", "name": "Agent", "id": "sub"}),
        skill("sub", "first"),
        skill("other", "second"),
        record(None, {"type": "tool_result", "tool_use_id": "sub"}),
        skill("sub", "late"),
    ]
    for target in ("docs", None):
        spans = slice_records(records, target, "skill")
        assert [span[0]["_sift_slice_anchor_id"] for span in spans] == ["first", "late", "second"]
