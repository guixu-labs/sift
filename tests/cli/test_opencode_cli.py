# tests/test_opencode_cli.py
"""audit CLI --kind skill 对 opencode session 的分派 + 子段写盘格式。

--kind skill 分支必须按 transcript 格式分派:
- opencode(.json)→ 按成功加载的 skill 切段 + 写子 .json
- cc(.jsonl)→ slice_transcript + 写子 .jsonl(原逻辑不变)

子段透传 TranscriptAuditor(rebuild 再按各子段格式分派)。fake auditor 不真跑判定,
只记录收到的 transcripts 列表 + 返回合法 AuditReport。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cli_helpers import invoke_cli

from sift.audit.judge_context import AuditOptions
from sift.models import audit_models

_FIX = Path(__file__).parents[2] / "fixtures" / "example-skills"


def _fake_report(skill_name: str = "log-error-analyzer") -> audit_models.AuditReport:
    """合法 AuditReport:findings=[],summary 全 0(满足 audit.py 下游对
    summary/by_instruction/findings 的访问)。
    """
    return audit_models.AuditReport(
        skill_name=skill_name,
        transcripts=[],
        summary={"total": 0, "pass": 0, "fail": 0, "na": 0},
        findings=[],
        warnings=[],
    )


class _FakeAuditor:
    """记录入参(尤其 transcripts 列表),返回合法 AuditReport(不真跑 LLM/判定)。

    签名对齐 test_audit_by_skill.py 的 _FakeAuditor 与 audit.py 的真实调用。
    """

    def __init__(self):
        self.calls: list[dict] = []

    def audit(self, skill_name, skill_body, transcripts, options: AuditOptions = AuditOptions()):
        self.calls.append(
            {
                "skill_name": skill_name,
                "transcripts": list(transcripts),
            }
        )
        return _fake_report(skill_name)


def test_audit_byagent_opencode_writes_json_slices(monkeypatch, tmp_path):
    """opencode fixture --kind agent:切出的子段是 .json,且仍是合法 opencode session,透传 auditor。"""
    fake = _FakeAuditor()
    monkeypatch.setattr("sift.cli.commands.audit.TranscriptAuditor", lambda: fake)

    skill = _FIX / "log-error-analyzer"
    multi = _FIX / "multi-skill-demo" / "multi-skill.json"
    out = tmp_path / "out"

    res = invoke_cli(
        ["audit", str(skill), "--transcript", str(multi), "--kind", "agent", "-o", str(out)],
    )
    assert res.exit_code == 0, res.output

    assert len(fake.calls) == 1
    sliced = fake.calls[0]["transcripts"]
    # 切出非空 + 全 .json 后缀 + 路径都在 slices/ 下
    assert sliced, "opencode 段为空(应切出 log-error-analyzer 的段)"
    assert all(Path(p).suffix == ".json" for p in sliced), sliced
    assert all("slices" in str(p) for p in sliced), sliced
    # 子段仍是合法 opencode session(rebuild 能按格式分派)
    from sift.evals.opencode import is_opencode_session

    assert all(is_opencode_session(Path(p)) for p in sliced), sliced


def test_audit_byskill_cc_still_writes_jsonl(monkeypatch, tmp_path):
    """cc 路径不被破坏:--kind skill 仍写 .jsonl 子段。"""
    fake = _FakeAuditor()
    monkeypatch.setattr("sift.cli.commands.audit.TranscriptAuditor", lambda: fake)

    skill = _FIX / "log-error-analyzer"
    multi_cc = _FIX / "multi-skill-demo" / "multi-skill.jsonl"
    out = tmp_path / "out"

    res = invoke_cli(
        ["audit", str(skill), "--transcript", str(multi_cc), "--kind", "skill", "-o", str(out)],
    )
    assert res.exit_code == 0, res.output

    assert len(fake.calls) == 1
    sliced = fake.calls[0]["transcripts"]
    assert sliced, "cc 段为空(应切出 log-error-analyzer 的段)"
    assert all(Path(p).suffix == ".jsonl" for p in sliced), sliced


@pytest.mark.parametrize("source", ["--transcript", "--db"])
def test_opencode_explicit_skill_slices(monkeypatch, tmp_path, source):
    from sift.evals.opencode import build_digest_from_opencode

    fake = _FakeAuditor()
    monkeypatch.setattr("sift.cli.commands.audit.TranscriptAuditor", lambda: fake)
    skill = _FIX / "log-error-analyzer"
    path = tmp_path / "session.json"
    part = {"type": "tool", "tool": "skill", "callID": "call1",
            "state": {"status": "completed", "input": {"name": skill.name}, "output": "instructions"}}
    messages = [
        {"info": {"role": "assistant", "agent": "executor"}, "parts": parts}
        for parts in [[part], [{"type": "text", "text": "done"}]]
    ]
    path.write_text(json.dumps({"info": {"id": "ses1"}, "messages": messages}))
    monkeypatch.setattr("sift.cli.commands.audit.list_sessions", lambda db: [{"id": "ses1"}])
    monkeypatch.setattr("sift.cli.commands.audit.export_session", lambda db, sid: path.read_text())
    args = ["audit", str(skill), source, str(path), "-o", str(tmp_path)]
    res = invoke_cli([*args, "--kind", "skill"])
    assert res.exit_code == 0, res.output
    segment, = fake.calls[0]["transcripts"]
    assert segment.suffix == ".json"
    data = json.loads(segment.read_text())
    assert data["messages"] == messages
    assert data["info"]["agent"] == "executor"
    assert data["info"]["id"] == "ses1"
    digest = build_digest_from_opencode(segment)
    assert digest.skill_used == skill.name
    call, = digest.tool_trace
    assert (call.agent, call.native_session_id, call.tool_use_id) == ("executor", "ses1", "call1")
    res = invoke_cli(args)
    assert res.exit_code == 0 and "--kind skill" in res.output


def test_opencode_agent_name_alone_does_not_match_skill(tmp_path, monkeypatch):
    monkeypatch.setattr("sift.cli.commands.audit.TranscriptAuditor", _FakeAuditor)
    skill = _FIX / "log-error-analyzer"
    path = _FIX / "multi-skill-demo" / "multi-skill.json"
    res = invoke_cli(["audit", str(skill), "--transcript", str(path), "--kind", "skill", "-o", str(tmp_path)])
    assert res.exit_code == 2 and "--kind agent" in res.output
    assert not (tmp_path / "slices").exists()


def test_opencode_skill_scope_does_not_cross_transcripts(tmp_path, monkeypatch):
    fake = _FakeAuditor()
    monkeypatch.setattr("sift.cli.commands.audit.TranscriptAuditor", lambda: fake)
    skill = _FIX / "log-error-analyzer"
    args = ["audit", str(skill), "--kind", "skill", "-o", str(tmp_path)]
    for index, status in enumerate(["completed", "error", "completed"]):
        part = {
            "type": "tool", "tool": "skill", "callID": "same-id",
            "state": {"status": status, "input": {"skill": skill.name}},
        }
        session = {
            "info": {"id": str(index), "agent": skill.name},
            "messages": [
                {"info": {"role": "assistant", "agent": skill.name}, "parts": [part]},
                {"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "done"}]},
            ],
        }
        path = tmp_path / f"{index}.json"
        path.write_text(json.dumps(session))
        args.extend(["--transcript", str(path)])
    res = invoke_cli(args)
    assert res.exit_code == 0, res.output
    assert [json.loads(p.read_text())["info"]["id"] for p in fake.calls[0]["transcripts"]] == ["0", "2"]
