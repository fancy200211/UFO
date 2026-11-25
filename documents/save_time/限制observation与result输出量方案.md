# LinuxAgent LLM 输出字段约束方案（observation / thought / result）

## 1. 背景与动机

### 1.1 问题描述

LinuxAgent 每一步调用模型时，响应 JSON 中 `observation`、`thought`、`result` 三个纯文本字段为输出 token 的主要来源，导致单步时延显著偏高。

### 1.2 根因分析

实测数据（`results/galaxy/libreoffice_writer_20261120/.../latency.steps.jsonl`）：

- 第一题共 14 步，`llm.completion`（decode 生成阶段）占总耗时 **82.9%**，输入（prefill）仅 **17.1%**；
- 最慢的 step 4 单次 decode 达 **225.6s**，根因为 `result` 字段要求模型返回"完整数据"（`linux_agent.yaml` 第 34 行要求 all log entries / full CSV / entire file contents）；
- OSWorld Writer 类任务的评分器仅检查 docx 文件内容，**不读取 `result` 文本**。

因此，约束 `observation`、`thought` 的长度并删除 `result`，可消除输出 token 的主要来源，且不影响本批任务的评分。

## 2. 需求目标

| 编号 | 需求 | 验收口径 |
| --- | --- | --- |
| R1 | `observation` 约束为 1~2 句简短描述，约 80 字符以内 | 响应中 `observation` 为短句，不再逐项列举控件/文件 |
| R2 | `thought` 约束为 1~2 句简短推理，长度与 `observation` 一致 | 响应中 `thought` 为短句 |
| R3 | 删除 `result` 字段，prompt 不再要求模型输出 | 响应 JSON 不含 `result`，解析后该字段为 `null` |

## 3. 变更方案

### 3.1 Prompt 模板变更（`ufo/prompts/third_party/linux_agent.yaml`）

**（1）第 26 行 `observation` 描述改为简短：**

```yaml
"observation": str, "<One or two short sentences describing the current Linux state relevant to the request (key window/dialog, command output summary, or error). Keep under ~80 chars. Do NOT list every control or file.>",
```

**（2）第 27 行 `thought` 描述改为简短（与 `observation` 同长度要求）：**

```yaml
"thought": str, "<One or two short sentences explaining the reasoning for the next single-step action. Keep under ~80 chars.>",
```

**（3）第 34 行删除 `result` 字段**（删除整行 `"result": str, "<...>"`，并移除 `plan` 行末逗号）。

**（4）第 51 行删除对 `result` 的 CRITICAL 要求**，替换为：

```yaml
- When the User Request is completed, set `"status": "FINISH"`. Do NOT output a `result` field.
```

**（5）第 23 行 "Required JSON keys" 段同步删除 `result` 后，保留 `observation / thought / action / plan` 四个键。**

### 3.2 示例变更（`ufo/prompts/third_party/linux_agent_example.yaml`）

删除全部示例中的 `result:` 行（`example1`~`example4` 的 `result: ""` 与 `example5` 的 `result: The requested changes...`）。

说明：各示例中 `thought` 已为单句简短形式，无需修改。

### 3.3 Schema（无需变更）

实际解析模型输出的 schema 为 `ufo/agents/processors/schemas/response_schema.py`（小写字段），其中 `result` 与 `comment` 均为 `Optional`：

```python
# AppAgentResponse
result: Optional[Any] = None
comment: Optional[str] = None
# HostAgentResponse 同理，result / comment 亦为 Optional
```

依据：二者均为 `Optional`，模型不输出时 `model_validate` 不报错；下游消费点一律以 `if result:` / `if comment:` 或 `.get(...)` 判空（见 3.5），缺失时仅 trace 中对应字段为 `null`，不影响运行。删除 schema 字段需连带修改多处引用，风险高且无收益，故保持不变。

> 说明：另存在 `ufo/llm/response_schema.py`（大写字段 `Observation/Thought/.../Comment`，其中 `Comment` 为必填，且无 `result`）。该文件仅在 `config` 开启 `JSON_SCHEMA: True` 时，由 `llm/openai.py` / `llm/gemini.py` 作为 `response_format`（结构化输出）使用。当前 `config/ufo/agents.yaml` 未开启 `JSON_SCHEMA`（`json_schema_enabled` 默认 `False`），且其字段结构与 LinuxAgent prompt（`action`/`result`）本就不一致，属历史遗留。前提条件：不得手动开启 `JSON_SCHEMA`。

### 3.4 兜底：输出总量硬上限

`config/ufo/agents.yaml` 第 134 行 `MAX_TOKENS: 2000` 可下调至 `1000`（或 `800`），作为单次输出 token 的硬上限，防止模型仍输出超长内容。

```yaml
MAX_TOKENS: 1000  # 硬限制单次输出 token
```

### 3.5 影响面分析

#### 3.5.1 `result` 字段下游链路

| 消费点 | 位置 | 缺失时行为 |
| --- | --- | --- |
| `ROUND_RESULT` → 轮次/会话结果 | `customized_agent_processor.py:137-139/194-196`、`host_agent_processor.py:159-161` | `if result:` 跳过，`rounds[].result` 为 `null` |
| `PREVIOUS_SUBTASKS` 历史上下文 | `app_agent_state.py:114-117` | 存 `None`，不报错 |
| 落盘 trace | `app_agent_processing_context.py` / `host_agent_processing_context.py` 的 `selected_keys` | 写 `null` |
| 终端展示 | `rich_presenter.py:329-330` | `if result:` 跳过 |

关键结论：FINISH/FAIL 状态判断不依赖 `result`。LinuxAgent 的 `status` 取自 `parsed_response.action.status`（`linux_agent_strategy.py:217-221`），状态机据此终止循环。删除 `result` 仅影响结果文本的落盘与返回，不影响流程控制与 OSWorld 评分。

#### 3.5.2 `comment` 字段（无需处理）

- LinuxAgent 的 prompt（`linux_agent.yaml`）本就不含 `comment` 键，模型已不输出；
- 通用 HostAgent/AppAgent 的 prompt 含 `comment`，但解析 schema 中 `comment` 为 `Optional`，下游消费点均有判空：终端展示（`if comment:`）、落盘 trace（仅 AppAgent 的 `selected_keys` 含 `comment`）、评估 prompt（`eva_prompter.py:278` 用 `log.get("comment")`）、经验提炼（`experience_prompter.py` 用 `log.get("Comment")`）。删除同样安全。

## 4. 预期效果

- 单步 `llm.completion` 时长显著下降，尤其消除 step 4 这类 225s 尖峰；
- 第一题 14 步的 LLM 总耗时（766.8s）预计下降 50%~70%；
- 对 OSWorld Writer 评分无影响（评分检查文件内容，不读 `result`）。

## 5. 风险与回滚

| 风险 | 说明 | 应对 |
| --- | --- | --- |
| 模型仍输出 `result` | 提示约束不够强时，模型可能仍附带 `result` | `result` 为 Optional，即使输出亦被忽略；必要时在解析层丢弃 |
| 状态表达 | 删除 `result` 后 FINISH/FAIL 无文字结果 | `status` 字段本身已表达完成/失败，足够 OSWorld 评分 |
| 任务可解释性下降 | trace 中缺少完成报告 | 回滚：恢复 3.1/3.2 的 diff |
| `JSON_SCHEMA` 误开启 | 开启后启用 `ufo/llm/response_schema.py`（`Comment` 必填、无 `result`），与 Linux prompt 结构不符 | 保持 `JSON_SCHEMA` 关闭（默认即关），不得手动开启 |

回滚方式：git 恢复 `linux_agent.yaml`、`linux_agent_example.yaml` 两个文件即可（本方案不改代码）。

## 6. 验收标准

1. 重跑一个 writer 案例（`run_galaxy.py`），对比单题 wall-clock，应显著下降；
2. 检查新 `execution.json`：`rounds[].result` 应为 `null`，`score` 应与改动前一致；
3. 检查 `latency.md`：`llm.completion` 占比应显著下降；
4. 抽查单步响应 JSON：`observation`、`thought` 均为短句（约 80 字符以内），且不含 `result` 字段。
