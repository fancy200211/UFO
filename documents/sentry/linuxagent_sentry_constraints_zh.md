# LinuxAgent Sentry 规则约束文档

配套文档：[PRD](linuxagent_sentry_prd_zh.md) · [技术路线与开发步骤](linuxagent_sentry_development_plan_zh.md) · [测试案例](linuxagent_sentry_test_cases_zh.md)。本文件定义实现和测试共同遵守的规则；需求、字段和测试分别通过编号关联，不另行改变行为语义。

## R-01 开发范围与运行限制

- 只在 `UFO3` 仓库的 `sentry_version` 分支开发。修改前检查工作区，保留已有未提交修改。
- 仅启用 LinuxAgent 的 Sentry 路径，功能默认关闭；不重写公共 Processor 执行算法，不改变其他平台或 AIP 结果格式。
- **禁止任何真实模型调用，包括初始化探测、备用模型，以及启动程序间接触发的请求。** 允许执行 mock 单元、集成和系统测试；构造可能请求模型的对象前替换入口。
- 遵循 MVP：不增加向量库、语义重排、自动动作回放、复杂重试、熔断、评分器或独立故障日志系统。
- 遇到影响功能语义的源码差异、冲突或未定义行为，暂停并提问，不自行扩展故障类别或改变结束条件。

## R-02 硬故障分类与纠错

仅由程序识别以下四类错误，提示也由程序生成，不调用 Sentry 模型：

| 类型 | 检查范围 |
|---|---|
| `invalid_json` | 原始规划响应无法解码为 JSON |
| `invalid_response` | 必需响应字段缺失、类型不正确、动作状态非法或动作列表为空 |
| `invalid_tool_call` | 工具未注册，或模型负责的必需参数缺失／类型非法 |
| `invalid_target` | 当前控件可确定目标无效，或环境明确拒绝非法动作／目标 |

LinuxAgent 的规划响应包含 `observation`、`thought`、`action` 和 `plan`。合法 FINISH 和 FAIL 均可省略顶层 `result`，纠错提示也只展示这四个字段。兼容旧响应中显式提供的文本结果。

复用现有 JSON、Pydantic 和工具 schema；检查 action 非空、状态为 CONTINUE／FINISH／FAIL，允许 function 为空的合法 FINISH。客户端注入字段不当作模型缺参。有明确反馈的普通工具失败、非零退出码、连接和业务错误保留既有结果反馈，不扩展为硬故障。

第 t 轮发现硬故障 → 排队固定提示 → 第 t+1 轮规划纠错 → 按相同程序规则检验。执行前已知非法则跳过工具；执行后明确的合法性拒绝按同类错误处理。仍非法就继续下一轮，不在本轮内重规划。保留原文／错误／已返回成本，清除伪终态 result；以阶段 success=True、任务 CONTINUE 继续。解析失败时成功跳过依赖 parsed_response 的记忆更新，不能被 middleware 转成任务 FAIL。

## R-03 软故障调度与五步窗口

软故障类别及 canonical labels：

| 类别 | 标签 |
|---|---|
| `progress_failure` | `repetition_or_looping`、`planning_stall`、`over_exploration`、`termination_miscalibration` |
| `reasoning_grounding_failure` | `hallucination`、`objective_drift`、`reasoning_action_mismatch` |

沿用相邻 `Sentry/Sentry/taxonomy.py` 的英文定义和恢复标准。

**硬故障优先级最高：其轮次不进入 recent_steps、不增加软恢复计数；已有软事件置 pending，保留原计数。下一轮纠错通过且继续执行时，该轮计入原恢复窗口；不得重新从零计数。** 硬故障轮次仍消耗原 session 步数。

同时只有一个活动软故障。没有硬故障、当前轮非终态且无活动软事件时，才检测新软故障。首次检测可以使用不足五条的窗口；触发轮不计入恢复五步。恢复期间不检测其他软故障。

每个有效规划／执行轮次计一步，不按工具调用数或 session_step 差值计数。累计五步才验证指定原故障，不评价整个任务是否完成。验证结果处理：

| 结果 | 处理 |
|---|---|
| `resolved` | 先深拷贝本轮 verified_recovery，再清除活动软事件，交给 FailureSummary |
| `unresolved` | 保留原故障／触发图，更新建议并排队一次，计数归零重新观察五步 |
| `unverified` | 验证调用／解析异常的程序状态；保留原事件，计数归零重新观察五步，不重放旧建议 |

不保存全部失败窗口，不替换原始触发图，不把图片缺失当作 unverified。

## R-04 终态优先于软检测和验证

**合法 FINISH 通过硬检查后立即放行，包括软恢复期间及恰好第五步；本轮不调用 detect、verify 或 FailureSummary。** 待验证事件记 incomplete，不标记为 resolved、不写经验。

原 FAIL、步数上限和取消沿用既有终止语义，清理待恢复状态。保留完整标签集不代表可以利用 termination_miscalibration 拦截合法 FINISH。

## R-05 观测、轨迹与状态生命周期

- SentryEvaluation 在 ACTION_EXECUTION 后、MEMORY_UPDATE 前。首轮由统一 helper 初始化观测，之后每轮执行后更新整组截图／UI／控件／窗口；下一轮自动采集路径复用缓存，不混用新图和旧控件。
- 允许规划模型调用 `get_desktop_observation`；本版允许它与 Sentry 末尾采集重复，缓存以 Sentry 最后观测为准。采集失败沿用现有空图／空控件处理。
- recent_steps 最多五条紧凑记录：step_id、reasoning、action.raw、observation。reasoning 只取显式 thought；observation 取真实结果，包含失败反馈。默认文本上限为 600／1200／2000 字符，英文截断标记计入上限；只压缩 Sentry 副本，不修改真实执行参数、普通记忆或最终结果。
- 检测和总结仅文本。验证可附触发原图和当前原图，零／一／两张均可；缺图不阻止判断。标注图继续供规划使用。
- SENTRY_STATE 是新增的任务内共享字典。任务标识改变或 reset 时清空，playbook 保留；verified_recovery 仅存在于当前 processor，不据持久 last_verification 重复触发总结。

## R-06 Prompt 与一次性干预

模板、固定提示、标签定义、字段说明和示例文本使用英文；运行时请求和工具结果保留原语言。使用技术文档附录 C 的完整模板。

pending_guidance 在下一轮规划请求中使用后清空。新软故障的诊断与匹配经验合并注入一次，说明 Sentry 的诊断职责；后续恢复不重复注入身份、旧建议或经验。硬故障挂起期间仅发送硬提示，解除后不重放软提示。unresolved 产生的新建议可再发送一次，不重新检索或附带旧经验。

诊断不写入普通 memory／blackboard；模型按当前任务和观测生成实际动作，检索命中不跳过规划或五步验证。

## R-07 总结及落盘资格

FailureSummary 位于 SentryEvaluation 与 MEMORY_UPDATE 之间，仅消费本轮 resolved 快照，直接 await 总结，不使用后台队列。快照包含原始故障、触发记录、当前建议、检索经验、最后成功五步及验证证据，不传图片。

总结必须将实际执行及其观察结果抽象为适用条件、修复原则、1—4 个步骤和恢复信号；建议、模型陈述和检索经验本身不是执行证据。保留原类别和标签；不足以形成经验时允许 JSON null。程序检查 JSON／schema 和原始标签一致性，补 event_id 对应的 entry_id 及 UTC created_at。

硬故障恢复、unresolved、unverified、incomplete 和直接 FINISH 不总结。无效总结或写盘失败只跳过写入，不回滚恢复状态、不重新计数、不重试模型。

## R-08 Playbook 与检索

文件为 `{"version":1,"entries":[]}`，默认 `data/sentry/playbook.json`，相对路径按 UFO3 根目录解析，支持 SENTRY_AGENT.PLAYBOOK_PATH，top_k 默认 3。按需读取；缺失视为空库，首次有效写入创建。同进程同路径锁住完整读改写；同 entry_id 不重复追加，采用同目录临时文件原子替换。不同进程配置不同路径；损坏或不可读时记录现有日志并跳过，不用空库覆盖。

仅在新软故障诊断成功后检索。筛选同 failure_type 且标签交集非空的记录，按交集数量降序、同分按追加顺序从新到旧，取 top_k；无匹配不跨标签兜底，读取失败保留新诊断。

状态与 Prompt 只保留匹配记录的 trigger_pattern、applicability、repair_principle、repair_steps、success_check，不发送旧证据／元数据／完整库。不做模型检索、经验自动合并或命令回放。

## R-09 异常、成本及主流程兼容

Sentry 新阶段保留必要异常边界，异常不得新增主任务 FAIL。检测异常不创建事件；验证异常按 R-03 处理；总结／文件异常按 R-07、R-08 处理。不得把异常冒充 no_failure 或 resolved。

规划、检测、验证和总结已返回的成本累加，不覆盖已有成本。保留原记忆、观测日志字段／路径及结果封装格式；关闭功能时不注册新阶段、不启用新观测或纠错路径。

## R-10 测试先行与通过条件

每个开发小步依次执行：**确定需求和规则 → 编写对应单元测试与集成测试 → 运行并记录基线／预期失败 → 实现最小功能 → 运行测试至通过 → 评审后继续。** 测试场景和预期结果必须先于功能实现确定，不能在看到实现输出后反向修改预期来使其通过。

最终系统测试也须先按 PRD 编写场景、输入和断言，再开发功能；完整链路具备后执行。接口尚不存在时记录具体缺口；补最小接口后确认测试能触及行为，不能用无关依赖／环境错误当作预期失败。已有行为已通过则记录基线，无须人为破坏它。

每小步必须具备且通过单元测试和集成测试，不能用同一 mock 空壳重复充数。最终逐条运行 PRD 对应系统测试；未执行、skip、xfail 不算通过。只替换模型、工具环境和外部传输边界，保留该层应验证的真实对象协作。测试结果证明程序行为和协议，不证明真实模型判断质量。
