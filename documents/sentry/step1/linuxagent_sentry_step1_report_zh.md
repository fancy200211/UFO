# LinuxAgent Sentry 第一步开发与验收记录

2026-11-26 · 工作树 `UFO3` · 分支 `sentry_version` · 基线 `984557f`（已合并 `save_time`）

本机 LinuxAgent 已启用 Sentry。规划响应使用 `observation`、`thought`、`action` 和 `plan` 四个字段，合法的 `FINISH` 与 `FAIL` 均可省略顶层 `result`。第一步（D-1.1 配置与状态、D-1.2 观测与轨迹、D-1.3 硬故障纠错）全部规划功能均已实现并通过离线自动化测试，且已完成 OSWorld 单题直连 LinuxAgent 路径的脚本验收与真实模型（`mimo-v2.6-pro`）简单题/难题联调，并基于真实联调现象补充了 OpenAI 客户端稳健性改造与 `invalid_json` 5 分支精简纠错提示。软故障诊断、五步恢复和经验库属于后续步骤。

## 1. 实际开发范围

| 范围 | 已实现和核对的行为 |
| --- | --- |
| D-1.1 配置和状态 | LinuxAgent 按开关注册 Sentry 阶段。会话、轮次或请求变化时重建任务状态（`ContextNames.SENTRY_STATE`），`LinuxBaseSession.reset` 负责清空。本机 `config/ufo/agents.yaml` 已设为 `SENTRY_AGENT.ENABLED: true`，配置加载器实读为 `True`；分发模板依 R-01 默认关闭。 |
| D-1.2 观测和轨迹 | 首轮规划前通过 `collect_linux_observation` 采集桌面并缓存，每轮结束后更新整组截图和控件，下一轮复用（保证截图与控件同批一致）。轮末原图与标注图使用独立的 `_post` 文件名。最近五个有效继续步骤保留紧凑轨迹 `CompactStep`（600/1200/2000 字符上限，仅压缩 Sentry 副本），真实工具错误与退出码进入后续规划。 |
| D-1.3 硬故障纠错 | 程序化检查 JSON、响应结构、已注册工具及参数、明确无效的目标。执行前发现非法调用即整批跳过，环境明确拒绝也归入同类纠错。固定提示只在下一轮注入一次。普通命令执行失败继续作为工具反馈。 |
| 终态约定修正 | Sentry 的校验和纠错格式与 LinuxAgent 自带的完成示例一致。旧响应显式携带的文本结果仍可传递。若前一轮失败的动作曾声称完成，新的无结果终态会清除该旧值，回合结果为 `""`。AIP 和 OSWorld 继续使用各自的结果封装。 |
| OSWorld 适配 | 联调发现 Bash MCP 拒绝被策略阻止的命令、GUI Bridge 拒绝过期控件时使用各自的错误文案。UFO3 已将这两类明确拒绝归入既有的 `invalid_target` 分支。 |
| `invalid_json` 5 分支细化 | 保持既有 4 类硬故障枚举不变；通过线程局部 `finish_reason` 透传（不改动函数返回签名），在 `SentryHardGuard.parse()` 中按确定性 5 分支分发精简 `error_detail`（超 `max_tokens` 截断、空响应/内容过滤、Markdown 围栏/多余说明、多 JSON 拼接/尾随文本、JSON 语法/转义错误），提升次轮自修正命中率。 |
| LLM 联调稳健性与时延修正 | 针对真实模型联调暴露的问题：① 将 OpenAI 启动探测改为仅在显式配置 `JSON_SCHEMA: True` 时执行并兜底捕获异常（`SENTRY_AGENT` 同步继承，默认 `False`，消除拼接 JSON 致初始化崩溃且省去 ~13s 无效探测）；② 启用 `max_tokens` 传参（`MAX_TOKENS: 4096`），新增单次调用墙钟上限 `COMPLETION_TIMEOUT: 120` 并在日志记录 `[LATENCY] usage` token 统计。 |

主要实现入口：[硬故障校验](../../../ufo/agents/processors/strategies/sentry_hard_guard.py) · [Linux 策略](../../../ufo/agents/processors/strategies/linux_agent_strategy.py) · [Sentry 评估阶段](../../../ufo/agents/processors/strategies/sentry_evaluation_strategy.py) · [Linux Processor](../../../ufo/agents/processors/customized/customized_agent_processor.py) · [纠错提示模板](../../../ufo/prompts/sentry.yaml) · [Sentry Prompter](../../../ufo/prompter/sentry_prompter.py) · [OpenAI 客户端](../../../ufo/llm/openai.py) · [调用封装](../../../ufo/llm/llm_call.py)。

## 2. 硬故障拦截与提示注入链路

仅在 `LinuxAgentProcessor` 且 `SENTRY_AGENT.ENABLED=true` 时激活完整五阶段流水线：`DATA_COLLECTION → LLM_INTERACTION → ACTION_EXECUTION → SENTRY_EVALUATION → MEMORY_UPDATE`。整条硬故障拦截与次轮提示注入闭环不新增规划内循环，每轮至多调用一次规划模型：

```text
[第 t 轮]
DATA_COLLECTION (LinuxDesktopCollectionStrategy)
  └─ 首轮采集桌面并缓存至 SENTRY_STATE.latest_observation；后续轮复用上一轮末缓存
        │
        ▼
LLM_INTERACTION (LinuxLLMInteractionStrategy)
  ├─ 读取并立即清空 SENTRY_STATE.pending_guidance（一次性注入本轮 user message，不入 memory/blackboard）
  ├─ 工作线程调用 agent.get_response()，同步 pop_last_finish_reason() 捕获 finish_reason
  └─ SentryHardGuard.parse(response_text, finish_reason)
       ├─ 命中 invalid_json / invalid_response → 记录 sentry_hard_failure（保留原文与 cost，success=True）
       └─ 通过 → 产出 parsed_response
        │
        ▼
ACTION_EXECUTION (LinuxActionExecutionStrategy)
  ├─ 上游已有 sentry_hard_failure → 跳过执行，清 ROUND_RESULT，置 status=CONTINUE
  ├─ 执行前：SentryHardGuard.check_actions(parsed_response)
  │    └─ 命中 invalid_tool_call / invalid_target → 整批动作标 SKIPPED、跳过执行，置 status=CONTINUE
  ├─ 执行工具 → _create_action_info()
  └─ 执行后：SentryHardGuard.check_results(action_info)
       └─ 命中环境明确拒绝 → 归入 invalid_target，清 ROUND_RESULT，置 status=CONTINUE
       └─ 通过 → 保持动作结果；无结果合法 FINISH/FAIL 清空旧 ROUND_RESULT 为 ""
        │
        ▼
SENTRY_EVALUATION (SentryEvaluationStrategy)
  ├─ 调用 collect_linux_observation(..., post_action=True) 刷新整组 latest_observation（写入 _post 文件）
  ├─ 存在 sentry_hard_failure：
  │    ├─ 记录 SENTRY_STATE.active_hard，不追加 recent_steps
  │    └─ SentryPrompter.hard_guidance(failure, guard.required_format(parsed)) → 写入 pending_guidance
  └─ 无硬故障且 status == CONTINUE：
       └─ 清空 active_hard，构造 CompactStep 追加至 recent_steps（仅保留末尾 5 条）
        │
        ▼
MEMORY_UPDATE (LinuxMemoryUpdateStrategy)
  └─ parsed_response is None 时安全跳过记忆写入；否则执行常规 AppMemoryUpdateStrategy
        │
        ▼
[第 t+1 轮] LinuxLLMInteractionStrategy 消费并清空 pending_guidance，进入下一轮规划与相同程序校验
```

关键隔离与兼容保障：
- 硬故障统一由策略返回 `ProcessingResult(success=True, ..., data={"status": "CONTINUE", ...})`，不会被 `LinuxLoggingMiddleware.on_error` 误置为任务 `FAIL`。
- 伪终态保护：发生硬故障时清空 `parsed_response.result` 与全局 `ContextNames.ROUND_RESULT`，防止非法响应声称 `FINISH` 污染最终结果。
- 成本保留：即使规划响应 JSON 解析失败，模型调用已产生的 `llm_cost` 仍原样保留并计入会话成本。

## 3. 硬故障分类与判定规则

严格遵守 R-02，程序只识别 4 类硬故障（定义于 [sentry_schema.py](../../../ufo/agents/processors/schemas/sentry_schema.py) 的 `HardFailure`），不调用额外模型：

| `error_type` | 拦截时机 | 判定规则与检查范围 | 动作执行策略 |
| --- | --- | --- | --- |
| `invalid_json` | `LLM_INTERACTION`（`SentryHardGuard.parse`） | `json.loads` 失败（含 `raw=None`、超 `max_tokens` 截断、空响应、Markdown 围栏/多余说明、多 JSON 拼接、语法/转义错误）或类型/递归异常 | 跳过执行，跳过依赖 `parsed_response` 的记忆更新 |
| `invalid_response` | `LLM_INTERACTION`（`SentryHardGuard.parse`） | `LinuxPlanningResponse.model_validate(data, strict=True)` 或 `AppAgentResponse` 校验失败：缺少 `observation`/`thought`/`action`/`plan`、字段类型不符、`action` 列表为空、`status` 不在 `{"CONTINUE","FINISH","FAIL"}` 或旧 `result` 非 `str \| None` | 跳过执行，跳过依赖 `parsed_response` 的记忆更新 |
| `invalid_tool_call` | `ACTION_EXECUTION` 执行前（`SentryHardGuard.check_actions`） | `action.function` 非空但未注册于当前工具表；或 `action.arguments` 不满足已发布 `tool.input_schema`（缺必填参数、参数类型错误等） | 整批动作标记 `SKIPPED`，跳过执行 |
| `invalid_target` | `ACTION_EXECUTION` 执行前（`check_actions`）或执行后（`check_results`） | **执行前**：`click_control` 的 `control_id` 不在当前有效观测 `controls` 集合中（若观测失败含 `warnings` 且无控件，或同批前序含 `activate_window`/`get_desktop_observation`，则不误报）。<br>**执行后**：`exit_code is None` 且环境明确拒绝——① `payload.error_type` 为 `invalid_target`/`invalid_action`；② `click_control` 返回 `Unknown control {id}; collect a fresh desktop observation` 或 `ValueError: Unknown control; collect a fresh desktop observation`；③ `press_keys` 返回 `Provide PyAutoGUI key names, e.g. ['enter'] or ['ctrl', 's']`；④ `execute_command` 返回策略拦截文案（`Command blocked by security policy. Only allow-listed commands may be executed.` / `Command blocked by UFO security policy`）、`Malformed command.` 或 `Invalid working directory: ...` | 执行前命中则整批 `SKIPPED`；执行后命中则转为硬故障并留待下轮纠错 |

**明确不归入硬故障的边界**：
- 工具正常执行但返回非零退出码（`payload.get("exit_code") is not None`）、普通业务失败、连接异常等，一律保留原工具结果反馈，不触发硬故障；
- 设备端自动注入的凭据参数已在工具注册 schema 中剔除，不当作模型缺参；
- `function == ""` 的合法 `FINISH` / `FAIL`（允许省略 `result`）正常放行。

## 4. 故障注入提示词模板与分发内容

### 4.1 固定注入模板（`ufo/prompts/sentry.yaml`）

由 `SentryPrompter.hard_guidance(failure, required_format)` 渲染，仅在下轮规划的 user message 中注入一次：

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
concise. Return only the JSON object.
Ground tool arguments and targets in the available tools and current observation.
```

四个动态字段来源：
- **`{error_type}`**：上述 4 类硬故障枚举值之一。
- **`{error_detail}`**：按故障类别及细分场景确定性分发，上限 320 字符（见 4.2 节全量对照表）。
- **`{invalid_excerpt}`**：截断至 320 字符的最小问题片段（空串记 `(empty)`）：`invalid_json` 取报错位置前后切片；`invalid_response` 取报错字段输入（字典仅列 `{"fields": [...]}`）；`invalid_tool_call` 取非法工具名或 `{tool_name: arguments}`；`invalid_target` 取非法 `control_id` 或 `{function: arguments}`。
- **`{required_format}`**：由 `SentryHardGuard.required_format(parsed)` 生成的紧凑 JSON：始终包含四字段 `LinuxPlanningResponse` 的 JSON Schema（`result` 标记 `SkipJsonSchema` 不暴露给模型）；当 `parsed` 已解析成功（`invalid_tool_call` / `invalid_target`）时，额外附带 `registered_tools` 列表及本轮涉及工具的 `tool_schemas`。

### 4.2 各故障场景注入的 `error_detail` 分发对照表

| 故障类别 (`error_type`) | 细分场景 / 优先级 | 触发条件 | 注入的 `error_detail` 内容 |
| --- | --- | --- | --- |
| `invalid_json` | 1. `max_tokens` 截断 | `finish_reason == "length"` | `Output truncated at max_tokens (finish_reason=length). Shorten reasoning and text fields, and return one complete JSON object.` |
| `invalid_json` | 2. 空响应 / 内容过滤 | 去除空白后为空（或 `None`） | `Empty response. Return one valid JSON object.`（若带 `finish_reason`，附加 ` (finish_reason=...)`） |
| `invalid_json` | 3. Markdown 围栏 / 多余说明 | 含 ```` ``` ````，或非 `{` 开头但内部含 `{` | `Markdown fence or extra prose detected. Return only one raw JSON object with no code block or surrounding text.` |
| `invalid_json` | 4. 多 JSON 拼接 / 尾随文本 | `JSONDecodeError.msg == "Extra data"` | `Multiple JSON objects or trailing text ({exc}). Return exactly one JSON object.` |
| `invalid_json` | 5. JSON 语法 / 转义错误（兜底） | 其余 `JSONDecodeError` | `Malformed JSON syntax ({exc}). Fix quotes, backslash escaping, commas, and closing delimiters.` |
| `invalid_json` | 6. 非字符串 / 递归异常 | `TypeError` / `ValueError` / `RecursionError` | `{exc}`（原始异常文本截断） |
| `invalid_response` | 响应结构/类型/状态非法 | `LinuxPlanningResponse` 或 `AppAgentResponse` 校验失败 | `{location}: {entry['msg']}`（自动过滤 union 噪音分支，定位到具体字段路径如 `action.status`、`plan`） |
| `invalid_tool_call` | 未注册工具 | `action.function` 不在 `self.tools` 中 | `Unregistered Linux tool: {action.function}` |
| `invalid_tool_call` | 工具参数 schema 非法 | `jsonschema` 校验失败 | `{tool.tool_name}.{where}: {error.message}` |
| `invalid_target` | 执行前未知控件 ID | `click_control` 的 `control_id` 不在当前观测控件集合 | `Control ID is absent from the current observation.` |
| `invalid_target` | 执行后环境明确拒绝 | 命中 `_explicit_rejection` 规则（策略阻断、过期控件、非法键名等） | 直接透传环境返回的拒绝错误文案（截断至 320 字符） |

## 5. 测试案例和结果

| 用例 | 输入与关键断言 | 通过数 |
| --- | --- | ---: |
| D-1.1 单元和集成 | 旧配置、缺省、显式覆盖，任务变化与重置，真实 Processor 的开关和阶段顺序 | 8 |
| D-1.2 单元和集成 | 长输出、截图缺失、显式请求桌面观测。核对压缩边界、实际工具结果、前后截图与缓存批次 | 3 |
| D-1.3 单元和集成 | 正式 FINISH 示例、无结果 FAIL、动作列表、兼容旧文本、两类 OSWorld 拒绝、连续非法、普通工具失败、`invalid_json` 5 分支细化（9 组单测）及 `finish_reason="length"` 截断恢复集成测试 | 47 |
| 终态系统回归 | ST-05 的首轮合法 FINISH、结构非法后纠正，以及 ST-08 的关闭 Sentry 路径。通过 SessionManager 核对 AIP 终态和 `[{"request": …, "result": ""}]` 封装 | 3 |
| OpenAI 客户端稳健性单测 | 启动探测默认跳过、显式开启及 `ValidationError` 降级、`SENTRY_AGENT` 继承 `JSON_SCHEMA`、`max_tokens` 透传、流式 `finish_reason` / usage 记录及墙钟超时关闭流 | 7 |

最新离线自动化回归执行 `tests/unit/test_openai_limits.py`、`tests/unit/test_openai_startup_probe.py`、`tests/sentry/test_unit.py`、`tests/sentry/test_integration.py` 共 **65 项通过**（Sentry 单元 42 项 + Sentry 集成 16 项 + OpenAI 客户端单元 7 项）；加上已核对的 3 项 Step 1 终态系统回归，合计 **68 项**。四步计划的完整系统验收仍待后续。[单元用例](../../../tests/sentry/test_unit.py) · [集成用例](../../../tests/sentry/test_integration.py) · [系统用例](../../../tests/sentry/test_system.py) · [启动探测单测](../../../tests/unit/test_openai_startup_probe.py) · [限流与墙钟单测](../../../tests/unit/test_openai_limits.py)

另外执行的 UFO3 Linux GUI、MCP 和配置回归共 89 项通过、1 项失败。失败项 `TestGalaxyConfig.test_galaxy_config_loading` 访问缺失的 `constellation_agent` 属性，在 `save_time` 提交 `7d74474` 的原配置和原测试上复现了相同异常。

OSWorld 自带的桥接、MCP 和日志回归有 18 项通过、7 项失败，另有 1 项客机进程取消用例未运行。2 项失败引用了已失效的默认掩码路径，5 项失败来自旧测试替身缺少 `use_galaxy` 参数。下面的联调使用真实 CLI 参数和显式单题掩码。

## 6. OSWorld 链路实测

单题脚本验收使用 VS Code 自动保存延迟 500 ms（`vs_code/70745df8-f2f5-42bd-8074-fbc10334fcc5`），素材已校验并缓存在 `UFO3/logs/osworld-sentry/cache`；后续又补充了真实模型（`mimo-v2.6-pro`）在该简单题与 GIMP 抠图难题（`multi_apps/09a37c51-e625-49f4-a514-20a773797a8a`）上的实测。

| 环境 | 实际执行和结果 |
| --- | --- |
| 脚本规划、替身桌面 | 使用真实 runner、LinuxAgent worker、GUI/Bash HTTP MCP、Bridge 和原生评分器。FINISH 场景先后纠正非法 JSON、命令被拒和控件失效，最终为 `completed`。FAIL 场景在纠正 JSON 后正常以 `failed` 结束。两者回合结果均为 `""`，评分与清理均完成。 |
| 脚本规划、真实 Docker/KVM 客机 | 单题初始化后返回非法 JSON，第二轮调用 `pwd`，第三轮发出省略 `result` 的 FINISH。共 4 次桌面观测、1 次成功的 Bash 动作，worker 返回 `completed`。原生评分器读取客机 VS Code 设置，得分 `0.0`，脚本只执行了目录查询。临时客机已清理。 |
| 真实模型（`mimo-v2.6-pro`）、简单题（`linuxagent_calc_timeout2`） | 10 步完成，`completed`，原生评分 **`1.0`**，总耗时 `123.18s`（较无 `save_time`/Sentry 的同构基线 `20261120-160004` `136.89s` 缩短 `10.0%`，纯 `llm.completion` 由 `78.85s` 降至 `66.14s`）。`SENTRY_EVALUATION` 10 步正常运行并复用缓存，0 次硬故障触发。 |
| 真实模型（`mimo-v2.6-pro`）、难题（`linuxagent_hard_smoketest_1125`） | 关闭启动探测后首步 `llm.service_init` 由 `13.18s` 降至 **`0.01s`**；Sentry 硬故障实际触发 **4 次**（1 次安全策略拒绝、3 次非法响应）并全部成功拦截恢复继续推进。最终因模型隐藏思考失控（单步最高 `531s`，`llm.completion` 占 `92.4%`）及低效抠图循环触发 `1800s` 超时，由此驱动了本次 `MAX_TOKENS: 4096`、`COMPLETION_TIMEOUT: 120` 与 `invalid_json` 5 分支细化提示改造。 |

本机原始记录含任务状态、执行步数、评分及清理结果。[实机单题](../../../.pytest_cache/sentry-osworld-qa/native-5_g1sxnk/check/summary.json) · [替身桌面 FINISH](../../../.pytest_cache/sentry-osworld-qa/run-nwtxsqin/FINISH/summary.json) · [替身桌面 FAIL](../../../.pytest_cache/sentry-osworld-qa/run-nwtxsqin/FAIL/summary.json)

## 7. 后续快速检查

日常链路检查只核对本机配置、入口路径及单题选择。从已准备的 UFO3 运行目录执行以下 `--dry-run`，预期输出 `selected: 1` 和上述任务 ID。

```bash
cd /home/zhou/projects/GUIAgent/UFO3/logs/osworld-sentry
osworld_root=/home/zhou/projects/GUIAgent/OSWorld
PYTHONDONTWRITEBYTECODE=1 /home/zhou/miniconda3/envs/osworld/bin/python \
  "$osworld_root/run_galaxy.py" \
  --mask "$osworld_root/evaluation_examples/UFO_cases_mask/smoke_test_single.json" \
  --limit 1 --headless --result-dir runs --dry-run
```
