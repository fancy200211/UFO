# LinuxAgent Sentry 第一步开发与验收记录

2026-11-25 · 工作树 `UFO3` · 分支 `sentry_version` · 基线 `984557f`（已合并 `save_time`）

本机 LinuxAgent 已启用 Sentry。规划响应使用 `observation`、`thought`、`action` 和 `plan` 四个字段，合法的 `FINISH` 与 `FAIL` 均可省略顶层 `result`。OSWorld 单题直连 LinuxAgent 路径已完成离线脚本验收及真实模型（`mimo-v2.6-pro`）简单题/难题联调，并基于真实联调现象补充了 OpenAI 客户端稳健性改造与 `invalid_json` 5 分支精简纠错提示。第 1 步待验收，软故障诊断、五步恢复和经验库属于后续步骤。

## 实际开发范围

| 范围 | 已实现和核对的行为 |
| --- | --- |
| D-1.1 配置和状态 | LinuxAgent 按开关注册 Sentry 阶段。会话、轮次或请求变化时重建任务状态。本机 `config/ufo/agents.yaml` 已设为 `SENTRY_AGENT.ENABLED: true`，配置加载器实读为 `True`。该文件受 Git 忽略，分发模板依 R-01 默认关闭。 |
| D-1.2 观测和轨迹 | 首轮规划前采集桌面，每轮结束后更新整组截图和控件，下一轮复用。轮末原图与标注图使用独立的 `_post` 文件名。最近五个有效继续步骤保留紧凑轨迹，工具错误与退出码进入后续规划。 |
| D-1.3 硬故障 | 程序检查 JSON、响应结构、已注册工具及参数、明确无效的目标。执行前发现非法调用即跳过该批动作，环境明确拒绝也进入纠错。固定提示只在下一轮发送。普通命令执行失败继续作为工具反馈。 |
| 本次终态修正 | Sentry 的校验和纠错格式与 LinuxAgent 自带的完成示例一致。旧响应显式携带的文本结果仍可传递。若前一轮失败的动作曾声称完成，新的无结果终态会清除该旧值，回合结果为 `""`。AIP 和 OSWorld 继续使用各自的结果封装。 |
| OSWorld 适配 | 联调发现 Bash MCP 拒绝被策略阻止的命令、GUI Bridge 拒绝过期控件时使用各自的错误文案。UFO3 现在把这两种明确拒绝归入既有的 `invalid_target` 分支。 |
| `invalid_json` 5 分支细化 | 保持既有 4 类硬故障枚举不变；通过线程局部 `finish_reason` 透传（不改动函数返回签名），在 `SentryHardGuard.parse()` 中按确定性 5 分支分发精简 `error_detail`（超 `max_tokens` 截断、空响应/内容过滤、Markdown 围栏/多余说明、多 JSON 拼接/尾随文本、JSON 语法/转义错误），让下一轮提示更精准。 |
| LLM 联调稳健性与时延修正 | 针对真实模型联调暴露的问题：① 将 OpenAI 启动探测改为仅在显式配置 `JSON_SCHEMA: True` 时执行并兜底捕获异常（`SENTRY_AGENT` 同步继承，默认 `False`，消除拼接 JSON 致初始化崩溃且省去 ~13s 无效探测）；② 启用 `max_tokens` 传参（`MAX_TOKENS: 4096`），新增单次调用墙钟上限 `COMPLETION_TIMEOUT: 120` 并在日志记录 `[LATENCY] usage` token 统计。 |

实现入口见[硬故障校验](../../ufo/agents/processors/strategies/sentry_hard_guard.py)、[Linux 动作执行](../../ufo/agents/processors/strategies/linux_agent_strategy.py)、[纠错提示](../../ufo/prompts/sentry.yaml)、[OpenAI 客户端](../../ufo/llm/openai.py)和[调用封装](../../ufo/llm/llm_call.py)。

### `invalid_json` 5 分支 `error_detail` 分发

按优先级自上而下匹配，均归入 `error_type: invalid_json`：

| 优先级 | 故障场景 | 触发条件 | 注入的 `error_detail` |
| :---: | --- | --- | --- |
| 1 | `max_tokens` 截断 | `finish_reason == "length"` | `Output truncated at max_tokens (finish_reason=length). Shorten reasoning and text fields, and return one complete JSON object.` |
| 2 | 空响应 / 内容过滤 | 去除空白后为空（或 `None`） | `Empty response. Return one valid JSON object.`（带 `finish_reason` 时附加 `(finish_reason=...)`） |
| 3 | Markdown 围栏 / 多余说明 | 含 ```` ``` ````，或非 `{` 开头但内部含 `{` | `Markdown fence or extra prose detected. Return only one raw JSON object with no code block or surrounding text.` |
| 4 | 多 JSON 拼接 / 尾随文本 | `JSONDecodeError.msg == "Extra data"` | `Multiple JSON objects or trailing text ({exc}). Return exactly one JSON object.` |
| 5 | JSON 语法 / 转义错误（兜底） | 其余 `JSONDecodeError` | `Malformed JSON syntax ({exc}). Fix quotes, backslash escaping, commas, and closing delimiters.` |

## 测试案例和结果

| 用例 | 输入与关键断言 | 通过数 |
| --- | --- | ---: |
| D-1.1 单元和集成 | 旧配置、缺省、显式覆盖，任务变化与重置，真实 Processor 的开关和阶段顺序 | 8 |
| D-1.2 单元和集成 | 长输出、截图缺失、显式请求桌面观测。核对压缩边界、实际工具结果、前后截图与缓存批次 | 3 |
| D-1.3 单元和集成 | 正式 FINISH 示例、无结果 FAIL、动作列表、兼容旧文本、两类 OSWorld 拒绝、连续非法、普通工具失败、`invalid_json` 5 分支细化（9 组单测）及 `finish_reason="length"` 截断恢复集成测试 | 47 |
| 终态系统回归 | ST-05 的首轮合法 FINISH、结构非法后纠正，以及 ST-08 的关闭 Sentry 路径。通过 SessionManager 核对 AIP 终态和 `[{"request": …, "result": ""}]` 封装 | 3 |
| OpenAI 客户端稳健性单测 | 启动探测默认跳过、显式开启及 `ValidationError` 降级、`SENTRY_AGENT` 继承 `JSON_SCHEMA`、`max_tokens` 透传、流式 `finish_reason` / usage 记录及墙钟超时关闭流 | 7 |

本次最新离线自动化回归执行 `tests/unit/test_openai_limits.py`、`tests/unit/test_openai_startup_probe.py`、`tests/sentry/test_unit.py`、`tests/sentry/test_integration.py` 共 **65 项通过**（Sentry 单元 42 项 + Sentry 集成 16 项 + OpenAI 客户端单元 7 项）；加上此前已核对的 3 项 Step 1 终态系统回归，合计 **68 项**。四步计划的完整系统验收仍待后续。[单元用例](../../tests/sentry/test_unit.py) · [集成用例](../../tests/sentry/test_integration.py) · [系统用例](../../tests/sentry/test_system.py) · [启动探测单测](../../tests/unit/test_openai_startup_probe.py) · [限流与墙钟单测](../../tests/unit/test_openai_limits.py)

另外执行的 UFO3 Linux GUI、MCP 和配置回归共 89 项通过、1 项失败。失败项 `TestGalaxyConfig.test_galaxy_config_loading` 访问缺失的 `constellation_agent` 属性，在 `save_time` 提交 `7d74474` 的原配置和原测试上复现了相同异常。

OSWorld 自带的桥接、MCP 和日志回归有 18 项通过、7 项失败，另有 1 项客机进程取消用例未运行。2 项失败引用了已失效的默认掩码路径，5 项失败来自旧测试替身缺少 `use_galaxy` 参数。下面的联调使用真实 CLI 参数和显式单题掩码。

## OSWorld 链路实测

单题脚本验收使用 VS Code 自动保存延迟 500 ms（`vs_code/70745df8-f2f5-42bd-8074-fbc10334fcc5`），素材已校验并缓存在 `UFO3/logs/osworld-sentry/cache`；后续又补充了真实模型（`mimo-v2.6-pro`）在该简单题与 GIMP 抠图难题（`multi_apps/09a37c51-e625-49f4-a514-20a773797a8a`）上的实测。

| 环境 | 实际执行和结果 |
| --- | --- |
| 脚本规划、替身桌面 | 使用真实 runner、LinuxAgent worker、GUI/Bash HTTP MCP、Bridge 和原生评分器。FINISH 场景先后纠正非法 JSON、命令被拒和控件失效，最终为 `completed`。FAIL 场景在纠正 JSON 后正常以 `failed` 结束。两者回合结果均为 `""`，评分与清理均完成。 |
| 脚本规划、真实 Docker/KVM 客机 | 单题初始化后返回非法 JSON，第二轮调用 `pwd`，第三轮发出省略 `result` 的 FINISH。共 4 次桌面观测、1 次成功的 Bash 动作，worker 返回 `completed`。原生评分器读取客机 VS Code 设置，得分 `0.0`，脚本只执行了目录查询。临时客机已清理。 |
| 真实模型（`mimo-v2.6-pro`）、简单题（`linuxagent_calc_timeout2`） | 10 步完成，`completed`，原生评分 **`1.0`**，总耗时 `123.18s`（较无 `save_time`/Sentry 的同构基线 `20261120-160004` `136.89s` 缩短 `10.0%`，纯 `llm.completion` 由 `78.85s` 降至 `66.14s`）。`SENTRY_EVALUATION` 10 步正常运行并复用缓存，0 次硬故障触发。 |
| 真实模型（`mimo-v2.6-pro`）、难题（`linuxagent_hard_smoketest_1125`） | 关闭启动探测后首步 `llm.service_init` 由 `13.18s` 降至 **`0.01s`**；Sentry 硬故障实际触发 **4 次**（1 次安全策略拒绝、3 次非法响应）并全部成功拦截恢复继续推进。最终因模型隐藏思考失控（单步最高 `531s`，`llm.completion` 占 `92.4%`）及低效抠图循环触发 `1800s` 超时，由此驱动了本次 `MAX_TOKENS: 4096`、`COMPLETION_TIMEOUT: 120` 与 `invalid_json` 5 分支细化提示改造。 |

本机原始记录含任务状态、执行步数、评分及清理结果。[实机单题](../../.pytest_cache/sentry-osworld-qa/native-5_g1sxnk/check/summary.json) · [替身桌面 FINISH](../../.pytest_cache/sentry-osworld-qa/run-nwtxsqin/FINISH/summary.json) · [替身桌面 FAIL](../../.pytest_cache/sentry-osworld-qa/run-nwtxsqin/FAIL/summary.json)

## 后续快速检查

日常链路检查只核对本机配置、入口路径及单题选择。从已准备的 UFO3 运行目录执行以下 `--dry-run`，预期输出 `selected: 1` 和上述任务 ID。

```bash
cd /home/zhou/projects/GUIAgent/UFO3/logs/osworld-sentry
osworld_root=/home/zhou/projects/GUIAgent/OSWorld
PYTHONDONTWRITEBYTECODE=1 /home/zhou/miniconda3/envs/osworld/bin/python \
  "$osworld_root/run_galaxy.py" \
  --mask "$osworld_root/evaluation_examples/UFO_cases_mask/smoke_test_single.json" \
  --limit 1 --headless --result-dir runs --dry-run
```
