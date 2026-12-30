"""opencode session(JSON)→ SessionDigest:把 opencode export 导出的单 session 解析成 digest。

**格式 = ``opencode session export`` 的真实产出**(与 cc fixture 用真 cc jsonl 同理,
用真 opencode export 格式,非自造):顶层 ``{info, messages}``,messages 各带嵌套 ``parts``
(``message.info`` 含 role/agent),part 的 ``state`` 一体含 input+output。
**opencode 2.x 的形状变化由 ``load_opencode_session`` 单点垫片归一回 1.x 内存形状**
(2.x:消息顶层 ``type``/``text``/``content``、tool part 名在 ``name``、输出在
``state.content[].text``、无 session 级 agent —— 细节见其 docstring),下游零改动。

**走 canonical 重建路径**(与 cc / structured 同一重建器,非平行派):``_records_from_opencode``
把 export 归一成 cc-record 形(工具名小写归大写、camelCase 字段映回 snake_case),再喂共享
重建器 ``_digest_from_records``(read 结果的 XML 包裹/``N: `` 行号清洗也由重建器统一做)。
Read/Write/Edit/MultiEdit 重建 + demoted/unreconstructed 推导自动获得,与 cc 同路径、产出等价(见
``test_cc_opencode_digest_symmetric``)。parts 嵌在 message → 单趟,不用像 cc 那样按
tool_use_id 两趟关联(更简单)。

显式 skill 切片以调用锚点为准，其余会话沿用 info.agent。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from sift.evals.transcript import (
    SessionDigest,
    _digest_from_records,
    _norm_tool,
    stamp_turn_indices,
    summary_limit_for,
)
from sift.models import ToolCallRecord


@dataclass(frozen=True)
class RecordTranscript:
    """Already normalized run input. Only OpenCode has session metadata."""

    name: str
    records: list[dict]
    opencode_info: dict | None = None


def is_opencode_session(path: Path | RecordTranscript) -> bool:
    """opencode export 产物:.json 后缀 + 顶层有 info/messages 两键。"""
    if isinstance(path, RecordTranscript):
        return path.opencode_info is not None
    if path.suffix != ".json":
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False
    return isinstance(data, dict) and {"info", "messages"} <= set(data)


def transcript_source(path: Path | RecordTranscript) -> str:
    """transcript 来源标签(与 ``is_opencode_session`` 同判据):``'opencode'`` / ``'cc'``。

    供 audit 报告标注每条 transcript 来自哪侧(cc `.jsonl` / opencode export `.json`);
    未来新增格式在此扩展。与 rebuild 的分派同源,保证标注与实际解析路径一致。
    """
    return "opencode" if is_opencode_session(path) else "cc"


def load_opencode_session(path: Path) -> dict:
    """读 export JSON,返回统一为 1.x 内存形状的 {info, messages}(messages 按时间排序)。

    **opencode 2.x 形状垫片(2026-11-19 spike 实测 2.0.24)**:2.x 的 ``session export``
    形状大变 —— 消息用顶层 ``type``("user"/"assistant"/"idle")替代 ``info.role``、
    user 文本在顶层 ``text``、assistant 内容在 ``content``、tool part 名字在 ``name``
    (1.x 是 ``tool``)、工具输出在 ``state.content[].text``(1.x 是 ``state.output``
    字符串)、session.info **不再有** ``agent``(agent 按消息给)。这里统一归一回
    1.x 形状 —— 下游 build_digest / slice_by_agent / aux trace / audit ``--kind root``
    全部零改动;1.x 形状原样透传(幂等,切片重建再读不受影响)。

    2.x 无 session 级 agent → 取 assistant 消息里**出现最多**的 agent 当主 agent
    (skill_used / --kind root / aux trace 的 main agent 判定都靠它;普通任务全
    message 同 agent,task 子代理只占少数,众数即主)。
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    return normalize_opencode_session(data)


def normalize_opencode_session(data: dict, *, ordered: bool = False, keep_context: bool = False) -> dict:
    """Normalize an in-memory export without altering caller-owned messages."""
    msgs = [
        norm
        for norm in (
            _normalize_opencode_v2_message(m, keep_context=keep_context)
            for m in (data.get("messages") or []) if isinstance(m, dict)
        )
        if norm is not None
    ]
    info = dict(data.get("info") or {})
    if not info.get("agent"):
        counts: dict[str, int] = {}
        for m in msgs:
            agent = (m.get("info") or {}).get("agent")
            if agent:
                counts[agent] = counts.get(agent, 0) + 1
        if counts:
            info["agent"] = max(counts, key=counts.get)
    if not ordered:
        msgs.sort(key=lambda m: ((m.get("info") or {}).get("time") or {}).get("created", 0))

    # 2.x user 消息无 agent 字段(export 实测:user 顶层只有 files/id/text/time/type),
    # 但 agent/root 切片按 ``info.agent`` 过滤 → 用户请求会被整段丢掉(切片只剩
    # assistant、``digest.user_turns`` 为空 → 遵循性失判)。归属规则:**用户消息归
    # 「下一条 assistant」的 agent** —— 会话内用户消息总是发给当时激活的 agent,
    # 回应者即归属者(与 agent-switched 语义一致);尾部悬空(无后续 assistant)
    # 保持无 agent,不属于任何段。1.x 透传消息自带 agent,``not agent`` 守卫不碰它。
    next_agent: str | None = None
    for m in reversed(msgs):
        minfo = m.get("info") or {}
        if minfo.get("role") == "assistant" and minfo.get("agent"):
            next_agent = minfo["agent"]
        elif minfo.get("role") == "user" and not minfo.get("agent") and next_agent:
            minfo["agent"] = next_agent
            m["info"] = minfo
    return {"info": info, "messages": msgs}


def _normalize_opencode_v2_message(m: dict, *, keep_context: bool = False) -> dict | None:
    """2.x export 单条消息 → 1.x 形状(``{info: {role, agent, time}, parts}``)。

    - 1.x 形状(带 ``info``)原样透传,幂等;``idle``(2.x 新增的会话状态消息,无内容)
      及未知类型丢弃(1.x 无对应物,下游只认 user/assistant)。
    - user:顶层 ``text`` → parts 里一条 text part(``files`` 附件 1.x 解析器本就不读,不映射)。
    - assistant:``content`` 里的 text/tool part 映射;``reasoning`` 丢弃(1.x 解析器对
      思考类 part 同样本就不读);tool part 名 ``name`` → 1.x 的 ``tool``、输出
      ``state.content[].text`` → 1.x 的 ``state.output`` 字符串(多段按 ``\\n`` 连)。
    """
    if "info" in m:
        return {**m, "info": dict(m["info"]), "parts": [dict(p) for p in m.get("parts") or []]}
    typ = m.get("type")
    if keep_context and typ in {"system", "synthetic", "skill", "compaction"}:
        # Keep context distinct from real user replies and explicit tool calls.
        text = m.get("summary" if typ == "compaction" else "text")
        info = {"role": typ, "id": m.get("id"), "time": m.get("time")}
        return {"info": info, "parts": [{"type": "text", "text": text}] if text else []}
    if typ == "user":
        text = m.get("text") or ""
        # opencode 2.x 实测怪癖:user text 被双重 JSON 编码 —— 字段值是 ``json.dumps``
        # 后的原文(整个值就是一个 JSON 字符串字面量,首尾带 ")。audit 靠 user_turns
        # 匹配任务指令,多一层引号会全数失配 → 用 json.loads 剥回原文。原文本身首尾
        # 带引号时,其引号在编码里会被转义(如原文 '"x"' → 字段 '"\"x\""'),json.loads
        # 恰好还原、不会误剥;非 JSON 字符串的裸文本 json.loads 抛错 → 原样保留。
        if text.startswith('"') and text.endswith('"') and len(text) >= 2:
            try:
                decoded = json.loads(text)
                if isinstance(decoded, str):
                    text = decoded
            except json.JSONDecodeError:
                pass
        parts = [{"type": "text", "text": text}] if text else []
        return {"info": {"id": m.get("id"), "role": "user", "time": m.get("time") or {}}, "parts": parts}
    if typ == "assistant":
        parts: list[dict] = []
        for c in m.get("content") or []:
            if not isinstance(c, dict):
                continue
            ctype = c.get("type")
            if ctype == "text":
                if c.get("text"):
                    parts.append({"type": "text", "text": c["text"]})
            elif ctype == "tool":
                state = c.get("state") or {}
                output = "\n".join(
                    p.get("text", "")
                    for p in (state.get("content") or [])
                    if isinstance(p, dict) and p.get("type") == "text"
                )
                parts.append(
                    {
                        "type": "tool",
                        "tool": c.get("name") or "",
                        "callID": c.get("callID") or c.get("id"),
                        "state": {
                            "status": state.get("status"),
                            "error": state.get("error"),
                            "input": state.get("input") or {},
                            "output": output,
                        },
                    }
                )
        return {
            "info": {"id": m.get("id"), "role": "assistant", "agent": m.get("agent"), "time": m.get("time") or {}},
            "parts": parts,
        }
    return None


def skill_span_has_execution(span: list[dict]) -> bool:
    """Count non-Skill tools or a real user reply, never synthetic tool results."""
    for record in span:
        message = record.get("message") or {}
        role, content = message.get("role"), message.get("content")
        if isinstance(content, str):
            if role == "user" and content.strip():
                return True
            continue
        for block in content or []:
            if role == "assistant" and block.get("type") == "tool_use" and block.get("name") != "Skill":
                return True
            if role == "user" and block.get("type") == "text" and block.get("text", "").strip():
                return True
    return False


def build_digest_from_opencode(
    path: Path | RecordTranscript, root: str | None = None, *, locate_turns: bool = False
) -> SessionDigest:
    """解析 opencode export 单 session → SessionDigest(薄封装,与 cc build_digest 同形)。

    路径:``_records_from_opencode`` 把 opencode export 归一成 cc-record 形(字段映射)→
    共享重建器 ``_digest_from_records`` 走 cc 同款重建(read XML 包裹/行号清洗由重建器统一做)。
    Read/Write/Edit/MultiEdit 重建、demoted/unreconstructed 推导都自动获得(opencode 侧零重复实现)。

    skill 切片保留真实 agent，另以当前调用标记区分同一条消息中并列加载的技能。
    ``locate_turns`` 透传重建器(控 ``[T{idx}] `` 前缀与 ``ToolCallRecord.turn``,默认关)。
    """
    if isinstance(path, RecordTranscript):
        records, info = path.records, path.opencode_info or {}
    else:
        sess = load_opencode_session(path)
        records, info = opencode_records(sess, include_inactive=False), sess["info"]
    d = _digest_from_records(records, root, locate_turns=locate_turns)
    anchor = info.get("_sift_skill_slice")
    if isinstance(anchor, dict) and anchor.get("name"):
        d.skill_used = anchor["name"]
        # Recheck saved slices whose old decision may count assistant text.
        d.evidence_metadata["opencode_skill_slice"] = {**anchor, "has_execution": skill_span_has_execution(records)}
    elif info.get("agent"):
        d.skill_used = info["agent"]
    return d


def slice_opencode_by_agent(path: Path, target_agent: str) -> list[dict]:
    """按连续 message 的 info.agent == target_agent 切段。

    每段返回一个子 opencode export JSON(``{info, messages}``,parts 嵌在 message 里跟着走,
    无需单独过滤),info.agent 设为 target(rebuild 经 build_digest_from_opencode 取 skill_used)。
    target 未出现 → []。

    扁平切分(诚实局限):opencode 的 agent 字段无父子作用域,不同于 cc 的 parent_tool_use_id
    scope-aware 切分;子 agent(如 opencode task 工具)在扁平模型里就是另一段 agent run。
    """
    sess = load_opencode_session(path)
    info_meta = dict(sess["info"])
    info_meta.pop("_sift_skill_slice", None)
    msgs = sess["messages"]

    segments: list[dict] = []
    cur: list[dict] = []

    def _flush():
        if cur:
            segments.append(
                {
                    "info": {**info_meta, "agent": target_agent},
                    "messages": list(cur),
                }
            )
            cur.clear()

    for m in msgs:
        if (m.get("info") or {}).get("agent") == target_agent:
            cur.append(m)
        else:
            _flush()
    _flush()
    return segments


def skill_input_name(args: dict) -> str:
    """Only input fields can name a Skill. The enclosing tool ID identifies the call."""
    for key in ("skill", "skill_name", "name", "id"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _map_opencode_input(name: str, inp: dict) -> dict:
    """opencode camelCase → cc snake_case(文件操作工具)。其余原样。"""
    if name not in {"Read", "Write", "Edit"}:
        return dict(inp)
    out = dict(inp)
    fp = out.get("filePath") or out.get("file_path") or out.get("path")
    if fp is not None:
        out.pop("filePath", None)
        out.pop("path", None)
        out.setdefault("file_path", fp)
    if name == "Edit":
        if out.get("oldString") is not None:
            out["old_string"] = out.pop("oldString")
        new = out.pop("newString", None)
        if new is None:
            new = out.pop("content", None)  # opencode 接受 content 作 newString 回退
        if new is not None:
            out["new_string"] = new
        if out.get("replaceAll") is not None:
            out["replace_all"] = out.pop("replaceAll")
    return out


def _records_from_opencode(path: Path) -> list[dict]:
    """opencode export JSON → cc-record 形 list(镜像 structured.load_structured_records,
    直接喂 _digest_from_records)。parts 嵌在 message → 单趟;input/output 在 state 一体。

    已知限制(全局 seq 对齐):opencode 切片(``slice_opencode_by_agent``)返回 **message 子集**
    (子 session dict)→ CLI 写 ``.json`` slice 文件 → rebuild 经本函数重建 → 重建后按**段内位置**
    re-stamp ``_turn_index``(1,2,3…),非原全局位置。与 cc/structured 不同:那两者切片返回 **dict
    引用子集**,``_turn_index`` 骑在 dict 字段上过 JSON 往返 → rebuild 读回保住**原全局位置**。
    后果:opencode-sliced audit 的 turn_refs 为**段内 local**(v1 已知限制,见
    ``docs/superpowers/specs/2026-07-28-turn-refs-design.md`` 范围外节)。
    """
    return opencode_records(load_opencode_session(path))


def opencode_records(sess: dict, *, include_inactive: bool = True, locations: bool = False) -> list[dict]:
    """Keep the source message index on both the call and its synthetic result."""
    out: list[dict] = []
    for index, message in enumerate(sess["messages"]):
        _append_opencode_message(
            message, out, index, sess["info"].get("id"),
            include_inactive=include_inactive, locations=locations,
        )
    stamp_turn_indices(out)
    return out


def build_subagent_tool_trace_opencode(transcript_path: Path) -> list[ToolCallRecord]:
    """kind=root 的 opencode 形 aux 旁路:**非主 agent** message 的全部工具痕迹。

    opencode 无父子作用域(扁平,per-message ``info.agent``),"子代理半边" = agent ≠
    ``session.info.agent`` 的全部 message——与 ``slice_opencode_by_agent`` 的 root 切法
    (主 agent 段)互补,合起来正好是整条 session。**无 agent 标注的 message 保守跳过**
    (归属不明,宁可不洗冤也不错洗)。工具名归一 / camelCase 字段映射复用
    ``_records_from_opencode`` 的同一套(``_norm_tool`` + ``_map_opencode_input``),
    与主 trace 同口径。

    与 cc 形的两个诚实差异(消费方按缺省处理,均有优雅回退):

    - ``turn`` 恒 ``None``:opencode 切片重建后按**段内位置** re-stamp(见
      ``_records_from_opencode`` 已知限制),aux 若标全量位置则与 root trace 的段内
      编号是两套体系,(T{n}) 会指错——宁缺毋错。
    - ``parent_tool_use_id`` 恒空:opencode 的派发(task 工具)与子代理 message 之间
      无 id 关联 → 派发引用 / pairs 行执行计数自动回退(关联不上的既有兜底路径)。
    """
    sess = load_opencode_session(transcript_path)
    main_agent = (sess.get("info") or {}).get("agent")
    if not main_agent:
        return []
    trace: list[ToolCallRecord] = []
    for record in opencode_records(sess, include_inactive=False):
        agent = record.get("agent")
        if not agent or agent == main_agent:
            continue
        for block in record["message"]["content"]:
            if block["type"] != "tool_use":
                continue
            name = block["name"]
            inp = block["input"]
            trace.append(
                ToolCallRecord(
                    name=name,
                    input_summary=json.dumps(inp, ensure_ascii=False)[: summary_limit_for(name)],
                    input=inp or None,
                    turn=None,
                    agent=str(agent or ""),
                )
            )
    return trace


def _append_opencode_message(
    m: dict, out: list[dict], index: int, session_id: str | None, *, include_inactive: bool, locations: bool
) -> None:
    info = m.get("info") or {}
    source = {
        "_sift_message_index": index,
        "agent": info.get("agent"),
        "native_session_id": session_id,
        "parent_tool_use_id": None,
    }
    blocks: list[dict] = []
    results: list[dict] = []
    for pos, part in enumerate(m.get("parts") or []):
        if part.get("type") == "text" and part.get("text"):
            blocks.append({"type": "text", "text": part["text"]})
        if part.get("type") != "tool":
            continue
        # Persist fallback IDs in the normalized session so slicing cannot renumber calls.
        tid = part.get("callID") or part.get("id") or f"sift:{index}:{pos}"
        part["callID"] = tid
        state = part["state"] if isinstance(part.get("state"), dict) else {}
        inp = state.get("input")
        name = _norm_tool((part.get("tool") or "").lower())
        if name == "Skill" and isinstance(inp, str):
            try:
                inp = json.loads(inp)
            except ValueError:
                inp = {}
        mapped = _map_opencode_input(name, inp if isinstance(inp, dict) else {})
        block = {"type": "tool_use", "id": tid, "name": name, "input": mapped}
        if locations:
            block["_sift_part_index"] = pos
        status = state.get("status")
        if locations and name != "Skill":
            # Native results are synthesized even without output. As with Skill,
            # their presence cannot establish completion when status is absent.
            block["_sift_status"] = status or "missing_status"
        if name == "Skill":
            skill = skill_input_name(mapped)
            if status == "completed" and skill:
                mapped["skill"] = skill
            else:
                # Keep both halves for slice diagnostics, omit both from audit evidence.
                if not include_inactive:
                    continue
                block["_sift_inactive_skill"] = (
                    "missing_name" if status == "completed" else status or "missing_status"
                )
        blocks.append(block)
        result = {
            "type": "tool_result",
            "tool_use_id": tid,
            "content": state.get("output") or state.get("error") or "",
        }
        if status == "error":
            result["is_error"] = True
        results.append(result)
    message = {"role": info.get("role") or "assistant", "content": blocks}
    if locations:
        message["id"] = info.get("id")
    out.append({**source, "message": message})
    if results:
        out.append({**source, "message": {"role": "user", "content": results}})
