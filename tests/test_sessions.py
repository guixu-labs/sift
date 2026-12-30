"""Offline fixtures shared by the single-session and directory readers."""

import json
import sqlite3
from contextlib import closing

import pytest

from sift.audit.slice import slice_opencode_by_skill
from sift.audit._sessions import _analyze_session, _iter_sessions, _native


def skill(status="completed", tid="c", name="ns:docs"):
    return {"type": "tool", "tool": "skill", "callID": tid, "state": {
        "status": status, "input": {"name": name}, "output": "instructions",
    }}


def export(sid="ses_a", *parts):
    return {"info": {"id": sid}, "messages": [
        {"info": {"id": "m", "role": "assistant"}, "parts": list(parts) or [skill()]},
    ]}


def write(path, data):
    path.write_text(json.dumps(data))
    return path


def create(path, *sessions):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE session(id TEXT PRIMARY KEY, parent_id TEXT, time_created INT);
            CREATE TABLE message(id TEXT, session_id TEXT, time_created INT, data TEXT);
            CREATE TABLE part(id TEXT, session_id TEXT, message_id TEXT, time_created INT, data TEXT);
        """)
        for sid, parent in sessions:
            db.execute("INSERT INTO session VALUES(?,?,1)", (sid, parent))
            db.execute("INSERT INTO message VALUES('m',?,2,?)", (sid, '{"role":"assistant"}'))
            db.execute("INSERT INTO part VALUES('p',?,'m',3,?)", (sid, json.dumps(skill())))
    return path


def test_attempts_match_skill_slices(tmp_path):
    raw = export("ses_a", {"type": "reasoning"}, skill(), skill("error", "bad"),
                 skill("running", "pending"), skill(tid=None), skill(name="", tid="empty"))
    path = write(tmp_path / "ses_a.json", raw)
    events = _analyze_session(_native(raw, ()))
    assert events == _analyze_session(_native(raw, ()))
    assert raw["messages"][0]["parts"][4]["callID"] is None
    assert [e.reason for e in events] == ["", "error", "running", "", "missing_name"]
    assert [e.part_index for e in events] == [1, 2, 3, 4, 5]
    assert all(e.message_id == "m" and e.message_index == 0 for e in events)
    assert len({e.invocation_id for e in events}) == 5
    anchors = [s["info"]["_sift_skill_slice"] for s in slice_opencode_by_skill(path, "docs")]
    assert [a["call_id"] for a in anchors] == [e.call_id for e in events if not e.reason]
    assert [e.invocation_id for e in events] == [e.invocation_id for e in _analyze_session(next(_iter_sessions(path)))]


def test_v2_and_structured(tmp_path):
    raw = {"info": {"id": "s"}, "messages": [{"id": "m", "type": "assistant", "content": [
        {"type": "tool", "name": "skill", "id": "t", "state": {
            "input": {"name": "docs"}, "status": "completed", "content": [{"type": "text", "text": "body"}]}}
    ]}]}
    event, = _analyze_session(_native(raw, ()))
    assert (event.skill, event.call_id, event.output) == ("docs", "t", "body")
    record = {"format": "sift-records", "records": [{"tool_calls": [
        {"name": "skill", "input": {"name": "docs"}, "result": "body"},
        {"name": "Skill", "input": {"skill": "other"}},
    ]}]}
    events = _analyze_session(next(_iter_sessions(write(tmp_path / "input.json", record))))
    assert [(e.skill, e.load_status) for e in events] == [("docs", "completed"), ("other", "unknown")]


def test_jsonl_result_pairing_and_text_only(tmp_path):
    path = tmp_path / "s.jsonl"
    call = {"type": "tool_use", "id": "x", "name": "Skill", "input": {"skill": "docs"}}
    result = {"type": "tool_result", "tool_use_id": "x", "is_error": True, "content": "failed"}
    rows = [{"sessionId": "s", "message": {"role": role, "content": blocks}}
            for role, blocks in [("assistant", [call]), ("user", [result])]]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    event, = _analyze_session(next(_iter_sessions(path)))
    assert event.load_status == "error" and event.output == "failed"
    write(path, {"sessionId": "s", "message": {"role": "user", "content": "docs"}})
    session, = _iter_sessions(tmp_path)
    assert session.records and not _analyze_session(session)
    path.write_text("{")
    bad, = _iter_sessions(path)
    assert bad.error


def test_directory_equivalence_order_and_lineage(tmp_path):
    create(tmp_path / "empty.db")
    create(tmp_path / "first.db", ("b", "a"), ("a", None), ("c", "missing"))
    nested = tmp_path / "nested"
    nested.mkdir()
    create(nested / "second.sqlite", ("d", None))
    (tmp_path / ".extracted").mkdir()
    (tmp_path / ".extracted" / "ignore.db").touch()
    (tmp_path / "ignore.db.tar.gz").touch()
    sessions = list(_iter_sessions(tmp_path))
    assert [s.session_id for s in sessions] == list("abcd")
    assert [s.root_id for s in sessions] == ["a", "a", None, "d"]
    assert sessions[2].lineage_error == "missing_parent"
    ids = [_analyze_session(s)[0].invocation_id for s in sessions]
    assert ids == [_analyze_session(s)[0].invocation_id for p in
                   [tmp_path / "first.db", nested / "second.sqlite"] for s in _iter_sessions(p)]
    assert len(set(ids)) == 4


def test_equivalent_and_conflicting_copies(tmp_path):
    path = create(tmp_path / "test.db", ("ses_a", None))
    native = tmp_path / "native"
    native.mkdir()
    write(native / "index.json", {"sessions": [{"id": "ses_a"}]})
    copy = write(native / "ses_a.json", export())
    session, = _iter_sessions(tmp_path)
    assert set(session.sources) == {path, copy}
    assert _analyze_session(session)[0].invocation_id == _analyze_session(next(_iter_sessions(copy)))[0].invocation_id
    write(copy, export("ses_a", skill(name="other")))
    conflict, = _iter_sessions(tmp_path)
    assert conflict.error == "conflicting copies"
    with pytest.raises(ValueError, match="conflicting copies"):
        _analyze_session(conflict)


def test_schema_and_damaged_part_do_not_hide_other_sessions(tmp_path):
    path = create(tmp_path / "a.db", ("s", None), ("t", None))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE part SET data='{' WHERE session_id='s'")
    with closing(sqlite3.connect(tmp_path / "b.db")) as db:
        db.execute("CREATE TABLE session(id)")
    items = list(_iter_sessions(tmp_path))
    assert sorted(s.error for s in items) == ["", "invalid part p", "unsupported schema: session"]
    assert [s.session_id for s in items if not s.error] == ["t"]


def test_live_wal_is_consistent_and_close_releases_reader(tmp_path):
    path = create(tmp_path / "wal.db", ("a", None), ("b", None))
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE part SET data=? WHERE session_id='b'", (json.dumps(skill(name="new")),))
        writer.commit()
        with closing(_iter_sessions(path)) as stream:
            assert next(stream).session_id == "a"
            writer.execute("DELETE FROM part")
            writer.commit()
            assert _analyze_session(next(stream))[0].skill == "new"
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    before = list(tmp_path.iterdir())
    assert not any(_analyze_session(s) for s in _iter_sessions(path))
    assert list(tmp_path.iterdir()) == before


def test_early_close_and_replay(tmp_path, monkeypatch):
    from sift.audit._session_db import Database

    path = create(tmp_path / "t.db", ("a", None), ("b", None))
    read = Database.read
    seen = []

    def trace(self, ref):
        seen.append(ref.sid)
        return read(self, ref)

    monkeypatch.setattr(Database, "read", trace)
    with closing(_iter_sessions(path)) as stream:
        first = next(stream)
    assert seen == ["a"]
    assert list(_iter_sessions(path))[0] == first
    assert seen == ["a", "a", "b"]


def test_complete_read_keeps_tool_results_failures_and_diagnostics(tmp_path):
    path = create(tmp_path / "run.db", ("a", None), ("b", None), ("c", None))
    with closing(sqlite3.connect(path)) as db, db:
        tool = {"type": "tool", "tool": "read", "state": {"output": "original"}}
        db.execute("INSERT INTO part VALUES('before','a','m',1,?)", (json.dumps(tool),))
        db.execute("UPDATE part SET data=? WHERE session_id='b'", (json.dumps(skill("error")),))
        db.execute("UPDATE part SET data='invalid' WHERE session_id='c'")
    first, failed, broken = _iter_sessions(path)
    assert _analyze_session(first)[0].part_index == 1
    assert first.records[1]["message"]["content"][0]["content"] == "original"
    assert _analyze_session(failed)[0].load_status == "error"
    assert broken.error == "invalid part p"


def test_native_manifest_and_parent_cycle(tmp_path):
    native = tmp_path / "native"
    native.mkdir()
    write(native / "index.json", [{"id": "ses_a", "parentID": "ses_b"}, {"id": "ses_b"},
                                   {"id": "ses_missing"}])
    write(native / "ses_a.json", export())
    write(native / "ses_b.json", export("ses_b"))
    sessions = {s.session_id: s for s in _iter_sessions(tmp_path)}
    assert sessions["ses_missing"].error == "missing_export"
    assert sessions["ses_a"].root_id == "ses_b"
    assert sessions["ses_a"].parent_id == "ses_b"
    cycle = create(tmp_path / "cycle.db", ("a", "b"), ("b", "a"))
    assert all(s.lineage_error == "parent_cycle" for s in _iter_sessions(cycle))


def test_duplicate_call_ids_and_structured_error(tmp_path):
    events = _analyze_session(_native(export("ses_x", skill(), skill()), ()))
    assert all(e.reason == "ambiguous_call_id" and e.output is None for e in events)
    record = {"format": "sift-records", "records": [{"tool_calls": [
        {"name": "skill", "id": "original", "input": {"name": "docs"}, "result": "body", "is_error": True}
    ]}]}
    event, = _analyze_session(next(_iter_sessions(write(tmp_path / "input.json", record))))
    assert (event.call_id, event.load_status) == ("original", "error")


def test_corrupt_header_and_invalid_json_are_diagnostics(tmp_path):
    (tmp_path / "bad.db").write_bytes(b"SQLite format 3\0")
    (tmp_path / "ses_bad.json").write_text("{")
    create(tmp_path / "ok.db", ("s", None))
    items = list(_iter_sessions(tmp_path))
    assert sorted(s.error for s in items) == ["", "JSONDecodeError", "invalid SQLite header"]


def test_missing_status_and_no_id_do_not_imply_success():
    first = export("a", skill(None))
    second = export("a", skill("completed"))
    for data in (first, second):
        del data["info"]["id"]
    event, = _analyze_session(_native(first, ()))
    assert event.load_status == "unknown"
    assert event.invocation_id != _analyze_session(_native(second, ()))[0].invocation_id


def add_v2(path, *rows):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE session_v2(id TEXT PRIMARY KEY, parent_id TEXT, time_created INT);
            CREATE TABLE session_message(id TEXT, session_id TEXT, type TEXT, seq INT, time_created INT, data TEXT);
        """)
        for sid, parent, timestamp in rows:
            db.execute("INSERT INTO session_v2 VALUES(?,?,1)", (sid, parent))
            if timestamp is not None:
                tool = {"type": "tool", "id": "v2", "name": "skill", "state": {
                    "status": "completed", "input": {"name": "new"},
                    "content": [{"type": "text", "text": "body"}],
                }}
                db.execute("INSERT INTO session_message VALUES('m',?,'assistant',2,?,?)",
                           (sid, timestamp, json.dumps({"content": [tool]})))


def test_mixed_database_selects_per_session_by_latest_message(tmp_path):
    path = create(tmp_path / "mixed.db", ("old", None), ("tie", None), ("new", None),
                  ("legacy", None), ("empty", None))
    add_v2(path, ("old", None, 1), ("tie", None, 2), ("new", "tie", 3),
           ("only", "new", 1), ("empty", None, None))
    sessions = list(_iter_sessions(path))
    assert [s.session_id for s in sessions] == ["empty", "legacy", "new", "old", "only", "tie"]
    assert [_analyze_session(s)[0].call_id for s in sessions] == ["c", "c", "v2", "c", "v2", "c"]
    assert sessions[4].root_id == "tie"


def test_v2_sequence_controls_and_embedded_skill_text(tmp_path):
    path = tmp_path / "v2.db"
    add_v2(path, ("a", None, 10), ("b", "a", None))
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT INTO session_message VALUES(?,'a',?,?,?,?)", [
            ("idle", "idle", 0, 0, "{"),
            ("u", "user", 1, 20, '{"text":"run"}'),
            ("s", "skill", 3, 21, '{"text":"body"}'),
            ("sys", "system", 4, 22, '{"text":"context"}'),
            ("summary", "compaction", 5, 23, '{"summary":"summary"}'),
            ("auto", "synthetic", 6, 24, '{"text":"auto"}'),
        ])
    first, child = _iter_sessions(path)
    assert child.root_id == "a" and child.records == []
    event, = _analyze_session(first)
    assert (event.message_index, event.message_id, event.output) == (1, "m", "body")
    assert [r["message"]["id"] for r in first.records if "id" in r["message"]] == [
        "u", "m", "s", "sys", "summary", "auto",
    ]


def test_corrupt_newer_copy_never_falls_back_to_stale_data(tmp_path):
    path = create(tmp_path / "mixed.db", ("a", None))
    add_v2(path, ("a", None, 4), ("b", None, 1))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE session_message SET data='{' WHERE session_id='a'")
    bad, good = _iter_sessions(path)
    assert bad.error == "invalid message m" and not bad.records
    assert _analyze_session(good)[0].skill == "new"


@pytest.mark.parametrize("key", ["name", "skill", "skill_name", "id"])
def test_v2_skill_name_is_separate_from_call_id(tmp_path, key):
    tool = {"type": "tool", "id": "call_1", "name": "skill", "state": {
        "status": "completed", "input": {key: "docs"}, "content": [{"type": "text", "text": "body"}],
    }}
    raw = {"info": {"id": "s"}, "messages": [{"id": "m", "type": "assistant", "content": [tool]}]}
    event, = _analyze_session(_native(raw, ()))
    assert (event.skill, event.call_id, event.load_status) == ("docs", "call_1", "completed")
    segment, = slice_opencode_by_skill(write(tmp_path / "session.json", raw), "docs")
    assert segment["info"]["_sift_skill_slice"]["call_id"] == "call_1"
    tool["state"]["input"] = {}
    assert _analyze_session(_native(raw, ()))[0].reason == "missing_name"


def test_native_exports_normalize_once_and_keep_text_only_sessions(tmp_path, monkeypatch):
    from sift.audit import _sessions

    write(tmp_path / "ses_a.json", export())
    write(tmp_path / "ses_b.jsonl", {
        "info": {"id": "m", "sessionID": "ses_b", "role": "user"},
        "parts": [{"type": "text", "text": "hello"}],
    })
    seen = []
    normalize = _sessions.normalize_opencode_session

    def trace(data, **options):
        seen.append(data["info"]["id"])
        return normalize(data, **options)

    monkeypatch.setattr(_sessions, "normalize_opencode_session", trace)
    first, second = _iter_sessions(tmp_path)
    assert seen == ["ses_a", "ses_b"]
    assert _analyze_session(first)[0].skill == "docs"
    assert second.records and not _analyze_session(second)


def test_v2_export_copy_uses_database_sequence_before_normalization(tmp_path):
    db_path = tmp_path / "z.db"  # export is discovered before the database
    add_v2(db_path, ("ses_pair", None, 10))
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("INSERT INTO session_message VALUES('u','ses_pair','user',1,20,?)", ('{"text":"run"}',))
        payload = json.loads(db.execute("SELECT data FROM session_message WHERE id='m'").fetchone()[0])
        payload["agent"] = "build"
        del payload["content"][0]["id"]  # fallback call ID depends on the message index
        db.execute("UPDATE session_message SET data=? WHERE id='m'", (json.dumps(payload),))
    original, = _iter_sessions(db_path)
    raw = {"info": {"id": "ses_pair"}, "messages": [
        {**payload, "id": "m", "type": "assistant", "time": {"created": 10}},
        {"id": "u", "type": "user", "text": "run", "time": {"created": 20}},
    ]}
    path = write(tmp_path / "ses_pair.json", raw)
    merged, = _iter_sessions(tmp_path)
    assert not merged.error and set(merged.sources) == {path, db_path}
    assert merged.records == original.records
    assert _analyze_session(merged)[0].message_index == 1
    raw["messages"][1]["text"] = "different"
    write(path, raw)
    conflict, = _iter_sessions(tmp_path)
    assert conflict.error == "conflicting copies"


def test_v2_budget_counts_evidence_not_diff_metadata(tmp_path, monkeypatch):
    from sift.audit import _session_db

    path = tmp_path / "large.db"
    add_v2(path, ("s", None, 1))
    with closing(sqlite3.connect(path)) as db, db:
        try:
            db.execute("SELECT json_valid('{}')")
        except sqlite3.OperationalError:
            pytest.skip("SQLite JSON functions unavailable")
        payload = json.loads(db.execute("SELECT data FROM session_message").fetchone()[0])
        state = payload["content"][0]["state"]
        state["metadata"] = {"diff": "x" * 2048}
        payload["content"].insert(0, {"type": "diff", "diff": "y" * 2048})
        payload["content"].append({"type": "text", "text": "done"})
        db.execute("UPDATE session_message SET data=?", (json.dumps(payload),))
    monkeypatch.setattr(_session_db, "_SESSION_BYTES", 1024)
    session, = _iter_sessions(path)
    event, = _analyze_session(session)
    assert (event.skill, event.output, event.call_id) == ("new", "body", "v2")
    assert session.records[0]["message"]["content"][-1]["text"] == "done"
    state["content"][0]["text"] = "x" * 2048
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE session_message SET data=?", (json.dumps(payload),))
    too_large, = _iter_sessions(path)
    assert too_large.error == "session too large"
