# Skill 调用证据与正文恢复

本文说明 Sift 会话读取器和原生目录审计。单库、transcript 和 workflow bundle 的原有用法保持兼容。
解析只读取会话中已经出现的证据，不调用模型、不执行命令，也不去当前工作区查找历史声明。

## 原生目录审计

**OpenCode 原生目录**可以只提供根目录。自动模式按会话、成功的显式 Skill 调用和历史正文版本切片，可能发起多次模型请求。指定声明时只审计命中该 Skill 的会话，默认审整条会话，传 `--kind skill` 可收窄到调用段。

```bash
sift audit --run ./sessions -o ./reports
sift audit ./skills/docs --run ./sessions --kind skill -o ./docs-reports
```

目录模式在输出目录写入 `run-summary.json`、`results.jsonl` 和每个成功作业的独立报告。原有 workflow bundle 仍需声明，继续在输出根目录生成 `audit-report.json`。

- 根目录存在 `workflow.json` 或 `workflow.schema.json` 时优先校验 bundle，校验失败直接报错。原生目录递归读取 OpenCode SQLite 库、`ses_*.json` 和 JSONL。请先解压归档。输入与输出使用不同目录。
- 自动模式只审计有完整历史正文和执行证据的 A 形调用。同一版本的重复调用分别切片后合并为一个作业。同一消息并列加载的不同 Skill 共享后续执行证据。同一消息中同名声明版本冲突时跳过。B/C 形只记录候选，暂不用于自动切片。旧版结构化 transcript 继续使用已有标记，无需补交工具结果。
- 指定声明时使用调用方提供的正文。报告分别标记 `supplied` 和 `historical`，避免将当前声明误当成历史版本。作业按序执行，`--max-concurrent` 继续控制判官并发，沿用单项判定超时。每次运行独立计费，重跑不自动复用结果。
- `results.jsonl` 按项记录来源、父子关系、调用位置、正文哈希、范围、费用和报告校验值。成功报告位于 `<job_id>/audit-report.json`，同目录有 HTML。报告中的 `run.declaration_units` 保存声明原文行号、文本哈希和段落匹配键。按 [JSON Schema](native-run.schema.json) 校验汇总文件、逐条结果和原生作业报告。以本次结果清单为准，不枚举旧作业目录。
- `run-summary.json` 汇总输入和作业计数，空目录为 `empty`，无合格作业为 `no_candidates`。单条损坏不阻塞后续会话。有失败或待处理项时返回 1，连续三次判官不可用会停止派发并标记后续作业为 `pending`。作业执行中手动中断返回 130。输入参数错误返回 2。
- 每份新报告的 `text_coverage.units[].evidence_status` 标记证据可靠性。仅 `confirmed` 结合 `state=uncovered` 能确认未覆盖。`conservative` 表示至少一条指令无法判定，`not_applicable` 表示标题或未建模段落。旧报告缺少该字段时不可推断为已确认。覆盖率及展示状态沿用原算法。

## 一次调用能证明什么

| 事件形式 | 识别条件 | 正文与加载状态 |
|---|---|---|
| `a` | 显式 Skill 工具调用 | 按调用 ID 配对，只从同名闭合的 `skill_content` 标签恢复正文。失败调用即使带完整正文，仍保留失败状态。 |
| `b-read` | Read 目标是某个目录下的 SKILL.md | 记录路径、行号和截断情况。读取成功只表明文件被读取。 |
| `b-shell` | Shell 读取命令中存在明确的 SKILL.md 路径 | 仅静态解析。每个目标保留自己的位置和路径。多个目标共用无法拆分的输出，或输出经过管道过滤时，不归属正文。 |
| `c` | 斜杠命令与随后 system 注入的目录名一致，或首条用户消息带同名标题和运行时尾部 | 允许命令与注入间有一条 system 提示。遇到新用户轮、助手轮或作用域变化即停止。运行时目录和相对路径说明之后的用户任务不计入正文。 |
| `legacy` | 旧版 sift-records 中缺少 ID 和结果的 Skill 标记 | 来源不明，保留未知状态。同轮对应的读取或命令注入不重复计数。 |

OpenCode 原生记录缺少 `state.status` 时，显式调用和文件读取都保留 `unknown`。读取器即使没有输出也会生成结果记录，因此仅凭该记录无法确认执行成功。原始输出仍保留供核对。

只有非空且每项均为文本块的 JSON 数组字符串才按 Lake 封装还原。普通数组、空数组和混合数组字符串保留原文。

Shell 解析保留路径中的脱敏目录 `<workspace>`，继续排除重定向的写入目标。若 `echo ---` 和文件头、正文分隔线相同，只有后续单文件 `cat` 的路径与紧邻的唯一同名声明头匹配时才拆分，保留正文内部的分隔线。

同一工具调用读取多个文件时，事件共用调用 ID，按目标序号和路径区分。显式调用沿用原有事件 ID。
`observed_read` 表示有读取记录，不能据此截断正在执行的 Skill。角色名、派发和普通文本提及不产生加载事件。

## 正文与段落

正文规则和声明单元规则分别编号，当前均为第 1 版。

- `complete`、`partial`、`missing`、`conflict` 分别表示完整、部分、缺失和冲突。后三者不产生正文哈希或可匹配段落。
- 分段 Read 只有在会话、父调用作用域、路径、显式版本（`file_hash` 或 `version`）一致时才合并。需要从第一行到已知文件末尾连续覆盖。重叠行不一致会报告冲突。无版本的片段分别保留。
- `file_hash` 对带完整 frontmatter 的恢复文本计算 SHA-256。行号输出经重组后可能丢失原有换行格式，不能据此断言磁盘文件逐字节相同。
- `body_hash` 对去掉 frontmatter、统一 CRLF 为 LF、去除首尾空白的 UTF-8 正文计算 SHA-256。原始工具结果与恢复文本分别保留。
- 声明单元沿用 `split_declaration_units`，行号从 1 开始，含首尾行。单元哈希沿用文本覆盖率的归一化规则，匹配时还可用仅折叠空白的 `paragraph_key` 核对标点及词边界。

## 对照样例

`tests/fixtures/skill-evidence.json` 保存 Read、Shell 和命令注入的输入与预期结果。
`tests/test_skill_evidence.py` 直接运行这些样例，无需安装其他项目。
最后一条注入样例刻意排除运行时尾部之后的用户任务。对照保留用户任务的生产方时，应单独核对这一边界。
