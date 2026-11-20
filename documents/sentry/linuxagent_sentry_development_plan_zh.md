# LinuxAgent Sentry 技术路线与开发步骤

配套文档：[PRD](linuxagent_sentry_prd_zh.md) · [规则约束](linuxagent_sentry_constraints_zh.md) · [测试案例](linuxagent_sentry_test_cases_zh.md)。按本文件修改源码，按测试案例执行先测后写；运行规则遵守 R-01 至 R-10。

## 1. 技术路线

采用 Linux Processor 内的旁路检查与一次性提示，不新增规划循环。完整阶段顺序为 `ACTION_EXECUTION → SENTRY_EVALUATION → FAILURE_SUMMARY → MEMORY_UPDATE`。硬检查在响应解析／动作执行入口收集错误，由 SentryEvaluation 统一调度；阶段继续用 success=True 表示，不能被 middleware 误判为任务失败。

| 模块 | 职责 |
|---|---|
| SentryHardGuard | 程序检查四类硬故障并生成固定提示 |
| SentryEvaluationStrategy | 执行后观测、五步窗口、软事件调度、检索、提示排队和验证快照 |
| SentryAgent | 轻量 async detect／verify／summarize_failure；不执行任务工具、不注册 AgentFactory；构造不请求模型 |
| SentryPlaybook | JSON 读写、按标签检索，不调用模型 |
| FailureSummaryStrategy | 消费本轮成功快照，总结并落盘 |
| 共享 Context／local context | 前者保存任务内 SENTRY_STATE，后者保存本轮 verified_recovery |
| LinuxAgentPrompter | 下一轮使用并消费 pending_guidance，复用完整观测 |

SENTRY_AGENT 使用独立路由，连接配置默认继承 APP_AGENT 并允许覆盖；补齐后沿用 API URL 规范化。现有同步模型调用在线程执行并 await；检测、验证和总结共用该路由，发送图片时使用支持视觉输入的配置。配置项为 ENABLED、PROMPT、PLAYBOOK_PATH、PLAYBOOK_TOP_K；默认值见 R-01、R-08。

附录 A 定义任务状态，附录 B 定义模型响应和经验协议，附录 C 保存完整英文模板。参考相邻 Sentry 项目的 taxonomy、detector、verifier、updater 和 playbook，不直接移植其任务执行流程。

## 2. 开发顺序与测试入口

保持四个大步骤；下表中的 D 编号是需要独立验证的小步。开始实现前先按测试案例文档创建 `tests/sentry/conftest.py`、`test_unit.py`、`test_integration.py` 和 `test_system.py`，准备每小步的测试及最终 PRD 系统场景。每小步先运行对应测试记录基线／预期失败，再开发至通过。无需等待所有功能完成才编写系统测试。

### 步骤 1：基础设施与硬故障纠错

#### a. 开发目标

覆盖 FR-01、FR-02、FR-03，建立任务状态、观测与轨迹、程序纠错及下一轮反馈通路。

#### b. 覆盖范围

源码路径均相对 UFO3，定位以类／函数名为准：

| 文件／位置 | 修改要求 |
|---|---|
| `config/ufo/agents.yaml`、`config/config_loader.py::_apply_legacy_transforms`、`config/config_schemas.py::UFOConfig/from_dict` | 增加 SENTRY_AGENT 配置、开关、模板路径和 playbook 参数；连接配置继承 APP_AGENT 并允许覆盖 |
| `ufo/module/context.py::ContextNames/default_value/type`；`ufo/module/sessions/platform_session.py::LinuxBaseSession.reset` | 增加独立任务字典 SENTRY_STATE 及重置逻辑 |
| 新增 `ufo/agents/processors/schemas/sentry_schema.py` | 定义 CompactStep、HardFailure 及软故障基础协议，字段见附录 A—B |
| `ufo/agents/processors/context/processing_context.py::ProcessingPhase`；`ufo/agents/processors/customized/customized_agent_processor.py::LinuxAgentProcessor._setup_strategies` | 增加 SENTRY_EVALUATION，仅在 Linux 且启用时注册 |
| 新增 `ufo/agents/processors/strategies/sentry_evaluation_strategy.py`、`sentry_hard_guard.py` | 实现阶段骨架、统一观测 helper、轨迹构造和确定性硬故障检查 |
| `ufo/agents/processors/strategies/linux_agent_strategy.py` 中的 Collection／LLM／Action 策略；新增 LinuxMemoryUpdateStrategy | 接入缓存、拆分原始响应与解析、拦截非法动作、处理缺失 parsed_response 的记忆路径 |
| `ufo/agents/agent/customized_agent.py::LinuxAgent.message_constructor`；`ufo/prompter/customized/linux_agent_prompter.py`；`ufo/prompts/third_party/linux_agent.yaml` | 透传一次性 sentry_guidance，复用缓存观测，修正旧的解析失败／截图描述 |
| 新增 `ufo/prompter/sentry_prompter.py`、`ufo/prompts/sentry.yaml` | 实现附录 C.3 的英文硬故障固定模板及渲染 |

#### c. 小步与实现细节

| 小步 | 实现内容 | 先行单元测试 | 先行集成测试 |
|---|---|---|---|
| D-1.1 配置与任务状态 | 增加配置及路由准备、独立 SENTRY_STATE 初始化／reset、ProcessingPhase 和 Linux 专用阶段骨架；按附录 A.1 管理任务标识 | UT-1.1-01、UT-1.1-02 | IT-1.1-01 |
| D-1.2 观测与紧凑轨迹 | 提取统一观测 helper，复用当前采集日志输出；构造附录 A.2 的 CompactStep 和 A.5 的整组缓存；暂不调用软检测 | UT-1.2-01、UT-1.2-02 | IT-1.2-01 |
| D-1.3 硬故障纠错 | 拆分 raw_response／cost 获取与解析，保留错误原文；执行前合法性检查及执行后明确拒绝归类；按 R-02 跳过非法执行／缺失 parsed_response 的记忆更新，清除伪 result；渲染附录 C.3 并消费一次提示 | UT-1.3-01、UT-1.3-02 | IT-1.3-01、IT-1.3-02、IT-1.3-03 |

D-1.2 的压缩只作用于 Sentry 副本，真实工具参数和原任务结果保持完整。D-1.3 仅检查模型负责的参数；普通工具失败继续通过实际结果反馈给规划模型。当前步骤不调用 Sentry LLM。

#### d. 交付要求与验证标准

依次执行上述小步的 UT／IT，具体输入和断言见测试案例文档第 3 节。交付可关闭的阶段骨架、正确隔离的任务状态、观测缓存及两轮硬故障纠错链路。对应 UT／IT 全部通过后进入步骤 2；只通过 schema 单测不能替代真实 Processor 组合测试。

#### e. 评审要求

核对四类硬错误和普通工具失败的边界；检查 middleware 不误报 FAIL、raw_response／cost 保留、观测不串批、状态不串任务、提示只用一次。确认未扩大公共流程修改。

### 步骤 2：软故障检测与五步恢复

#### a. 开发目标

覆盖 FR-04、FR-05、FR-06，完成 Sentry 模型调用、单一软事件、硬故障挂起、五步验证和合法终态放行。

#### b. 覆盖范围

依赖步骤 1：

| 文件／位置 | 修改要求 |
|---|---|
| 新增 `ufo/agents/agent/sentry_agent.py` | 实现轻量 async detect／verify，不执行任务工具，不注册 AgentFactory |
| `ufo/llm/__init__.py::AgentType`、`ufo/llm/config_helper.py::get_agent_config`、`ufo/llm/llm_call.py::get_completions` | 增加独立 SENTRY 路由，复用现有 LLM 层 |
| `ufo/agents/agent/customized_agent.py::LinuxAgent.__init__` | 启用时创建轻量 SentryAgent；构造本身不请求模型 |
| `sentry_schema.py`、`sentry_prompter.py`、`sentry.yaml` | 补齐分类、检测／验证响应和英文检测、验证、软故障注入模板 |
| `sentry_evaluation_strategy.py`；LinuxAgentProcessor 的终止清理位置 | 实现检测、窗口、软事件、恢复计数、验证、verified_recovery 交接和 incomplete 清理 |

#### c. 小步与实现细节

| 小步 | 实现内容 | 先行单元测试 | 先行集成测试 |
|---|---|---|---|
| D-2.1 模型接口和模板 | 实现独立 SENTRY 路由、async detect／verify、响应解析及已返回成本累加；按附录 B.1、C.1／C.2／C.4 构造请求，检测零图、验证图片可选 | UT-2.1-01、UT-2.1-02 | IT-2.1-01 |
| D-2.2 软事件与恢复调度 | 先处理硬故障和原终态，再更新窗口；无事件时检测并建 ActiveSoft，建议排队一次；有事件时仅累计有效轮次，满五步验证；resolved 深拷贝本轮快照，其他结果按 R-03；终止按 R-04 | UT-2.2-01、UT-2.2-02 | IT-2.2-01、IT-2.2-02、IT-2.2-03、IT-2.2-04 |

active_soft 字段见附录 A.3，当前步骤 retrieved_experiences 为空。硬故障轮次不进入窗口，纠错通过的非终态轮次可计入原恢复窗口；不得用 session_step 相减计数。生成附录 A.6 的 verified_recovery 后再清除事件，用 ProcessingResult.data 交给 local context；总结在步骤 3 接入。

#### d. 交付要求与验证标准

通过本步全部 UT／IT。证明恢复期间无新检测，硬故障不重置计数，五个有效轮次仅触发一次验证，FINISH 优先放行，缺图仍验证，快照与已清除事件无可变引用耦合。记录模型请求、调用次数、状态和已返回成本的断言结果。

#### e. 评审要求

检查事件创建、窗口更新与终态判断顺序；区分模型陈述与执行证据，验证只针对原故障。确认没有新规划循环、图片硬门槛或重复注入。

### 步骤 3：经验积累与复用

#### a. 开发目标

覆盖 FR-07、FR-08、FR-09，实现有效总结落盘和新故障按标签检索复用。

#### b. 覆盖范围

依赖步骤 1—2：

| 文件／位置 | 修改要求 |
|---|---|
| 新增 `ufo/experience/sentry_playbook.py::SentryPlaybook` | 实现 JSON 加载、append、retrieve 和写入保护，独立于现有向量 RAG |
| `sentry_schema.py` | 增加 SentryExperience 及 playbook entry／文件结构 |
| 新增 `ufo/agents/processors/strategies/failure_summary_strategy.py::FailureSummaryStrategy.execute` | 消费本轮 verified_recovery，总结并落盘 |
| `ProcessingPhase`；`LinuxAgentProcessor._setup_strategies` | 在 SENTRY_EVALUATION 与 MEMORY_UPDATE 之间增加 FAILURE_SUMMARY，仅 Linux 且启用时注册 |
| `sentry_agent.py`、`sentry_prompter.py`、`sentry.yaml` | 增加 summarize_failure 和完整英文总结模板，补齐经验注入段 |
| `LinuxAgent.__init__`；`sentry_evaluation_strategy.py` | 创建轻量 playbook 接口，新故障触发后检索并保留事件内经验快照 |

另在 `.gitignore` 忽略默认运行数据目录 `/data/sentry/`。测试统一放在第 2 节规定的 tests/sentry 文件中，经验文件使用临时目录。

#### c. 小步与实现细节

| 小步 | 实现内容 | 先行单元测试 | 先行集成测试 |
|---|---|---|---|
| D-3.1 存储与检索 | 按附录 B.2／B.3 实现 append(entry)、retrieve(failure_type, labels, top_k)，同进程锁、去重、原子替换及确定性排序；文件生命周期遵守 R-08 | UT-3.1-01、UT-3.1-02、UT-3.1-03 | IT-3.1-01 |
| D-3.2 经验总结 | 增加 FAILURE_SUMMARY，消费本轮快照；按附录 C.5 请求总结，按 SentryExperience／原始标签检查输出，程序补元数据并写入；无资格或无有效总结时成功跳过 | UT-3.2-01、UT-3.2-02 | IT-3.2-01、IT-3.2-02 |
| D-3.3 经验注入 | 新诊断成功后检索一次，将匹配项投影为 ExperienceHint 保存到事件；渲染 C.4 的可选经验段，与新诊断合并排队；无结果／读失败仍保留诊断 | UT-3.3-01 | IT-3.3-01、IT-3.3-02 |

总结只 await 本轮调用，不能按 last_verification 重复触发。retrieved_experiences 是候选建议，不是新修复的执行证据；恢复期间、硬故障解除和 unresolved 后不重新检索或重复发送旧经验。

#### d. 交付要求与验证标准

通过本步全部 UT／IT。交付可重新加载的 JSON 经验文件、只在本轮 resolved 时触发的总结链路，以及诊断加经验的一次性注入。验证文件写入真实发生在临时目录，读写失败不覆盖原文件、不回滚恢复状态。

#### e. 评审要求

检查先快照后清理、总结资格、标签一致性、event_id 去重、锁保护范围和原子替换。审查经验是否抽象有证据的实际修复；确认没有整库注入、第二次模型检索或自动动作回放。

### 步骤 4：兼容性修复与系统验收

#### a. 开发目标

覆盖 FR-01、FR-06、FR-10，并完成全部 PRD 需求的系统测试。验证各模块组合后的异常、成本、任务生命周期及结果兼容性。

#### b. 覆盖范围

复查 LinuxAgentProcessor 阶段注册／finalize、Linux 策略的异常边界、LinuxBaseSession.reset、既有任务终止和结果封装路径，以及新增 Sentry／FailureSummary／playbook 模块。使用现有 `ufo/module/sessions/linux_session.py::LinuxSession` 及其状态机路径驱动系统测试；仅为接入缺陷修改必要位置，不新增测试专用生产功能。

#### c. 小步与实现细节

| 小步 | 实现内容 | 先行单元测试 | 先行集成测试 |
|---|---|---|---|
| D-4.1 异常与成本兼容 | 组合检查新阶段异常边界、middleware、已返回成本累加和阶段顺序；修复接入缺陷，保留原 FAIL 语义 | UT-4.1-01、UT-4.1-02 | IT-4.1-01 |
| D-4.2 生命周期与结果兼容 | 检查任务标识变化／reset、功能关闭、其他平台、原终态／步数上限／取消及结果封装；修复串状态或结果路径问题 | UT-4.2-01、UT-4.2-02 | IT-4.2-01、IT-4.2-02 |

这两个小步的测试仍先于修复编写和运行；现有实现已满足时记录通过，不为了测试增加冗余生产代码。随后运行预先编写的 ST-01 至 ST-08，按 PRD 的 FR 编号逐项验收。系统测试不能直接设置 active_soft 或用假的状态机代替整个应用链路。

#### d. 交付要求与验证标准

本步 UT／IT、最终系统测试和受影响的既有相关测试通过。交付用例 ID、执行命令、结果、未执行项及需求覆盖表；未执行不得记为通过。系统测试发现问题时先补能定位问题的单元／集成回归用例，再修复并重跑受影响测试及对应系统场景。

#### e. 评审要求

核对每个 FR 是否有系统测试证据、每个 D 小步是否有先行 UT／IT；检查功能范围、关键规则、模型隔离和既有修改保留情况。不得把 mock 调度验证表述为真实诊断质量或实际任务成功率评测。

## 附录 A：任务内数据结构

### A.1 SENTRY_STATE：跨轮共享状态

新增 `ContextNames.SENTRY_STATE`，类型为任务内字典。Context 默认值为独立的空字典；首次使用时初始化下列字段。Processor 每轮重新创建，因此这些字段保存在共享 Context，不放在 processor local context。

| 字段 | 类型／初始值 | 内容与生命周期 |
|---|---|---|
| `task_key` | 包含 `session_id`、`round_id`、`request` 的字典 | 标识当前任务；任一项改变或 session reset 时重建任务状态 |
| `recent_steps` | `list[CompactStep] = []` | 按执行顺序保存最多五个有效轮次，新记录在末尾；定义见 A.2 |
| `active_soft` | `ActiveSoft \| None = None` | 唯一活动软事件；结构见 A.3 |
| `active_hard` | `HardFailure \| None = None` | 当前程序检查错误；结构见 A.4，通过同类检查后清除 |
| `pending_guidance` | `{"kind": "hard"或"soft", "text": str} \| None = None` | 下一轮规划使用一次的已渲染提示；加入请求后清空，不写入普通 memory／blackboard |
| `latest_observation` | `ObservationCache \| None = None` | 最新完整观测，供下一轮规划复用；结构见 A.5 |
| `last_verification` | `{"status": str, "reason": str} \| None = None` | `resolved/unresolved/unverified/incomplete` 及简短理由；仅记录状态，不作为总结触发器 |

不向模型发送整个状态字典，不在其中保存模型实例或完整 playbook。

### A.2 CompactStep 与 recent_steps

一步对应一次规划及其工具执行，不按工具数量拆分。记录结构示例：

```json
{
  "step_id": 13,
  "reasoning": "Inspect the current candidates before choosing the next action.",
  "action": {
    "raw": "[{\"function\":\"get_desktop_observation\",\"arguments\":{},\"status\":\"CONTINUE\"}]"
  },
  "observation": "get_desktop_observation: SUCCESS. Active window: Search results. Three candidate rows are visible."
}
```

| 字段 | 类型 | 来源与压缩要求 |
|---|---|---|
| `step_id` | `int` | 原 `session_step`；排除硬故障后允许编号不连续 |
| `reasoning` | `str` | `parsed_response.thought`，最多 600 字符；是规划 JSON 显式给出的行动理由，不读取模型隐藏推理通道 |
| `action.raw` | `str` | 规划工具名、参数和 `action.status` 的紧凑文本，最多 1200 字符；不是待执行的指令，不再解析执行 |
| `observation` | `str` | 实际工具返回状态、退出码、错误及 stdout/stderr 摘录，加上执行后的当前窗口和少量控件 name/role/state，最多 2000 字符 |

`thought` 的解析定义见 `ufo/agents/processors/schemas/response_schema.py::AppAgentResponse`。`observation` 区分成功、失败和未执行；不得使用规划模型声称的 observation 替代执行结果，也不能只保留成功动作。普通工具失败保留反馈，不因此新增硬故障类型。

只压缩 Sentry 输入副本：优先保留工具名、错误和退出码，其余超长内容保留首尾，添加 `[truncated; original_chars=N]`，标记计入字段长度。长度使用模块常量，不调用模型压缩；不修改真实工具参数、普通记忆或最终任务结果。不保存完整规划响应、完整 UI 树或图片。

窗口和计数规则：

| 当前轮情况 | recent_steps | active_soft／recovery_count |
|---|---|---|
| 有硬故障 | 不追加、不滑动 | 已有软事件置 `pending`，保留计数 |
| 通过硬检查但进入原有终态 | 不追加 | 合法 FINISH 直接放行；待验证软事件记 `incomplete` 后清理 |
| 通过硬检查且继续执行，无活动软事件 | 追加当前记录，保留末尾五条，然后 detect | 新故障保存当前记录为 `trigger_step`，计数从 0 开始 |
| 通过硬检查且继续执行，已有软事件 | 追加当前记录，保留末尾五条 | `pending` 恢复为 `recovering`；计数加 1，达到 5 时 verify |

例如第 12 轮触发，第 13、14 轮恢复，第 15 轮硬故障，第 16 轮纠错通过，第 17、18 轮继续，则验证输入为 `[13, 14, 16, 17, 18]`。触发轮不计入恢复五步。无需额外维护 `recovery_steps`；当计数达到 5 时，滑动窗口恰好包含本次恢复窗口的五条记录。

### A.3 ActiveSoft：单一软故障事件

| 字段 | 类型 | 来源／用途 |
|---|---|---|
| `event_id` | `str` | 程序生成 UUID；成功落盘时作为 entry_id |
| `original_failure` | `SoftFailure` | 首次检测的 `failure_type/labels/evidence/diagnosis`；不包含 advice，后续验证不覆盖它 |
| `recovery_advice` | `list[str]` | 首次检测建议；unresolved 后替换为本次验证的新建议 |
| `retrieved_experiences` | `list[ExperienceHint]` | 首次触发后检索的经验投影快照，最多 PLAYBOOK_TOP_K 条；字段见 B.3 |
| `status` | `"recovering" \| "pending"` | 正常恢复／因硬故障挂起 |
| `recovery_count` | `int` | 当前恢复窗口的有效轮次计数，初值 0 |
| `trigger_step` | `CompactStep` | 首次故障触发记录的独立副本，避免滑动窗口移除后丢失 |
| `trigger_screenshot` | `ScreenshotRef \| None` | 首次触发轮执行后原图的引用，缺图为 None；后续窗口不替换 |

`SoftFailure` 的字段类型与 DetectionResult 同名字段一致，`failure_type` 只能是两个软故障类别。同时只保留一个 active_soft，恢复期间不检测新软故障。

验证返回 `resolved`：先生成 A.6 的独立快照，再清除 active_soft。返回 `unresolved`：保留原故障及触发图，替换 recovery_advice，排队一次新建议，计数归零。调用／解析失败：记 `unverified`，保留原故障和建议，计数归零，不重放旧提示。以上重启窗口均继续使用同一个 recent_steps 滑动列表，累计五个新有效轮次后再验证。

硬故障提示优先进入 pending_guidance；挂起和恢复不重放旧软提示。新诊断只注入一次，后续恢复轮次不重复注入身份、建议和经验；unresolved 的新建议可再次注入一次，但不重新检索或附带旧经验。

### A.4 HardFailure：程序错误

结构为 `{"error_type": str, "error_detail": str, "invalid_excerpt": str}`。error_type 仅为规则 R-02 的四类硬错误；详情和必要原文片段由程序提供，供附录 C.3 渲染。检查位置、普通工具失败边界和下一轮纠错语义均遵守 R-02。

### A.5 ObservationCache 与 ScreenshotRef

缓存复用 `LinuxDesktopCollectionStrategy` 现有输出字段，并增加采集轮次：

| 字段 | 类型／内容 |
|---|---|
| `step_id` | `int`，观测采集轮次 |
| `clean_screenshot_path`、`annotated_screenshot_path` | `str`，沿用现有截图保存路径 |
| `clean_screenshot_url`、`annotated_screenshot_url` | `str \| None`，沿用现有图像输入 |
| `desktop_observation` | `dict`，同批窗口、UI 树、控件和 warnings 等元数据 |

首轮无缓存时由 Sentry 观测 helper 初始化，此后每轮执行后更新整组缓存，下一轮 DATA_COLLECTION 复用。采集失败沿用现有空图／空控件处理，不把旧图当作当前观测。允许规划模型主动调用 `get_desktop_observation`，本版允许它与 Sentry 执行后采集重复，缓存以 Sentry 最后一组观测为准。

`ScreenshotRef = {"step_id": int, "path": str}`，引用已有日志中的原图，不新增截图落盘机制。保存 trigger_screenshot 时独立保留路径；验证时用它和最新原图构造图片内容，并标明各自 step_id。检测和总结不发送图片；验证可以有零张、一张或两张原图，缺图直接省略，不因此跳过验证或记为 unverified。标注图仅供 LinuxAgent 规划使用。

### A.6 verified_recovery：本轮总结输入

在 verify 返回 resolved 后、清空 active_soft 前深拷贝下列字段，通过 `ProcessingResult.data["verified_recovery"]` 交给当前 processor 的 FailureSummary。该快照不放入 SENTRY_STATE；每轮初值 None，无成功验证时跳过总结。

| 字段 | 来源 |
|---|---|
| `event_id` | active_soft.event_id |
| `request` | 当前任务目标 |
| `original_failure` | active_soft.original_failure |
| `trigger_step` | active_soft.trigger_step |
| `recovery_advice` | active_soft.recovery_advice |
| `retrieved_experiences` | active_soft.retrieved_experiences |
| `recent_steps` | 最后五个有效恢复轮次的独立副本 |
| `verification` | 本次 resolved 的完整 VerificationResult |

快照不含图片；总结消费后不跨轮保留。多次验证后才恢复时，仅提供原始触发记录和最后一个成功窗口，不累计全部失败窗口。硬故障恢复、unresolved、unverified、incomplete 和直接 FINISH 均不产生此快照。

## 附录 B：模型响应与 Playbook 协议

### B.1 DetectionResult 与 VerificationResult

在 `sentry_schema.py` 定义协议。所有输出字段必填；字段说明、模板及示例用英文，运行时用户请求和工具结果保留原语言。

| 协议 | 字段与类型 |
|---|---|
| `StepEvidence` | `step_id: int`、`detail: str`，引用输入中实际存在的步骤和证据 |
| `DetectionResult` | `failure_type: "no_failure"或两个软类别`；`labels: list[str]`；`evidence: list[StepEvidence]`；`diagnosis: str`；`advice: list[str]` |
| `VerificationResult` | `recovery_status: "resolved"或"unresolved"`；`evidence: list[StepEvidence]`；`diagnosis: str`；`advice: list[str]` |

no_failure 时 labels、evidence、advice 为空列表；检测到软故障时使用对应类别的 canonical labels。resolved 时 advice 为空列表；unresolved 提供后续修复建议。unverified 和 incomplete 是程序状态，不是验证模型的返回选项。

| failure_type | labels |
|---|---|
| `progress_failure` | `repetition_or_looping`、`planning_stall`、`over_exploration`、`termination_miscalibration` |
| `reasoning_grounding_failure` | `hallucination`、`objective_drift`、`reasoning_action_mismatch` |

从相邻 `Sentry/Sentry/taxonomy.py` 复用这两类的英文定义和恢复标准；检测不包含 action_validity_failure。保留完整软标签集，但不据此拦截已通过硬检查的 FINISH。

### B.2 SentryExperience 与持久记录

`SentryExperience` 是总结模型输出，不含存储元数据：

| 字段 | 类型 | 含义 |
|---|---|---|
| `failure_type`、`labels` | `str`、`list[str]` | 原始软故障类别及标签，原样保留 |
| `trigger_pattern` | `str` | 下次可识别的故障现象 |
| `applicability` | `str` | 采用此修复所需的环境／任务条件 |
| `repair_principle` | `str` | 从具体操作抽象出的修复方法 |
| `repair_steps` | `list[str]` | 1—4 个有实际执行证据的操作步骤，以语义角色表达 |
| `success_check` | `str` | 原软故障已解除的可观察信号 |
| `evidence` | `{"step_ids": list[int], "observed_change": str}` | 支持该经验的步骤编号和简短变化，不存完整轨迹 |

总结返回有效对象或 JSON `null`。程序只做 JSON／schema 及原始类别、标签一致性检查，不增加质量评分模型；有效对象补上 `entry_id = event_id` 和 UTC `created_at` 后写入。文件结构示例：

```json
{
  "version": 1,
  "entries": [
    {
      "entry_id": "b08f70b5-7dc7-460d-b046-f5f131dd4477",
      "created_at": "2026-11-19T08:00:00Z",
      "failure_type": "progress_failure",
      "labels": ["repetition_or_looping"],
      "trigger_pattern": "Equivalent searches repeatedly return the same candidates without inspecting any candidate.",
      "applicability": "The current results contain a plausible candidate that can be inspected directly.",
      "repair_principle": "Resolve uncertainty by inspecting an existing candidate before repeating a broad search.",
      "repair_steps": [
        "Select a candidate using the task's distinguishing attributes.",
        "Open its details and compare the observed attributes with the task requirements."
      ],
      "success_check": "Candidate inspection yields new task-relevant evidence and the equivalent-search loop stops.",
      "evidence": {
        "step_ids": [16, 17, 18],
        "observed_change": "The agent opened a candidate, checked its attributes, and continued using new evidence."
      }
    }
  ]
}
```

默认路径 `UFO3/data/sentry/playbook.json`，配置项 `SENTRY_AGENT.PLAYBOOK_PATH`；相对路径按 UFO3 根目录解析。文件跨任务保留，reset 不删除。不存在时视为空库；首次有效写入时创建。同进程按路径锁住完整读改写，重复 entry_id 跳过，使用同目录临时文件原子替换；多进程配置不同路径。损坏或不可读时记录现有日志并跳过，不用空库覆盖。

总结返回 null、调用／解析失败或写盘失败，只跳过本次写入，不回滚恢复状态、不重新计数、不调用模型重试。

### B.3 检索结果与 ExperienceHint

`retrieve(failure_type, labels, top_k)` 只在新软故障诊断成功后调用。程序筛选相同 failure_type 且至少一个标签重合的记录，按标签交集数量降序、同分按追加顺序从新到旧，取 `SENTRY_AGENT.PLAYBOOK_TOP_K`，默认 3。无匹配或读取异常返回空结果，保留当前诊断和建议；不跨标签兜底，不调用检索模型。

将匹配项投影为 `ExperienceHint`：只保留 `trigger_pattern`、`applicability`、`repair_principle`、`repair_steps`、`success_check` 五个字段。该投影用于 active_soft.retrieved_experiences、下一轮规划注入和总结输入，不携带存储元数据、旧任务证据或完整经验库。恢复期间不重新检索，命中经验不跳过规划或五步验证。

## 附录 C：英文 Prompt 模板

将以下模板存入 `ufo/prompts/sentry.yaml`，由 `sentry_prompter.py` 渲染。三个模型调用模板分别用于 detect、verify、summarize_failure；两个反馈模板作为 LinuxAgent 下一轮 user content 的可选段，不替换原规划模板。

结构化占位符用 JSON 序列化。`output_schema` 由对应 Pydantic 协议生成 JSON Schema，字段 description 使用英文；总结 schema 允许 `SentryExperience` 或 null，不含 entry_id／created_at。模板只替换约定的占位符，不再次格式化已注入的 JSON 文本。下列调用条件和字段映射是开发说明，不发送给模型。

### C.1 detect：软故障检测

无活动软事件且通过硬检查的非终态轮次调用。`request` 来自任务目标，`recent_steps` 来自滑动窗口，`soft_failure_taxonomy` 为 B.1 的英文类别／标签定义，`output_schema` 为 DetectionResult。仅文本，无图片。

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

### C.2 verify：验证原软故障是否恢复

recovery_count 达到 5 且本轮未进入终态时调用。`original_failure`、`recovery_advice` 来自 active_soft；`recent_steps` 为当前五步窗口；`resolution_criteria` 为原始类别及标签对应的英文恢复标准；`output_schema` 为 VerificationResult。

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

图片作为独立图像内容附加，不将 URL／base64 填入文本模板。每张图前分别使用英文标识 `Failure trigger screenshot, step_id={step_id}` 或 `Current screenshot, step_id={step_id}`；只有实际存在的图片才添加标识及内容。

### C.3 hard_guidance：程序硬故障反馈

接收者为 LinuxAgent；程序直接渲染，不调用 Sentry 模型。前三项来自 active_hard；`required_format` 使用当前 LinuxAgent 完整响应格式，工具错误时补充相关工具 schema。只提供必要错误片段，不发送完整原始响应。

```text
[Sentry action-validity feedback]
Sentry monitors your actions and results. Its programmatic check found an invalid
response or action. Correct the reported issue in your next response.

Error type: {error_type}
Validation error: {error_detail}
Invalid excerpt: {invalid_excerpt}
Required response format and relevant tool schema: {required_format}

Continue the original task and return a complete LinuxAgent JSON response.
Use valid fields, types, escaping, and closing delimiters. Keep descriptive text
concise while preserving required task results. Return no Markdown or JSON fragments.
Ground tool arguments and targets in the available tools and current observation.
```

### C.4 soft_guidance：诊断与经验注入

接收者为 LinuxAgent。首次触发使用检测结果的类别、标签、证据、诊断和建议；unresolved 时保留原始类别及标签，使用本次验证的 evidence／diagnosis／advice。排队一次并在下一轮使用后清空。

```text
[Sentry recovery guidance]
Sentry is a diagnostic agent monitoring your recent actions and results.
Use its findings to choose a corrective next action and continue the original task.

Failure type: {failure_type}
Labels: {labels}
Evidence: {evidence}
Diagnosis: {diagnosis}
Recovery advice: {advice}
{experience_block}

Ground your next action in the current observation and preserve the existing
complete LinuxAgent JSON response format.
```

只有首次触发且存在匹配经验时，使用下列段落渲染 experience_block；否则为空字符串。retrieved_experiences 仅含 ExperienceHint。

```text
Relevant verified recovery experiences: {retrieved_experiences}
Use an experience only when its trigger pattern and applicability match the current
situation. Treat it as guidance, not evidence of the current cause. Adapt its steps
to the current task and use its success check to assess progress. Derive current
tool arguments and targets from current observations; do not replay old commands.
```

身份说明随一次性干预发送，后续恢复轮次不重复插入本段。硬故障挂起期间只发送硬提示；unresolved 的新建议不附带首次检索的旧经验。

### C.5 summarize_failure：FailureSummary 经验总结

仅消费本轮 verified_recovery，七项输入直接取同名快照字段；output_schema 为允许 null 的 SentryExperience。只有文本，不传截图，不以 last_verification 触发。

```text
You are Sentry's recovery-experience summarizer. Extract one actionable, reusable
repair lesson from a verified soft-failure recovery.

Task objective: {request}
Original failure: {original_failure}
Failure-trigger step: {trigger_step}
Recovery advice: {recovery_advice}
Previously retrieved experiences: {retrieved_experiences}
Executed recovery steps and observations: {recent_steps}
Recovery verification: {verification}
Output schema: {output_schema}

Identify the observed change from the failure pattern to recovered behavior.
Describe when this repair applies, what to change, and how to observe recovery.
Build repair_steps from actions actually executed and supported by results;
advice, reported reasoning, and retrieved experiences are not execution evidence.

Abstract episode-specific names, IDs, coordinates, paths, and URLs into semantic
roles. Preserve conditions and tool or option names essential to the repair.
Give one to four ordered, actionable steps and a concrete success_check for the
original failure. Avoid command transcripts, full task plans, secrets, and vague
advice such as "reason more carefully".

Cite supplied step IDs and the observed change. Do not invent missing history or
claim a unique root cause, single-action causality, or overall task completion
without evidence. A resolved verdict alone is not a reusable lesson.

Return only a JSON object matching the schema, or null if the evidence cannot
support an actionable repair. Copy failure_type and labels exactly from the
original failure. Write descriptive fields in concise English, aiming for at most
1,800 characters of descriptive text.
```
