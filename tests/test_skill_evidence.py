"""Cross-producer evidence tests. No Insight install, model or external session required."""

import hashlib
import json
from pathlib import Path

import pytest

from sift.audit._sessions import Session, _analyze_session, _iter_sessions, _native
from sift.audit._skill_body import declaration, explicit_body

CASES = json.loads((Path(__file__).parent / "fixtures/skill-evidence.json").read_text())
PATH = "/x/docs/SKILL.md"


def tool(name, args, output, status="completed"):
    return {"type": "tool", "tool": name, "state": {"input": args, "output": output, "status": status}}


def analyze(*parts):
    message = {"info": {"id": "m", "role": "assistant"}, "parts": list(parts)}
    return _analyze_session(_native({"info": {"id": "s"}, "messages": [message]}, ()))


def chat(*pairs):
    return _analyze_session(Session("s", (), [{"message": {"role": r, "content": c}} for r, c in pairs]))


@pytest.mark.parametrize("case", CASES)
def test_shared_cases(case):
    if "tool" in case:
        events = analyze(tool(case["tool"], case["args"], case["output"]))
    else:
        events = chat(("user", case["command"]), ("system", case["system"]))
    assert [[e.form, e.skill, e.body.status, e.body.text] for e in events] == case["expected"]
    assert len({e.invocation_id for e in events}) == len(events)
    assert all(e.load_status != "completed" for e in events)


def test_lake_error_can_recover_body_without_promoting_call():
    output = json.dumps([{"type": "text", "text": '<skill_content name="docs"># Skill: docs\n\n# Docs'},
                         {"type": "text", "text": 'body\nBase directory for this skill: /x/docs\n'
                          'Relative paths in this skill ...\n<skill_files>no</skill_files></skill_content>'}])
    event, = analyze(tool("skill", {"name": "docs"}, output, "error"))
    assert event.form == "a" and event.load_status == event.reason == "error"
    assert event.body.text == "# Docs\nbody"
    assert explicit_body("other", output).status == "conflict"
    assert explicit_body("docs", '<skill_content name="docs">no').status == "partial"
    assert explicit_body("docs", "error").status == "missing"


def test_declaration_offsets_hash_and_keys():
    raw = "---\r\nname: docs\r\n---\r\n\r\n# Docs\r\n\r\n- **do** this\r\n  now.\r\n\r\n```\r\n# code\r\n```\r\n"
    body = declaration(raw)
    assert body.raw == raw and body.text.startswith("# Docs")
    assert body.body_hash == hashlib.sha256(body.text.encode()).hexdigest()
    units = body.units()
    assert [(u.kind, u.start_line, u.end_line) for u in units] == [
        ("heading", 5, 5), ("bullet", 7, 8), ("codeblock", 10, 12)]
    assert units[1].paragraph_key == "- **do** this now."
    assert units[1].text_hash == hashlib.sha256(b"dothisnow.").hexdigest()


def read(output, version="v1", path=PATH, **opts):
    return tool("read", {"file_path": path, "limit": 2, "version": version, **opts}, output)


def test_matching_version_and_path_required_for_merge():
    first = read("1: # Docs\n2:   indented")
    end = "3: last\n(End of file at line 3)"
    a, b = analyze(first, read(end, offset=3))
    assert a.body.status == "partial" and a.body.body_hash is None and not a.body.units()
    assert b.body.text == "# Docs\n  indented\nlast"
    assert b.load_status == "observed_read" and b.reason == "read_intent_unconfirmed"
    for other in (read(end, version="v2"), read(end, path="/y/docs/SKILL.md"),
                  read("4: gap\n(End of file at line 4)")):
        assert all(e.body.status == "partial" for e in analyze(first, other))
    assert all(e.body.status == "partial" for e in analyze(read("1: hi", ""), read(end, "")))
    assert all(e.body.status == "conflict" for e in analyze(first, read("2: changed")))
    assert all(e.body.status == "partial" for e in analyze(first, read(end + "\n...output truncated")))


@pytest.mark.parametrize("status", ["error", "running", None])
def test_unsuccessful_read(status):
    e, = analyze(tool("read", {"path": PATH}, "permission denied", status))
    assert e.load_status in ("error", "running", "unknown")
    assert not e.body.body_hash


def test_read_truncation_and_path_consistency():
    e, = analyze(read("<path>/x/no/SKILL.md</path><content>1: other</content>"))
    assert e.body.status == "conflict"
    e, = analyze(read("<content>1: abc</content>\nWarning: truncated output"))
    assert e.body.truncated and not e.body.body_hash


def test_shell_exact_boundaries_and_partial_reads():
    command = "echo FIRST; cat /x/docs/SKILL.md; printf SECOND; cat /y/docs/SKILL.md"
    a, b = analyze(tool("bash", {"command": command}, "FIRST\none\nSECOND\ntwo"))
    assert a.path != b.path and (a.body.text, b.body.text) == ("one", "two")
    assert a.call_id == b.call_id and a.invocation_id != b.invocation_id
    event, = analyze(tool("shell", {"command": ["bash", "-lc", "p=/x/docs; cd $p && cat SKILL.md"]}, "doc"))
    assert event.path == PATH and event.body.text == "doc"
    event, = analyze(tool("bash", {"cmd": "sed -n '5,6p' docs/SKILL.md"}, "a\nb"))
    assert event.body.lines == ((5, "a"), (6, "b"))
    for cmd in ["head -n 2", "tail -2", "cat other.md", "nl"]:
        event, = analyze(tool("bash", {"cmd": cmd + " " + PATH}, "not full"))
        assert not event.body.body_hash
    for cmd in ["cat 'oops", "echo docs/SKILL.md", "cat a >docs/SKILL.md", "cat */SKILL.md"]:
        assert not analyze(tool("bash", {"cmd": cmd}, "fake"))


def test_injection_boundaries_and_false_positives():
    inline = "# docs\nbody\nBase directory for this skill: /x/docs\nRelative paths in this skill ...\nTASK"
    e, = chat(("user", inline))
    assert e.body.text == "# docs\nbody" and e.path == PATH
    e, = chat(("user", "/ns:docs do"), ("system", [{"type": "text", "text": inline}]))
    assert e.message_index == 0 and e.form == "c"
    assert not chat(("user", "mention"), ("user", inline))
    assert not chat(("user", inline.replace("# docs", "# other")))
    assert not chat(("user", "/other"), ("system", inline))
    assert not chat(("user", "/docs"), ("assistant", "ok"), ("system", inline))
    assert not chat(("system", inline))
    assert not analyze(tool("task", {"agent": "docs"}, inline))


def test_legacy_markers_do_not_duplicate_reads_or_injections(tmp_path):
    marker = {"name": "skill", "input": {"skill": "docs"}}
    records = [{"role": "user", "text": "/docs", "tool_calls": [marker]},
               {"role": "system", "text": "Base directory for this skill: /x/docs\nbody"},
               {"tool_calls": [marker, {"name": "read", "input": {"filePath": PATH}}]}]
    path = tmp_path / "input.json"
    path.write_text(json.dumps({"format": "sift-records", "records": records}))
    events = _analyze_session(next(_iter_sessions(path)))
    assert [(e.form, e.load_status) for e in events] == [("legacy", "unknown")] * 2


def test_native_repeated_calls_and_v2_read():
    a, b, c = analyze(tool("skill", {"skill": "docs"}, "plain"),
                      tool("read", {"path": PATH}, "body"), tool("read", {"path": PATH}, "body"))
    assert [a.form, b.form, c.form] == ["a", "b-read", "b-read"]
    assert len({e.invocation_id for e in (a, b, c)}) == 3
    part = {"type": "tool", "name": "read", "id": "r", "state": {
        "input": {"path": PATH}, "status": "completed", "content": [{"type": "text", "text": "body"}]}}
    raw = {"info": {"id": "s"}, "messages": [{"id": "m", "type": "assistant", "content": [part]}]}
    e, = _analyze_session(_native(raw, ()))
    assert e.body.text == "body" and e.call_id == "r"


def test_relative_runtime_directory_and_name_conflict():
    wrapper = ('<skill_content name="docs"># Docs\nbody\nBase directory for this skill: .\n'
               'Relative paths in this skill ...\n</skill_content>')
    assert explicit_body("docs", wrapper).text == "# Docs\nbody"
    assert explicit_body("docs", wrapper.replace(": .", ": /x/other")).status == "conflict"


def test_slash_command_markup_and_adjacent_system_notice():
    command = "<command-message>docs</command-message><command-name>/docs</command-name>"
    system = "Base directory for this skill: /x/docs\nbody"
    e, = chat(("user", command), ("system", "notice"), ("system", system))
    assert e.body.text == "body" and e.form == "c"
    assert not chat(("user", command), ("system", "notice"), ("user", "new"), ("system", system))


def test_file_hash_is_not_body_hash():
    raw = "---\nname: docs\n---\n\nbody\n"
    body = declaration(raw)
    assert body.file_hash == hashlib.sha256(raw.encode()).hexdigest()
    assert body.body_hash == declaration("body").body_hash != body.file_hash
    assert declaration("body").file_hash is None
    assert declaration("---\nname: docs").status == "partial"


def test_missing_output_and_mixed_shell_are_never_confirmed_loads():
    e, = analyze(tool("read", {"path": PATH}, ""))
    assert e.load_status != "completed" and e.reason == "missing_output"
    for cmd in ["cat other; cat docs/SKILL.md", "cat docs/SKILL.md; cat other", "cat docs/SKILL.md > copy"]:
        e, = analyze(tool("bash", {"command": cmd}, "unattributed"))
        assert e.body.status == "missing"
    e, = analyze(tool("bash", {"command": "tail -n +3 docs/SKILL.md"}, "a\nb"))
    assert e.body.lines == ((3, "a"), (4, "b")) and e.body.status == "partial"


@pytest.mark.parametrize("cmd", [
    "cat /root/<workspace>/skills/docs/SKILL.md",
    "cat '/root/<workspace>/skills/docs/SKILL.md'",
    "cd /root/<workspace>/skills/docs && cat SKILL.md",
    "P=/root/<workspace>/skills/docs; cat $P/SKILL.md",
])
def test_shell_masked_workspace(cmd):
    e, = analyze(tool("bash", {"command": cmd}, "body"))
    assert e.path == "/root/<workspace>/skills/docs/SKILL.md"
    assert e.skill == "docs" and e.body.text == "body"


def test_masked_path_keeps_shell_redirections():
    path = "/root/<workspace>/skills/docs/SKILL.md"
    assert not analyze(tool("bash", {"command": "cat other >" + path}, "fake"))
    e, = analyze(tool("bash", {"command": "cat " + path + " >copy"}, "fake"))
    assert e.body.status == "missing"


def test_shell_banner_followed_by_same_named_frontmatter():
    cmd = "ls scripts/; echo ---; cat /x/docs/SKILL.md"
    raw = "---\nname: docs\ndescription: test\n---\n# Docs\n---\nbody"
    e, = analyze(tool("bash", {"command": cmd}, "test.py\n---\n" + raw))
    assert e.body.raw == raw and e.body.text == "# Docs\n---\nbody"
    for ambiguous in (raw.replace("name: docs", "name: other"), raw + "\n---\n" + raw,
                      "---\nname: docs\nno closing delimiter"):
        e, = analyze(tool("bash", {"command": cmd}, "test.py\n---\n" + ambiguous))
        assert e.body.status == "missing"


@pytest.mark.parametrize("value", [
    '["a","b"]', "[]", '  [1, 2]  ', '[{"type":"text","text":"part"},42]',
    '[{"type":"text","text":null}]', '[{"other":"value"}]',
])
def test_json_array_declaration_is_not_a_lake_envelope(value):
    read_event, shell_event = analyze(tool("read", {"path": PATH}, value),
                                      tool("bash", {"command": "cat " + PATH}, value))
    for event in (read_event, shell_event):
        assert event.body.text == value.strip()


def test_text_blocks_decode_without_changing_plain_json():
    from sift.audit._skill_body import text_of

    blocks = [{"type": "text", "text": "first"}, {"type": "text", "text": "second"}]
    assert text_of(json.dumps(blocks)) == text_of(blocks) == "first\nsecond"
    assert text_of(blocks + [{"type": "image"}]) == "first\nsecond"
    assert text_of('  ["a","b"]  ') == '  ["a","b"]  '


@pytest.mark.parametrize("output", ["", "body"])
def test_native_missing_status_is_unknown_even_with_synthetic_result(output):
    parts = [tool("skill", {"name": "docs"}, output), tool("read", {"path": PATH}, output),
             tool("bash", {"command": "cat " + PATH}, output)]
    for part in parts:
        del part["state"]["status"]
    events = analyze(*parts)
    assert [e.form for e in events] == ["a", "b-read", "b-shell"]
    assert all(e.load_status == e.reason == "unknown" and e.output == output for e in events)
    assert all(e.body.body_hash is None for e in events)
