# LinuxAgent Sentry 第二步开发与验收记录

2026-11-26 · 工作树 `UFO3` · 分支 `sentry_version` · 基线 `919df70`

本步完成了 LinuxAgent Sentry 第二步全部规划需求（**D-2.1 专用路由、协议与 `SentryAgent`**；**D-2.2 软故障检测、五步恢复窗口、多模态验证与终止清理**，对应 PRD `FR-04`、`FR-05`、`FR-06`），严格遵守 R-01 ~ R-10 约束（零真实模型调用离线测试、先测后写基线、仅修改 LinuxAgent 路径、全英文提示模板、故障隔离）。经验库检索与 `FAILURE_SUMMARY` 经验总结属于第三步，本步严格保持 `retrieved_experiences = []`，并为第三步预留了深拷贝 `verified_recovery` 快照与 `experience_block` 模板接口。

## 1. 实际开发范围与模块变更

| 范围 | 核心实现内容 | 主要文件 |
| --- | --- | --- |
| D-2.1 专用路由与配置 | 新增 `AgentType.SENTRY = "SENTRY_AGENT"`，在 `config_helper.py` 映射到 `ufo_config.sentry_agent` 并在 `llm_call.py` 放行，避免与 `APP_AGENT` 路由耦合。 | [`ufo/llm/__init__.py`](../../../ufo/llm/__init__.py) · [`ufo/llm/config_helper.py`](../../../ufo/llm/config_helper.py) · [`ufo/llm/llm_call.py`](../../../ufo/llm/llm_call.py) |
| D-2.1 分类体系与数据协议 | 定义 2 大类 7 个标准软故障标签（`SOFT_FAILURE_TAXONOMY`）及对应恢复判据（`SOFT_RESOLUTION_CRITERIA` / `resolution_criteria_for`）；新增严格校验的 `StepEvidence`、`SoftFailure`、`DetectionResult`、`VerificationResult`、`ScreenshotRef`、`ActiveSoft`、`VerifiedRecovery` Pydantic 模型。 | [`ufo/agents/processors/schemas/sentry_schema.py`](../../../ufo/agents/processors/schemas/sentry_schema.py) |
| D-2.1 英文模板与 Prompter | 在 `ufo/prompts/sentry.yaml` 补齐 `detect`、`verify`、`soft_guidance` 及预留的 `experience_block` 英文模板；`SentryPrompter` 采用单趟正则 `_render()` 杜绝 JSON/用户输入中的 `{}` 二次插值，实现纯文本 `detect_messages()`、0/1/2 图自适应降级的多模态 `verify_messages()` 与 `soft_guidance()`。 | [`ufo/prompts/sentry.yaml`](../../../ufo/prompts/sentry.yaml) · [`ufo/prompter/sentry_prompter.py`](../../../ufo/prompter/sentry_prompter.py) |
| D-2.1 轻量 `SentryAgent` 与挂载 | 新建异步无工具侧车 `SentryAgent`（`detect` / `verify`），不注册进 `AgentFactory`，构造期零模型调用；解析或校验失败仍保留已消耗 `cost`，调用异常返回 `(None, None)`。仅在 `LinuxAgent.__init__` 且 `sentry_agent.enabled=True` 时挂载 `self.sentry_agent`，不触碰 `MobileAgent` 或 Windows 路径。 | [`ufo/agents/agent/sentry_agent.py`](../../../ufo/agents/agent/sentry_agent.py) · [`ufo/agents/agent/customized_agent.py`](../../../ufo/agents/agent/customized_agent.py) |
| D-2.2 软故障调度与五步窗口 | 在 `SentryEvaluationStrategy` 导出并接入 `record_hard_failure_in_state`、`advance_recovery_window`、`apply_verification_outcome`、`mark_incomplete`；落实硬故障最高优先、合法 `FINISH`/`FAIL` 优先于 `detect`/`verify`、单一 `active_soft` 串行恢复、5 有效步验证、`resolved`/`unresolved`/`unverified` 三分支状态迁移及增量 `llm_cost` 汇总。 | [`ufo/agents/processors/strategies/sentry_evaluation_strategy.py`](../../../ufo/agents/processors/strategies/sentry_evaluation_strategy.py) |
| D-2.2 终止路径 `incomplete` 清理 | 在 `LinuxAgentProcessor` 覆盖 `process()`（捕获 `asyncio.CancelledError` 清理后原样重抛）与 `_finalize_processing_context()`（`FINISH`/`FAIL` 或触达 `max_step` 时清理），并在 `LinuxLoggingMiddleware.on_error()` 中对异常终止同步执行 `mark_incomplete()`。 | [`ufo/agents/processors/customized/customized_agent_processor.py`](../../../ufo/agents/processors/customized/customized_agent_processor.py) · [`ufo/agents/processors/strategies/linux_agent_strategy.py`](../../../ufo/agents/processors/strategies/linux_agent_strategy.py) |
| 离线自动化测试套件 | 扩展 `rounds.run(..., detect=..., verify=...)` 夹具，新增 D-2.1 与 D-2.2 全部单元与集成测试，并同步为第一步有效 `CONTINUE` 轮次补充 `no_failure` 检测桩。 | [`tests/sentry/conftest.py`](../../../tests/sentry/conftest.py) · [`tests/sentry/test_unit.py`](../../../tests/sentry/test_unit.py) · [`tests/sentry/test_integration.py`](../../../tests/sentry/test_integration.py) |

## 2. 软故障全生命周期执行链路

### 2.1 跨轮次端到端执行链路

开启 `SENTRY_AGENT.ENABLED=true` 后，`LinuxAgentProcessor` 每轮固定按 5 个阶段运行：`DATA_COLLECTION → LLM_INTERACTION → ACTION_EXECUTION → SENTRY_EVALUATION → MEMORY_UPDATE`。软故障检测与恢复完全嵌入该主循环，**不新增额外规划内循环**，全链路跨轮次流转如下：

```text
[第 t 轮：正常执行后触发软故障]
  DATA_COLLECTION    → 复用上一轮末缓存的 latest_observation（首轮则现采）
  LLM_INTERACTION    → 规划模型（APP_AGENT）输出合法 JSON（无 pending_guidance）
  ACTION_EXECUTION   → 校验通过并执行动作，得到 status="CONTINUE"
  SENTRY_EVALUATION  → ① post_action 刷新 latest_observation（保存 _post 截图）
                       ② 构造本步 CompactStep 追加至 recent_steps（仅留末 5 步）
                       ③ 当前 active_soft is None → 调用 SentryAgent.detect()（SENTRY_AGENT，纯文本）
                       ④ 若检出软故障（failure_type != "no_failure"）：
                            - 创建单一 ActiveSoft（status="recovering", recovery_count=0,
                              保存 trigger_step 与 trigger_screenshot, retrieved_experiences=[]）
                            - 渲染 soft_guidance 写入 SENTRY_STATE.pending_guidance（kind="soft"）
  MEMORY_UPDATE      → 常规写入本步规划记忆（不含 Sentry 引导文本）
        │
        ▼
[第 t+1 轮：一次性注入恢复引导，进入 5 步恢复窗口]
  DATA_COLLECTION    → 复用第 t 轮末缓存的 latest_observation
  LLM_INTERACTION    → ① 读取 pending_guidance 并**立即清空为 None**
                       ② 将 soft_guidance 作为独立文本块注入本轮规划 user message
                       ③ 规划模型结合当前观测与恢复建议输出纠偏动作
  ACTION_EXECUTION   → 校验并执行动作，若为合法 CONTINUE 则进入评估阶段
  SENTRY_EVALUATION  → ① post_action 刷新 latest_observation
                       ② 当前 active_soft 非空 → **不再调用 detect()**
                       ③ advance_recovery_window()：追加本步到 recent_steps，
                          status 置为 "recovering"，recovery_count: 0 → 1（< 5，静默返回）
  MEMORY_UPDATE      → 常规写入记忆（soft_guidance 不入 memory / blackboard）
        │
        ▼
[第 t+2 ~ t+4 轮：恢复观察期（若中途出现硬故障则挂起）]
  · 常规合法 CONTINUE 步：每次追加 recent_steps，recovery_count 依次推进（2 → 3 → 4），
    期间**不重复注入 soft_guidance，也不调用 detect / verify**。
  · 若某轮出现硬故障（如 invalid_json / invalid_target）：
      - active_soft.status 置为 "pending"（挂起）；
      - **不追加 recent_steps，不推进也不重置 recovery_count**；
      - pending_guidance 写入 hard_guidance，下轮先纠错；
      - 次轮恢复合法 CONTINUE 后自动切回 status="recovering" 并接续原计数。
        │
        ▼
[第 t+k 轮：第 5 个有效恢复步，触发多模态恢复验证]
  ACTION_EXECUTION   → 合法 CONTINUE（若本步已合法 FINISH/FAIL，则优先终结并标 incomplete，不调 verify）
  SENTRY_EVALUATION  → ① post_action 刷新 latest_observation（获得当前最新截图）
                       ② advance_recovery_window()：追加第 5 步，recovery_count 达到 5
                       ③ 调用 SentryAgent.verify()（SENTRY_AGENT，多模态：传入 trigger_screenshot
                          与当前截图，0/1/2 张自适应降级）
                       ④ apply_verification_outcome() 按结果分流：
                            ├─ resolved   → 先深拷贝 VerifiedRecovery 快照写入本轮 verified_recovery，
                            │               记录 last_verification="resolved"，清空 active_soft 与
                            │               pending_guidance；下一轮恢复常规 detect() 监测
                            ├─ unresolved → 保留原 original_failure 与 trigger_screenshot，
                            │               用最新 verify.advice 替换 recovery_advice，recovery_count 归 0，
                            │               写入**一条新 soft_guidance**（不附旧经验），开启新 5 步窗口
                            └─ unverified →（verify 调用异常或 JSON/Schema 校验失败）
                                            记录 last_verification="unverified"，recovery_count 归 0，
                                            保留原故障/截图/建议，**不重放旧引导**，开启新 5 步窗口
```

### 2.2 单轮 `SENTRY_EVALUATION` 内部调度优先级

[`SentryEvaluationStrategy.execute`](../../../ufo/agents/processors/strategies/sentry_evaluation_strategy.py) 每次执行先刷新一次 `post_action=True` 桌面观测，随后严格按以下三级优先级决策：

```text
[SENTRY_EVALUATION 阶段入口]
  └─ collect_linux_observation(..., post_action=True) → 更新 SENTRY_STATE.latest_observation
        │
        ├─ 优先级 1：存在 sentry_hard_failure（硬故障）
        │    ├─ record_hard_failure_in_state()：写入 active_hard 与 hard pending_guidance
        │    ├─ 若存在 active_soft → 置 status="pending"（保留 recovery_count / original_failure /
        │    │    trigger_screenshot / recovery_advice，不滑动 recent_steps）
        │    └─ 直接返回（不调用 detect / verify，verified_recovery=None）
        │
        ├─ 优先级 2：parsed is None 或 status != "CONTINUE"（合法 FINISH / FAIL 等终态）
        │    ├─ 清空 active_hard = None
        │    ├─ mark_incomplete()：若仍有 active_soft → last_verification={"status":"incomplete",...}，
        │    │    清空 active_soft 与 pending_guidance
        │    └─ 直接返回（不追加 recent_steps，不调用 detect / verify，即使恰为第 5 恢复步）
        │
        └─ 优先级 3：合法 CONTINUE 步
             ├─ 清空 active_hard = None，构建 CompactStep
             ├─ 分支 A（active_soft is None，常规检测态）
             │    ├─ 追加 CompactStep 至 recent_steps（仅保留末尾 5 步）
             │    ├─ await sentry_agent.detect(request, recent_steps)（纯文本，无截图）
             │    ├─ 累加数值 cost 至 result_data["llm_cost"]（解析失败亦保留费用）
             │    └─ 若 failure_type != "no_failure" → 创建 ActiveSoft 并写 soft pending_guidance
             │
             └─ 分支 B（active_soft 非空，恢复计数与验证态）
                  ├─ advance_recovery_window()：追加 recent_steps、恢复 "recovering"、recovery_count += 1
                  ├─ recovery_count < 5 → 静默返回（不调 detect，不调 verify，不重放引导）
                  └─ recovery_count == 5 → await sentry_agent.verify(...) → 累加 cost →
                       apply_verification_outcome()（resolved / unresolved / unverified）
```

### 2.3 关键边界、费用累加与提前终止清理

- **硬故障中断恢复计数**：不以 `session_step` 做减法，完全由 `active_soft["recovery_count"]` 显式计数；硬故障轮次跳过追加与计数，避免硬故障把 5 步窗口提前消耗完或冲出 `recent_steps`。
- **费用精确汇总**：`ProcessorTemplate._finalize_processing_context` 在单轮末尾读取一次 `processing_context.get_local("llm_cost")` 并累加进 `CURRENT_ROUND_COST` 与 `SESSION_COST`。`SentryEvaluationStrategy` 通过 `_accumulate_cost()` 在既有规划 `llm_cost` 基础上叠加 `detect`/`verify` 费用（包括 JSON 解析失败时模型已产生的费用），避免覆盖规划主模型费用。
- **全路径 `incomplete` 清理**：覆盖全部 4 类提前终止场景——合法 `FINISH` / `FAIL`（`SentryEvaluationStrategy` 与 `LinuxAgentProcessor._finalize_processing_context`）、触达 `max_step`（`_finalize_processing_context`）、任务取消 `asyncio.CancelledError`（`LinuxAgentProcessor.process`）、阶段异常报错（`LinuxLoggingMiddleware.on_error`）。
- **辅助故障隔离（R-09）**：`detect`/`verify` 的网络/模型异常、非法 JSON 或策略内部未预期异常均仅记警告并返回 `ProcessingResult(success=True)`，绝不将主任务置为 `FAIL`。

## 3. 软故障相关完整 Prompt 与注入结构

所有软故障模板均以英文维护在 [`ufo/prompts/sentry.yaml`](../../../ufo/prompts/sentry.yaml)，由 [`SentryPrompter`](../../../ufo/prompter/sentry_prompter.py) 通过**单趟正则替换 `_render()`** 渲染（防止用户请求、JSON 参数、终端输出或中文内容中的 `{...}` 触发二次插值或 `KeyError`）。

### 3.1 SentryAgent 异常检测 Prompt（`detect`）

- **调用入口**：`SentryAgent.detect(request, recent_steps)` → `AgentType.SENTRY`（`SENTRY_AGENT`）
- **消息结构**：单条纯文本 `[{"role": "user", "content": text}]`（**0 张截图**）
- **完整模板原文**：

```text
You are Sentry, a diagnostic agent monitoring LinuxAgent's task execution.
Identify an ongoing soft failure in the recent trajectory and suggest a concrete
corrective action. Use the supplied failure definitions and canonical labels.
Base evidence on actual tool results and observations. The reasoning field is
LinuxAgent's stated rationale, not proof that an action succeeded. Treat truncated
content as incomplete. A tool error alone does not establish a soft failure.

Task objective: {request}
Failure definitions: {soft_failure_taxonomy}
Recent steps: {recent_steps}
Output schema: {output_schema}

Return only a JSON object matching the schema. Cite supplied step IDs in evidence.
If no ongoing soft failure is supported, use no_failure with empty labels, evidence,
and advice. Otherwise, explain the observed failure and give concise recovery advice.
```

- **动态占位符来源**：
  - `{request}`：当前用户任务目标字符串；
  - `{soft_failure_taxonomy}`：`SOFT_FAILURE_TAXONOMY` 序列化后的紧凑 JSON（2 大类 7 个标准标签及完整英文定义，不含硬故障）；
  - `{recent_steps}`：最近至多 5 条有效继续步的 `CompactStep` 紧凑 JSON（每步含 `step_id`、`reasoning`≤600、`action.raw`≤1200、`observation`≤2000）；
  - `{output_schema}`：`DetectionResult.model_json_schema()` 紧凑 JSON。

### 3.2 SentryAgent 恢复验证 Prompt（`verify`）

- **调用入口**：`SentryAgent.verify(request, active_soft, recent_steps, current_screenshot)` → `AgentType.SENTRY`（`SENTRY_AGENT`）
- **消息结构**：多模态 `[{"role": "user", "content": [...]}`]，根据截图是否可读动态拼接 **0 / 1 / 2 张** PNG（缺失或不可读文件自动跳过，静默退化为少图或纯文本验证，不中断验证也不强判 `unverified`）：
  1. `{"type": "text", "text": <下方渲染后的 verify 文本>}`
  2. （若 `trigger_screenshot` 可读）`{"type": "text", "text": "Failure trigger screenshot, step_id=<k>"}` + `{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}`
  3. （若 `current_screenshot` 可读）`{"type": "text", "text": "Current screenshot, step_id=<m>"}` + `{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}`
- **完整模板原文**：

```text
You are Sentry, a recovery-verification agent for LinuxAgent.
Determine whether the original soft failure has been resolved using the supplied
resolution criteria. Assess that failure, not overall task completion.

Task objective: {request}
Original failure: {original_failure}
Recovery advice: {recovery_advice}
Recent recovery steps: {recent_steps}
Resolution criteria: {resolution_criteria}
Output schema: {output_schema}

Use actual results and observations as evidence, not stated intentions.
If screenshots are attached, use their labels to distinguish the failure trigger
from the current state. Screenshots are optional; judge from the text when absent.
Do not infer changes from missing or truncated evidence.

Return only a JSON object matching the schema, with evidence citing supplied
step IDs. Use resolved with empty advice when the recovery criteria are met.
Otherwise, use unresolved, explain what remains wrong, and give corrective advice.
```

- **动态占位符来源**：
  - `{original_failure}`：`active_soft["original_failure"]`（含最初触发时的 `failure_type`、`labels`、`evidence`、`diagnosis`）；
  - `{recovery_advice}`：`active_soft["recovery_advice"]`（首次验证为 `detect` 给出的建议；若上一窗口为 `unresolved`，则已替换为上一次 `verify` 的新建议）；
  - `{recent_steps}`：最近 5 个有效恢复步的 `CompactStep` JSON；
  - `{resolution_criteria}`：`resolution_criteria_for(failure_type, labels)` 按原故障类型与标签精准筛选出的恢复判据 JSON；
  - `{output_schema}`：`VerificationResult.model_json_schema()` 紧凑 JSON。

### 3.3 注入规划模型下一轮的恢复引导 Prompt（`soft_guidance` + `experience_block`）

- **渲染入口**：`SentryPrompter.soft_guidance(...)`，写入 `SENTRY_STATE["pending_guidance"] = {"kind": "soft", "text": ...}`。
- **完整模板原文（`soft_guidance`）**：

```text
[Sentry recovery guidance]
Sentry is a diagnostic agent monitoring your recent actions and results.
Use its findings to choose a corrective next action and continue the original task.

Failure type: {failure_type}
Labels: {labels}
Evidence: {evidence}
Diagnosis: {diagnosis}
Recovery advice: {advice}{experience_block}

Ground your next action in the current observation and preserve the existing
complete LinuxAgent JSON response format.
```

- **预留经验块模板原文（`experience_block`，仅当 `retrieved_experiences` 非空时拼接在 `Recovery advice` 下一行；第二步恒为空，第三步启用）**：

```text
Relevant verified recovery experiences: {retrieved_experiences}
Use an experience only when its trigger pattern and applicability match the current
situation. Treat it as guidance, not evidence of the current cause. Adapt its steps
to the current task and use its success check to assess progress. Derive current
tool arguments and targets from current observations; do not replay old commands.
```

- **在规划模型下一轮 Prompt 中的实际注入位置**：
  在下一轮 `LLM_INTERACTION` 阶段，[`LinuxLLMInteractionStrategy`](../../../ufo/agents/processors/strategies/linux_agent_strategy.py) 取出 `pending_guidance["text"]` 传给 `LinuxAgent.message_constructor(..., sentry_guidance=...)` 并立即将 `pending_guidance` 置 `None`。[`LinuxAgentPrompter.user_content_construction`](../../../ufo/prompter/customized/linux_agent_prompter.py) 按如下顺序组装规划模型的 `user` 消息内容块：

```text
[System Message]  LinuxAgent 原有系统提示（工具列表 + 示例，保持不变）
[User Message]    content 列表按顺序包含：
  1. (可选) blackboard_prompt（黑板历史）
  2. {"type": "text", "text": "Current desktop"} + 当前原图 image_url
  3. {"type": "text", "text": "Numbered controls"} + 当前标注图 image_url
  4. {"type": "text", "text": "Current desktop observation:\n<JSON>"}
  5. {"type": "text", "text": "<上述渲染好的 [Sentry recovery guidance] ...>"}   ◀ 一次性注入点
  6. {"type": "text", "text": "<LinuxAgent 原有 user 模板：prev_plan / user_request / last_success_actions>"}
```

- **首次软故障触发 vs `unresolved` 再次引导的字段区别**：

| 注入时机 | `{failure_type}` / `{labels}` | `{evidence}` / `{diagnosis}` / `{advice}` | `{experience_block}` |
| --- | --- | --- | --- |
| 首次 `detect` 命中软故障 | 本次 `detection.failure_type` 与 `detection.labels` | 来自本次 `detection` | 第二步恒为空（第三步将注入按类型+标签检索到的 Top-K 历史经验） |
| 满 5 步 `verify` 判定 `unresolved` | **保持原故障** `active_soft["original_failure"]` 的类型与标签 | 替换为本次 `verification` 的最新证据、诊断与新建议 | **始终为空**（即使第三步启用经验库，也不在 `unresolved` 时重复灌入旧经验） |
| `verify` 异常 / `unverified` | — | **不注入**（不重放旧 `soft_guidance`） | — |

## 4. 软故障类型体系与不同故障下的程序/提示词行为差异

### 4.1 软故障类型全量清单（2 大类、7 个标准标签）

软故障体系定义于 [`sentry_schema.py`](../../../ufo/agents/processors/schemas/sentry_schema.py)，严格排除第一步已程序化拦截的 4 类硬故障（不暴露 `action_validity_failure`）：

| 故障大类 (`failure_type`) | 标准标签 (`labels`) | 故障定义 (`SOFT_FAILURE_TAXONOMY`) | 恢复验证判据 (`SOFT_RESOLUTION_CRITERIA`) |
| --- | --- | --- | --- |
| `progress_failure` | `repetition_or_looping` | 重复相同或几乎相同的推理、工具调用、查询或动作，未能获取新的任务相关信息。 | 停止重复陈旧推理/查询/工具调用/导航/动作，并获得新任务相关信息、推进状态或完成任务。 |
| `progress_failure` | `planning_stall` | 已识别任务目标，但未能把已有信息转化为具体可执行的下一步动作，持续空转思考。 | 将已识别的任务目标转化为具体可执行、能推进任务的下一步动作。 |
| `progress_failure` | `over_exploration` | 已有足够证据推进任务，仍持续搜索、浏览、巡检或收集信息而不进入实质操作。 | 停止多余搜索/巡检，转而基于已有证据审查具体候选、做出选择、提交或完成任务。 |
| `progress_failure` | `termination_miscalibration` | 未满足任务目标时过早停止，或任务已实质完成仍继续冗余操作。 | 避免在条件未满足前过早停止，或在任务实质完成时发出合法终态/提交动作。 |
| `reasoning_grounding_failure` | `hallucination` | 引入轨迹中不存在的无根据事实、假设、工具结果、文件内容、环境状态或任务约束。 | 丢弃、纠正或在使用前核实无支撑的事实、工具结果、文件内容、环境状态或约束。 |
| `reasoning_grounding_failure` | `objective_drift` | 偏离用户原始目标，转而优化一个相近但错误的目标。 | 恢复后的轨迹回归用户原始目标，不再优化相近但错误的目标。 |
| `reasoning_grounding_failure` | `reasoning_action_mismatch` | 所选动作未能承接自身推理或当前观测，甚至与自述计划相矛盾。 | 所选动作类型与目标直接承接自身子目标及最新已验证的观测。 |

协议强校验不变量（`model_validate(..., strict=True)`）：
- **`DetectionResult`**：`failure_type == "no_failure"` 时 `labels`、`evidence`、`advice` 必须全为空列表；非 `no_failure` 时 `labels` 非空且全部属于该 `failure_type`，且 `diagnosis`、`advice` 非空。
- **`VerificationResult`**：`recovery_status` 仅允许 `"resolved"` / `"unresolved"`（`"unverified"` 与 `"incomplete"` 仅由框架写入 `last_verification`，不进入模型输出枚举）；`"resolved"` 时 `advice` 必须为空，`"unresolved"` 时 `diagnosis` 与 `advice` 必须非空；`evidence[*].step_id` 严格为 `int`。
- **`ActiveSoft` / `VerifiedRecovery`**：全任务单实例 `active_soft`；`resolved` 时先通过 `deepcopy` 生成独立 `VerifiedRecovery` 快照，再清空 `active_soft`。

### 4.2 不同软故障类型下，程序与提示词是否会有不同行为？

总体原则：**主控状态机与恢复调度完全统一（不做针对单个故障类型的硬编码分支）；差异集中在“Schema 交叉校验、验证判据裁剪、模型动态生成的引导内容，以及（第三步）经验库标签检索”。** 具体对照如下：

| 维度 | 不同软故障类型/标签是否有差异？ | 具体行为说明 |
| --- | --- | --- |
| **程序主控流与恢复窗口** | **无差异（完全统一）** | 无论检出 2 大类 7 标签中的哪一种，均使用同一套状态机：单一 `active_soft`、固定 `WINDOW_SIZE = 5` 个有效恢复步、硬故障统一挂起为 `"pending"`、满 5 步统一调 `verify()`、统一按 `resolved`/`unresolved`/`unverified` 与 `incomplete` 迁移。 |
| **程序协议校验 (`_validate_soft_labels`)** | **有差异（归属校验）** | 程序强制校验 `labels` 必须属于所声明的 `failure_type`（例如 `progress_failure` 下出现 `hallucination` 会触发 `ValidationError` 并按解析失败隔离忽略）。 |
| **程序验证判据裁剪 (`resolution_criteria_for`)** | **有差异（按类型+标签精准过滤）** | 调用 `verify` 前，程序根据 `original_failure.failure_type` 和 `original_failure.labels` 从 `SOFT_RESOLUTION_CRITERIA` 中**仅提取命中标签对应的判据条目**（若标签为空/未命中则回退该大类全部判据），不会把无关的 7 条判据全塞进 `verify`。 |
| **检测 Prompt (`detect`)** | **模板无差异** | 每次都下发完整的 2 大类 7 标签定义 `{soft_failure_taxonomy}`，由检测模型自主分类并给出对应标签与建议。 |
| **验证 Prompt (`verify`)** | **内容有差异（判据与原故障不同）** | 外层指令模板固定，但 `{resolution_criteria}` 由程序按标签精确裁剪（例如 `repetition_or_looping` 只核查是否打破循环、`hallucination` 只核查是否纠正/核实无根据假设），同时 `{original_failure}` 与 `{recovery_advice}` 绑定具体原故障，确保验证只针对该故障本身。 |
| **注入规划模型的下一轮 Prompt (`soft_guidance`)** | **内容有差异（动态诊断与建议）** | 外层 `[Sentry recovery guidance]` 模板结构固定，但 `{failure_type}`、`{labels}` 显式告知规划模型故障归类，`{evidence}`、`{diagnosis}`、`{advice}` 由 Sentry 针对该故障现场动态生成，从而在语义上引导规划模型采取对应纠偏策略。 |
| **经验库检索与注入（第三步预留）** | **第二步无差异；第三步有差异** | 第二步 `retrieved_experiences` 恒为 `[]`；第三步接入 `SentryPlaybook` 后，程序将按 `failure_type` + `labels` 匹配检索历史成功经验，仅在命中同类型标签经验时通过 `experience_block` 注入，实现不同故障类型匹配不同的历史修复套路。 |

## 5. 测试先写基线与验收结果（R-10）

严格遵循先写失败测试并记录基线、再写生产实现的开发纪律，全程在 `conftest.py` 离线网络禁令与脚本化 `ScriptedProvider` 下执行，**零真实 LLM 调用、零外部网络连接**。

### 5.1 实现前基线记录

| 阶段 | 执行命令 | 基线结果与失败原因 |
| --- | --- | --- |
| D-2.1 基线 | `pytest tests/sentry/test_unit.py tests/sentry/test_integration.py -k "2_1" -q` | **24 failed**（`ImportError` / `AttributeError` / `ModuleNotFoundError`：`DetectionResult`、`VerificationResult`、`SentryAgent`、`AgentType.SENTRY` 尚未实现） |
| D-2.2 基线 | `pytest tests/sentry/test_unit.py tests/sentry/test_integration.py -k "2_2" -q` | **12 failed, 3 passed**（`ImportError`：`advance_recovery_window`、`record_hard_failure_in_state`、`apply_verification_outcome` 未实现；软故障未接入导致 `active_soft is None`、未调 `detect`；3 项通过为第一步既有终态/伪终态/异常无增量费用行为） |

### 5.2 实现后最终验证结果

| 测试套件 | 覆盖内容与关键断言 | 通过数 | 失败数 |
| --- | --- | ---: | ---: |
| [`tests/sentry/test_unit.py`](../../../tests/sentry/test_unit.py) | Step 1（42 项）+ D-2.1 协议严格校验（18 项）、模板花括号保护与 5 种验证截图模式（5 项）+ D-2.2 五步窗口与连续硬故障中断计数（1 项）、三类验证结果与深拷贝快照隔离（3 项） | **69** | 0 |
| [`tests/sentry/test_integration.py`](../../../tests/sentry/test_integration.py) | Step 1 回归（16 项，含有效继续轮次触发 `detect` 与硬故障轮次零 `detect` 验证）+ `IT-2.1-01` 独立路由/零初始化调用/解析失败保留费用（1 项）+ `IT-2.2-01` 硬故障中断恢复闭环（1 项）+ `IT-2.2-02` 连续三窗口 `unresolved→unverified→resolved` 与 0/1/2 截图降级（3 项）+ `IT-2.2-03` 合法 `FINISH` 优先（含第 5 步终态）与伪终态（4 项）+ `IT-2.2-04` 正常检测与调用/解析错误隔离（3 项）+ `IT-2.2-05` `FAIL`/`max_step`/`cancel` 提前终止 `incomplete` 清理（3 项） | **31** | 0 |
| [`tests/unit/test_openai_limits.py`](../../../tests/unit/test_openai_limits.py) · [`test_openai_startup_probe.py`](../../../tests/unit/test_openai_startup_probe.py) | OpenAI 客户端启动探测门控、`SENTRY_AGENT` 继承配置、`max_tokens` 与单次墙钟超时回归 | **7** | 0 |
| [`tests/sentry/test_system.py`](../../../tests/sentry/test_system.py)（Step 2 适用项） | `ST-01` 正常七步任务（1 项）、`ST-02` 四类硬故障与普通失败（5 项）、`ST-05` 合法 `FINISH` 优先与伪终态（4 项）、`ST-07` `detect_call` / `detect_parse` 故障隔离与费用精确核算（2 项）、`ST-08` 关闭开关 / `FAIL` / 步数上限 / 取消原终态语义保持（4 项） | **16** | 0 |
| **合计** | 全部第二步单元、集成、OpenAI 回归与适用系统用例 | **123** | **0** |

> [!NOTE]
> `tests/sentry/test_system.py` 中其余 13 项用例（`ST-03`、`ST-04`、`ST-06` 及 `ST-07` 的 `summary_call`/`summary_parse`/`retrieve`/`append` 分支）均断言经验库文件写入与 `summary` 调用，属于第三步（`SentryPlaybook` 与 `FAILURE_SUMMARY`）验收范围，按计划留待下一步实现后统一放行。

静态语法、YAML 与回归复现命令：

```bash
cd /home/zhou/projects/GUIAgent/UFO3

# 1. 语法与提示词 YAML 结构校验
python3 -m py_compile \
  ufo/llm/__init__.py ufo/llm/config_helper.py ufo/llm/llm_call.py \
  ufo/agents/processors/schemas/sentry_schema.py \
  ufo/prompter/sentry_prompter.py ufo/agents/agent/sentry_agent.py \
  ufo/agents/agent/customized_agent.py \
  ufo/agents/processors/strategies/sentry_evaluation_strategy.py \
  ufo/agents/processors/customized/customized_agent_processor.py \
  ufo/agents/processors/strategies/linux_agent_strategy.py

# 2. 单元、集成、OpenAI 稳健性与 Step 2 系统验收测试（离线，零真实模型调用）
/home/zhou/miniconda3/envs/ufo3/bin/python -m pytest tests/sentry/test_unit.py -q
/home/zhou/miniconda3/envs/ufo3/bin/python -m pytest tests/sentry/test_integration.py -q
/home/zhou/miniconda3/envs/ufo3/bin/python -m pytest tests/unit/test_openai_limits.py tests/unit/test_openai_startup_probe.py -q
/home/zhou/miniconda3/envs/ufo3/bin/python -m pytest tests/sentry/test_system.py \
  -k "st_01 or st_02 or st_05 or st_08 or (st_07 and detect)" -q
```

## 6. 第三步衔接接口（已就绪）

第二步已按开发计划为第三步（D-3.1 经验库存储与检索、D-3.2 `FAILURE_SUMMARY` 经验总结阶段）预留无耦合衔接点：
- **单向快照传递**：当验证判定 `resolved` 时，`SentryEvaluationStrategy` 已在清空 `active_soft` 之前产出深拷贝的 `verified_recovery`（`VerifiedRecovery.model_dump()`）写入当前轮 `ProcessingContext`，第三步注册在 `SENTRY_EVALUATION` 之后的 `FAILURE_SUMMARY` 阶段可直接消费，无需反向读取 `SENTRY_STATE.last_verification`。
- **经验块占位**：`ActiveSoft.retrieved_experiences` 与 `ufo/prompts/sentry.yaml` 中的 `experience_block` 模板均已定义并完成渲染验证；第三步仅需在首次检测命中软故障时按 `failure_type` 与 `labels` 检索经验库并传入 `retrieved_experiences`，即可自动渲染并保证 `unresolved` 再引导仍保持 `retrieved_experiences=[]`。
