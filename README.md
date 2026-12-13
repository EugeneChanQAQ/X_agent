# X Harness System

一个用 Python 从零构建的个人 Agent Harness 项目。

当前已实现 **单 Agent 工具调用、每个 Run 的工具调用预算、Schema 入参错误反馈、多轮对话、会话历史持久化、Run 执行记录持久化、Run 生命周期及模型／工具调用事件记录、网页搜索和网页正文读取**，并提供终端演示入口。业务方向是个人交易研究助手。目前已跑通“搜索 → 选择链接 → 阅读正文 → 回答”的基本流程，实时行情和完整领域研究分析流程尚未实现。

截至 2026-12-13，**189 项自动化测试全部通过**。工具额度用完后，只要还有模型轮次，模型仍可根据已有结果回答。若模型在额度已耗尽时再次请求工具，Loop 会为每个请求补齐跳过说明，并以 `stopped / max_tool_calls` 结束本次 Run。详见[工具调用预算](#工具调用预算)。

## 当前能力

- **模型接入**：通过 `DeepSeekProvider` 转换内部请求与响应，异步调用模型；当前使用非流式响应。
- **执行循环**支持分别设置模型轮数上限 `max_steps` 和工具调用次数上限 `max_tool_calls`。Loop 按请求顺序处理工具调用，遇到模型输出截断时停止。
- **工具执行**：注册工具、检查本次允许使用的工具、使用 JSON Schema 校验参数及检查返回值类型；记录开始、结果、耗时和失败阶段，并关联调用与结果。
- **参数错误反馈**由 Executor 和 Loop 协作完成。工具入参违反有效 Schema 时，Executor 先保存 `tool.failed`，再由 Loop 生成匹配原调用 ID 的错误 `ToolMessage`。模型可以修正参数后再次请求工具，每次尝试都消耗工具额度。
- **时间工具**：演示入口已注册 `get_current_time`，可按指定时区返回带时区偏移的当前日期和时间。
- **网页搜索**：演示入口已注册 `web_search`，通过 Tavily 搜索接口返回标题、URL 和内容摘要；不读取网页全文，也不请求搜索服务生成答案。
- **网页阅读**：演示入口已注册 `read_web`，通过 Tavily Extract 提取单个 URL 的 Markdown 正文，默认最多返回前 12,000 个字符，并标明是否截断。模型可以自行选择搜索结果中的链接继续阅读，也可以直接阅读用户提供的 URL。
- **多轮会话**：`ChatSession` 为每条有效任务输入创建独立 Run，复用此前成功保存的消息历史，包括工具调用和结果。
- **会话持久化**：`JsonSessionStore` 保存固定会话，重启后加载历史；支持 `/clear` 清空历史和 `/exit` 退出。
- **Run 持久化**：`JsonRunStore` 按 `run_id` 保存执行状态、所属 `session_id`、原始请求快照，以及结果或错误；支持按 ID 读取。
- **内存存储**：保留 `MemoryStore`，读写使用深拷贝，供测试和内存运行场景使用；它保存 RunRecord，不是 Agent 的长期记忆模块。
- **执行事件模型**：已定义 Run、模型调用和工具调用的八种事件数据结构，支持字段校验和 JSON 序列化；Runtime、Loop 和 ToolExecutor 已自动生成对应事件。
- **模型调用追踪**：Loop 为每次模型调用分配独立的 `operation_id` 和递增的 `step`，记录响应内容、工具调用请求、可用的用量信息及耗时；模型失败时，将原始错误和失败调用标识传回 Runtime。
- **工具调用追踪**：Executor 为每次工具调用生成独立的 `operation_id`，沿用提出该调用的模型轮次 `step`；在校验前记录输入，成功后保存返回内容，失败时记录阶段和原始异常。后续调用失败时，已保存的工具结果仍可从事件中读取。
- **事件记录器**：`RunRecorder` 按新 Run 创建，绑定执行 ID 与事件存储，生成序号和 UTC 时间；追加失败后禁止继续使用，写入期间取消则保留取消信号向上传播。
- **执行事件存储**：`MemoryEventStore` 提供内存追加与读取，`JsonEventStore` 按 Run 追加保存 JSONL 文件并支持重新加载；演示入口已将文件存储注入 Runtime，保存 Run 生命周期、模型和工具调用事件。

项目已依次完成最小执行闭环 → 时间工具 → 多轮会话 → 会话历史持久化 → Run 执行记录持久化 → 网页搜索 → 网页阅读及工具回归测试 → 执行事件模型与回归测试 → 事件存储与回归测试 → RunRecorder 与回归测试 → Runtime 生命周期事件与回归测试 → Loop 模型事件接入 → ToolExecutor 工具事件接入 → 模型／工具事件专项回归与失败过程文件重载验收 → Schema 入参错误反馈与恢复回归 → 工具调用预算与两条收尾路径的回归测试。事件链路、参数纠错和工具预算的真实服务入口验收仍待进行。

## 架构

演示入口使用以下执行链，箭头表示调用或读写关系：

```mermaid
flowchart TD
    Entry["demo.py：配置与终端交互"] --> Session["ChatSession：跨 Run 管理会话历史"]
    Entry --> SessionStore["JsonSessionStore：data/session.json"]
    Session --> SessionStore
    Session --> Runtime["AgentRuntime：管理一次执行"]
    Runtime --> RunStore["JsonRunStore：data/runs/{run_id}.json"]
    Runtime --> Recorder["RunRecorder：每次 Run 独立记录事件"]
    Recorder --> EventStore["JsonEventStore：data/events/{run_id}.jsonl"]
    subgraph Execution["循环执行"]
        Loop["AgentLoop：推进模型与工具循环"]
        Provider["DeepSeekProvider：请求与响应转换"]
        Executor["ToolExecutor：校验与执行工具"]
        Loop --> Provider
        Loop --> Executor
    end
    Runtime --> Loop
    Loop --> Recorder
    Executor --> Recorder
    Provider --> Model["DeepSeek 模型服务"]
    Executor --> TimeTool["CurrentTimeTool：查询指定时区时间"]
    Executor --> SearchTool["WebSearchTool：查询网页标题、链接和摘要"]
    SearchTool --> SearchAPI["Tavily 搜索服务"]
    Executor --> ReadTool["ReadWebTool：提取指定网页正文"]
    ReadTool --> ExtractAPI["Tavily Extract 服务"]
```

各模块的职责：

| 模块 | 职责 |
| --- | --- |
| ChatSession | 组合已保存历史与当前输入，传入会话 ID；Run 正常完成后保存新历史，保存成功才更新内存 |
| AgentRuntime | 为每次 Run 创建 Recorder 并传入 Loop；保存生命周期事件与摘要，解包调用失败并关联原始错误；事件存储异常向外传播 |
| AgentLoop | 记录模型调用事件，按 Run 统计工具尝试次数，按顺序执行或跳过工具请求，将 `ToolInputValidationError` 转成错误工具消息，决定何时结束循环 |
| DeepSeekProvider | 屏蔽供应商请求与响应格式，不负责执行工具或持久化 |
| ToolExecutor | 记录工具调用事件；完成权限、注册、参数与返回值校验；识别执行前的 Schema 入参违规，保存失败事实后传递对应异常、调用标识与原始错误 |
| WebSearchTool | 调用 Tavily 搜索接口，将结果整理为包含 query 和 results 的 JSON 字符串 |
| ReadWebTool | 调用 Tavily Extract 接口，检查提取结果并返回正文、来源 URL、字符数及截断标记 |
| JsonSessionStore | 保存和加载固定会话的 ID、时间戳与有序消息 |
| JsonRunStore / MemoryStore | 保存和读取 RunRecord，不决定执行状态如何变化 |
| RunEvent 与各类 EventData | 校验单条事件的公共字段和具体数据；当前自动采集 Run 生命周期、模型和工具调用事件 |
| OperationExecutionError | 携带失败调用标识和原始异常；Loop 或 Executor 在相应失败事件保存成功后抛出，Runtime 解包后记录失败原因 |
| ToolInputValidationError | OperationExecutionError 的子类，增加 model_message；仅表示 Executor 执行前的 Schema 入参校验失败，由 Loop 捕获并反馈给模型 |
| RunRecorder | 绑定一个新 Run，构造事件并分配序号和时间，协调追加及失败后的停用 |
| JsonEventStore / MemoryEventStore | 按 Run 追加和读取事件，保持追加顺序；不负责分配序号或验证调用配对 |

一个 Session 包含多次 Run，一次 Run 又可能包含多次模型调用。Loop 返回 `LoopResult`，Runtime 将其与请求快照、会话 ID、执行 ID 和时间戳一起封装为 `RunRecord`：

| 执行状态 | 含义 |
| --- | --- |
| `running` | 已保存开始记录，尚未记录最终状态 |
| `completed` | Loop 正常完成并给出最终回答 |
| `stopped` | 模型轮次用尽（`max_steps`）、额度已耗尽时又请求工具（`max_tool_calls`）或模型输出截断（`output_truncated`） |
| `failed` | Loop 发生普通执行异常，且失败事件与最终摘要保存成功；事件记录故障单独向外传播 |

`completed` 表示执行流程正常结束，不代表回答内容已经得到业务验证。

## 执行事件记录进度

本阶段目标：一次任务先搜索成功、再读取网页失败后，仍能从持久化记录中还原调用顺序、搜索结果、失败位置及调用耗时。该场景的正式自动回归已通过：真实 WebSearchTool、ReadWebTool 配合模拟 HTTP 响应执行，然后用新建的 JSON Store 实例重载文件。真实服务入口、进程重启和崩溃场景尚未据此完成验收。

| 工作项 | 当前状态 |
| --- | --- |
| 公共事件模型及八种具体数据模型 | 已实现，已接入 `EVENT_DATA_MODELS` 映射校验 |
| 事件模型的正式回归测试 | 已完成，`tests/test_run_event_models.py` 中有 29 个测试 |
| 内存与 JSONL 事件存储 | 已实现 `MemoryEventStore` 和 `JsonEventStore` |
| 事件存储的正式回归测试 | 已完成，`tests/test_event_store.py` 中有 23 个测试 |
| 每个 Run 的记录器 RunRecorder | 已实现，`tests/test_run_recorder.py` 中有 14 个正式测试 |
| Runtime 的 Run 生命周期事件 | 已接入 `run.started`、`run.finished`，演示入口保存到 JSONL |
| Runtime 自动事件与保存顺序专项测试 | 已完成，`tests/test_runtime_events.py` 中有 14 个测试，覆盖事件与摘要、存储故障、异常链、取消、隔离及重载 |
| Loop 的模型调用事件 | 已接入 `model.started`、`model.succeeded`、`model.failed`，记录 step、调用标识、结果、耗时及失败关联 |
| Loop 模型事件专项回归测试 | 已完成，`tests/test_loop_events.py` 中有 13 个测试，覆盖事件配对、多轮调用、计时、失败关联、存储故障、停止与取消 |
| ToolExecutor 的工具调用事件 | 已接入 `tool.started`、`tool.succeeded`、`tool.failed`，记录输入、结果、耗时、失败阶段和调用关联 |
| 工具事件的正式回归测试 | 已完成，`tests/test_tool_executor_events.py` 中有 12 个专项测试；网页工具测试另覆盖参数校验失败事件及零 HTTP 请求 |
| 失败过程重载与还原验收 | `tests/test_web_tools_integration.py` 已覆盖搜索成功后阅读失败的 JSON 文件重载，包含同轮／跨轮及 HTTP／提取失败 4 种组合；真实入口验收待进行 |

### RunRecord 与 RunEvent

设计上，一个 Run 对应一个 `RunRecord` 和多条 `RunEvent`，通过 `run_id` 关联。`RunRecord` 保留请求快照、状态和最终结果或错误摘要；`RunEvent` 保存执行过程中逐步发生的事实。

实际执行链通过同一个 Recorder 追加 Run、模型和工具调用事件。一次模型调用直接给出最终回答、且保存成功时，事件依次为 `run.started`、`model.started`、`model.succeeded`、`run.finished`，序号为 1–4；多轮模型或工具调用会在 Run 开始与结束事件之间增加对应的调用事件。

模型事件保留响应和提出的工具调用，`tool.started` 保存工具名称、调用 ID 与输入，`tool.succeeded` 保存返回内容。失败 Run 的 `result` 仍为 `None`，但中途已成功保存的工具结果可以通过 `list_events(run_id)` 找回；当前没有自动整理事件的查询界面或中断续跑能力。已反馈给模型的参数错误可以与最终 `completed` 的 Run 共存，失败尝试仍保留为 `tool.failed`。

### 公共字段

公共模型和具体数据模型均位于 `src/harness/runtime/event.py`：

| 字段 | 含义与当前校验 |
| --- | --- |
| `run_id` | 所属 Run 的标识，不能为空或纯空白 |
| `seq` | Run 内的事件序号，模型校验正整数；Recorder 从 1 开始分配，并在追加成功后推进 |
| `event_type` | 限定为下表中的八种事件类型 |
| `occurred_at` | 必须携带时区的事件时间 |
| `step` | 第几次模型调用，提供时必须是正整数 |
| `operation_id` | 配对同一次调用的开始与结束事件，提供时不能为空或纯空白 |
| `data` | `dict[str, JsonValue]`，根据 `event_type` 选择具体数据模型校验，再转换回 JSON 可表示的字典 |

Run 级事件的 `step` 和 `operation_id` 必须为空；模型和工具调用事件必须同时提供这两个字段。`seq` 和 `step` 使用严格整数校验，不接受字符串或布尔值。一次模型调用可能提出多个工具调用，因此 `step`、事件序号和调用标识分别表达不同含义。

### 八种事件数据

| 事件类型 | 数据模型 | `data` 中的内容 |
| --- | --- | --- |
| `run.started` | `RunStartedData` | `session_id` |
| `run.finished` | `RunFinishedData` | `status`、`stop_reason`，以及可空的 `failed_operation_id`、`error_type`、`error_message` |
| `model.started` | `ModelStartedData` | `model` |
| `model.succeeded` | `ModelSucceededData` | `duration_ms`、`finish_reason`、`content`、`tool_calls`、`usage` |
| `model.failed` | `ModelFailedData` | `duration_ms`、`error_type`、`error_message` |
| `tool.started` | `ToolStartedData` | `tool_name`、`tool_call_id`、`tool_input` |
| `tool.succeeded` | `ToolSucceededData` | `duration_ms`、`content` |
| `tool.failed` | `ToolFailedData` | `duration_ms`、`stage`、`error_type`、`error_message` |

`RunEvent` 和各具体数据模型的顶层拒绝未定义字段；事件类型没有配置对应的数据模型时会明确报错。耗时以毫秒表示，必须是有限的非负数。工具调用参数需要显式提供，允许空字典；工具成功结果和异常消息允许空字符串。

`ModelSucceededData` 复用 `LLMResponse` 的响应校验规则，工具调用列表复用 `ToolCall`。`model.succeeded` 表示一次模型调用成功返回，并不表示整个 Run 已完成；模型提出工具调用时也属于此类事件。`usage=None` 表示没有取得用量信息。`finish_reason="length"` 允许 `content=None` 和空工具调用列表，以兼容当前 Provider 对截断响应的处理。

工具失败阶段限定为 `validation`、`execution` 和 `result_validation`，Executor 已按阶段自动采集：权限、注册和参数校验属于 `validation`；`tool.execute()` 抛出的异常属于 `execution`；返回值类型检查与 `ToolMessage` 构造属于 `result_validation`。具体工具内部的输入检查或响应解析发生在 `execute()` 内，因此失败时也归入 `execution`。

Run 结束事件校验状态与原因的对应关系：

| `status` | 允许的 `stop_reason` | 失败信息约束 |
| --- | --- | --- |
| `completed` | `completed` | 不得携带失败调用标识或错误信息 |
| `stopped` | `max_steps`、`max_tool_calls`、`output_truncated` | 不得携带失败调用标识或错误信息 |
| `failed` | `error` | 必须提供非空白的 `error_type` 和非 `None` 的 `error_message`；后者允许空字符串 |

`run.finished` 顶层的 `operation_id` 为空。`data.failed_operation_id` 用于引用导致整个 Run 失败的调用，无法关联时为 `None`。模型或工具失败事件保存成功后，Loop 或 Executor 抛出携带调用标识及原始异常的 `OperationExecutionError`。其中 `ToolInputValidationError` 由 Loop 捕获并反馈给模型。其余传播到 Runtime 的调用错误会被解包，结束事件与 Run 摘要保留原始异常类型和消息。即使此前发生过参数错误，最终状态为 `completed` 或 `stopped` 的结束事件也不携带失败信息。只有 Run 以 `failed` 结束时才使用 `stop_reason="error"`。

### 事件存储

两种实现位于 `src/harness/runtime/event_store.py`，均提供异步接口 `append(event)` 和 `list_events(run_id)`。存储按追加顺序返回事件，不生成或排序 `seq`，也不校验序号连续性和调用配对。当前执行链由 Recorder 分配序号，整组事件的调用配对校验尚未实现。

| 实现 | 保存方式 | 数据隔离 |
| --- | --- | --- |
| `MemoryEventStore` | 按 `run_id` 分组保存在当前实例的内存中 | 写入和读取均深拷贝，修改原事件或查询结果不影响内部记录 |
| `JsonEventStore` | 在构造时指定的目录中，为每个 Run 追加写入 `{run_id}.jsonl` | 写入时序列化，读取时重新解析为独立事件；新 Store 实例可重载文件 |

JSONL 使用 UTF-8 编码，每条事件占一个物理行并以换行符结束，正文中的换行由 JSON 转义。文件存储限制 `run_id` 只能包含字母、数字、下划线和连字符。查询不存在的文件返回空列表且不创建目录；读取时遇到无效 JSON、事件校验失败、Run ID 不一致、非法编码或 I/O 错误会报错，不跳过损坏记录。

追加前先完成序列化，再检查已有非空文件的最后一个字节是否为换行符；此检查不代表历史内容全部合法。部分写入可能留下不完整的末行，此时读取报错，继续追加也会被拒绝。已有完整前缀仍保留在磁盘，但当前 API 不返回有效前缀，也不自动修复文件。

当前按单个 Run 单写入者使用，异步接口内部仍执行同步文件 I/O。关闭文件会刷新 Python 缓冲，但没有 `fsync`、并发写入协调或断电级持久性保证。`demo.py` 已配置 `data/events/`，首次追加事件时按需创建目录和文件。

### RunRecorder

实现位于 `src/harness/runtime/run_recorder.py`。每个 Recorder 绑定一个新 `run_id` 和事件存储；同一个实例必须按顺序 `await record()`，不用于恢复已有 Run 的序号。

- `record(event_type, data, *, step=None, operation_id=None)` 使用当前序号和带时区的 UTC 时间构造 `RunEvent`，复用已有模型校验，再调用 Store 追加。保存成功后推进序号并返回事件。
- 构造事件时校验失败，不调用 Store、不消耗序号，也不禁用 Recorder。
- 追加时发生普通异常，将 Recorder 标记为不可用，并以 `EventRecordingError` 保留底层异常原因。后续记录请求会在访问 Store 前被拒绝。
- 写入期间取消，也会禁用 Recorder，并原样传播 `CancelledError`。报错或取消不能证明事件完全没有写入，因此不会自动重试。
- `new_operation_id()` 生成 UUID；调用方负责为同一次模型或工具调用复用该值。Recorder 不执行模型或工具，不计算调用耗时，也不验证开始／结束配对。

### Runtime 接入与保存顺序

`AgentRuntime` 构造时必须传入 `event_store`，每次 `run()` 创建独立 Recorder，并通过 `loop.run(request, recorder=recorder)` 传入 Loop。当前流程为：

```text
保存 running RunRecord
→ 保存 run.started
→ 执行 Loop，按模型和工具调用追加 model.*、tool.* 事件
→ 保存 run.finished
→ 保存最终 RunRecord
→ 返回
```

Loop 给出最终回答时，Runtime 保存 `completed`。因模型轮数、工具预算或输出截断而停止时，Runtime 保存 `stopped`，并将 `LoopResult.stop_reason` 同步到 `run.finished`。Loop 抛出普通执行异常时，Runtime 保存 `failed`、`error`、异常类型和消息。`_finish_run()` 先保存结束事件，再保存最终摘要。失败分支在异常处理期间调用它，使再次发生保存错误时保留原始执行异常上下文。

| 失败位置 | 当前行为 |
| --- | --- |
| 保存 running 摘要 | 异常向外传播，不写开始事件、不执行 Loop |
| 保存 `run.started` | 异常向外传播，不执行 Loop；已保存的摘要保持 running，事件文件可能留下部分写入 |
| 保存 `run.finished` | 异常向外传播，不保存最终摘要；事件是否完整写入不能仅凭异常判断 |
| 保存最终摘要 | 异常向外传播；结束事件已经追加成功，文件摘要可能仍为 running |
| Loop 抛出 `EventRecordingError` | 原样向外传播，不尝试再记录结束事件或最终摘要 |
| 执行取消 | 取消信号向上传播，不生成专门的取消状态；可能留下 running 摘要和不完整的事件序列 |

RunRecord 与事件文件没有跨文件事务。`running` 只表示摘要尚未记录最终状态，不能单凭它断言任务仍在执行；程序目前也不会根据事件自动修复摘要或恢复任务。

### Loop 模型事件与异常边界

`AgentLoop.run()` 必须接收当前 Run 的 Recorder。`step` 从 1 开始随轮次递增，每次模型调用生成新的 `operation_id`，并在开始和结束事件中复用这两个值。Recorder 继续为整个 Run 分配连续的 `seq`，因此 `seq` 和 `step` 是不同的计数。

每次调用的流程为：

```text
保存 model.started
→ 开始 perf_counter() 计时
→ await provider.generate(current_request)
→ 停止计时
  ├─ 成功：保存 model.succeeded，再处理响应与工具调用
  └─ 业务失败：保存 model.failed，再抛出 OperationExecutionError
```

- `duration_ms` 覆盖完整的 `generate()`，包括请求转换、模型请求和响应解析，不包含事件持久化时间；底层 SDK 的重试未拆成独立事件。
- `model.succeeded` 保存 Provider 解析后的 `finish_reason`、`content`、工具调用列表和 `usage`；没有用量信息时保留 `None`。`finish_reason="length"` 仍属于模型调用成功，但当前 Provider 会清空其正文和工具调用列表；事件保留截断标记与用量，随后 Run 以 `output_truncated` 停止，截断响应不加入消息历史。
- `model.started` 保存失败时不会调用 Provider；成功事件保存失败时不会继续执行工具或请求下一轮模型。结果事件的保存位于 Provider 的业务 `try/except` 外，避免把存储故障误记为模型失败。
- Provider 的普通异常会生成 `model.failed`，之后以 `raise ... from exc` 保留异常原因。`EventRecordingError` 直接传播；模型调用取消时传播 `CancelledError`，不会补写模型失败或 Run 结束事件。
- 工具执行在模型调用异常处理范围之外，工具失败不会生成 `model.failed`；工具自己的开始和结束事件由 ToolExecutor 记录。

### ToolExecutor 工具事件与异常边界

`ToolExecutor.execute(call, *, allowed_tool_names, recorder, step)` 接收 Loop 传入的同一个 Recorder 和当前轮次，每次生成独立的 `operation_id`。同一轮的多个工具共享 `step`，但各自使用不同的调用标识；`tool_call_id` 保留模型响应中的工具调用 ID，用于关联返回给模型的 `ToolMessage`。

```text
保存 tool.started
→ 开始 perf_counter() 计时
→ validation：权限、注册与 JSON Schema 参数校验
→ execution：await tool.execute(call.tool_input)
→ result_validation：检查返回值为字符串，构造 ToolMessage
→ 停止计时
  ├─ 成功：保存 tool.succeeded，再返回 ToolMessage
  ├─ Schema 入参违规：保存 tool.failed，再抛出 ToolInputValidationError
  └─ 其他普通失败：保存 tool.failed，再抛出 OperationExecutionError
```

- 开始事件在权限和参数校验之前保存，因此被拒绝的调用也有事件；保存失败时不会执行工具。
- `duration_ms` 覆盖上述三个阶段，不包含开始或结束事件的存储时间。成功事件保存实际返回内容，空字符串也是合法结果。
- 普通失败记录当前 `stage`、原始异常类型和消息；包装异常通过 `raise ... from exc` 保留原因。Schema 入参错误由 Loop 反馈给模型，其余调用错误传播到 Runtime，关联导致 Run 失败的工具调用。
- 成功事件的保存位于业务 `try/except` 外。若保存失败，Loop 不会追加这次结果或继续执行后续工具／模型，也不会生成伪造的 `tool.failed`。
- 失败事件保存错误会直接传播，保留原始业务异常上下文；`EventRecordingError` 和取消信号不归类为普通工具失败。取消可能只留下开始事件。

一次模型请求一个工具、工具成功、下一轮模型给出回答时，事件示例如下。A、B、C 表示不同的调用 ID：

```text
seq=1  run.started
seq=2  model.started     step=1  operation_id=A
seq=3  model.succeeded   step=1  operation_id=A
seq=4  tool.started      step=1  operation_id=B
seq=5  tool.succeeded    step=1  operation_id=B
seq=6  model.started     step=2  operation_id=C
seq=7  model.succeeded   step=2  operation_id=C
seq=8  run.finished
```

### 工具输入错误反馈

当前只恢复 `ToolExecutor` 在调用 `validate_tool_input()` 时产生的 `jsonschema.ValidationError`。工具已通过权限及注册检查，参数已被 Provider 解析为字典，且尚未进入 `tool.execute()`。具体流程为：

```text
模型提出不符合 Schema 的参数
→ Executor 保存 tool.started、tool.failed，保留原始校验错误
→ 抛出 ToolInputValidationError，携带 operation_id、original_error、model_message
→ Loop 将说明写入匹配原 tool_call_id 的 ToolMessage.content
→ 本轮工具请求处理完毕且还有模型轮次时，再请求模型
→ 模型可提出修正后的调用，有剩余额度时分配新的 operation_id 并执行
```

错误说明包含参数位置和校验原因，当前 Provider 会将 `content` 发送给模型。遇到入参错误后，Loop 继续按剩余额度处理同轮的其他请求，遇到致命错误则立即停止。失败尝试只记录 `tool.failed` 作为该次调用的结束事件。模型可以根据反馈重新决策，纠错后正常回答时 Run 仍可为 `completed`。

Schema 自身无效、工具未允许或未注册、Provider 无法解析参数 JSON、工具内部异常（包括同名 `ValidationError`）、返回值类型错误仍终止 Run。网页提取失败、URL 业务校验和网络错误也尚未纳入恢复范围。`stage="validation"` 同时包含权限、注册和入参检查，不能仅凭阶段判断是否可恢复。

`tool.failed` 必须保存成功，Loop 才能收到可恢复异常。事件写入失败会传播 `EventRecordingError`，取消继续传播 `CancelledError`；两者都停止推进，可能留下 running 摘要和不完整事件序列，不生成可继续执行的错误工具消息。

Loop 和 ToolExecutor 均遵循“调用前保存开始事件、进入下一步前保存结果事件”的顺序；事件保存失败会停止推进，并与业务调用失败区分。开始和结束是否配对、失败引用是否指向已有调用，仍需结合整组事件检查。只有开始而没有结束的调用记录表示结果未知，不能据此判断未执行或可以安全重试。

## 工具调用预算

一次模型响应可以请求多个工具。在创建 `AgentLoop` 时，可以分别限制每个 Run 的模型调用轮数和工具尝试次数。

```python
loop = AgentLoop(
    provider=provider,
    tool_executor=executor,
    max_steps=3,
    max_tool_calls=1,
)
```

`max_tool_calls` 默认为 `None`，表示不限次数。也可以传入非负整数，`0` 表示模型可以直接回答，所有工具请求都会跳过。每次 `run()` 从零开始计数，同一 Run 的各轮共用额度。

Loop 按请求顺序处理，每次交给 `ToolExecutor` 前消耗一次额度，入参校验失败也算一次。超额请求会得到一条带原 `tool_call_id` 的跳过说明。模型提出的请求保存在 `model.succeeded` 中，跳过说明保存在 `result.messages` 中。跳过的请求不会进入 Executor，也不会产生 `tool.*` 事件。

**还有模型轮次时，Loop 根据本轮开始处理工具请求时的剩余额度决定是否继续。** 下面两条验收都将 `max_tool_calls` 设为 1。

| 场景 | 第一轮 | 第二轮 | 最终结果 |
| --- | --- | --- | --- |
| 同轮用完额度，`max_steps=2` | 请求 3 次，执行第 1 次，跳过后 2 次 | 模型收到 1 条实际结果和 2 条跳过说明，直接回答 | `completed` |
| 新一轮开始时额度已耗尽，`max_steps=3` | 请求并执行 1 次 | 模型再请求 2 次，Loop 补齐两条跳过说明后立即停止 | `stopped / max_tool_calls`，共请求模型 2 次 |

若本轮开始时还有额度，但处理完工具后模型轮次已用尽，Run 以 `stopped / max_steps` 结束。因工具预算停止时，`final_text` 和 `error` 均为 `None`，Run 摘要与 `run.finished` 记录相同的停止原因。

## 已注册工具

| 工具 | 输入 | 输出 |
| --- | --- | --- |
| `get_current_time` | `timezone`：Schema 要求提供时区名称，例如 `Asia/Shanghai` | 带时区偏移的 ISO 格式日期和时间 |
| `web_search` | `query`：必填，不能以空白开头；`max_results`：可选，1–10，默认 5 | JSON 字符串，包含查询词及结果列表；每项有 `title`、`url`、`snippet` |
| `read_web` | `url`：必填，必须使用 HTTP 或 HTTPS 协议并包含主机名 | JSON 字符串，包含 `requested_url`、`url`、`content`、`extracted_chars`、`returned_chars`、`truncated` |

网页搜索固定使用 `topic=general` 和 `search_depth=basic`。返回的是搜索片段，不能据此声称已读取或核实网页全文。

网页阅读固定使用 `extract_depth=basic` 和 `format=markdown`，每次请求一个 URL。除了检查 HTTP 状态，还检查 `failed_results`；即使 HTTP 200，提取失败或正文为空也会报错。搜索与阅读工具互不调用，由模型选择调用顺序；入口为两者复用 HTTP 客户端和 Tavily 密钥。

`ReadWebTool` 的 `max_chars` 由程序构造时配置，默认 12,000，按字符而非 token 计数。`extracted_chars` 是 Tavily 返回正文的字符数，`returned_chars` 是裁剪后交给模型的字符数。`truncated=False` 只表示工具没有再次裁剪，不能证明提取服务获得了网页全部内容。当前没有分页、按位置续读或章节定位；重复读取相同长页面仍会返回开头部分。正文长度限制发生在收到并解析响应之后，不是网络响应大小上限。

搜索与阅读请求均通过 HTTPX 设置连接超时 5 秒、其他超时项 20 秒；阅读请求还向 Tavily 传入 10 秒的提取超时。这些都不是整次 Run 的总时限。HTTP 错误、网络异常或结果解析异常会向上传递，当前 Runtime 将本次 Run 记录为 `failed`，不会将错误转换为工具消息让模型尝试其他办法。两个工具尚无自动重试。

## 持久化与会话行为

演示入口当前使用的数据目录位于 `demo.py` 所在目录下，首次运行时按需创建：

| 路径 | 保存内容 | 更新方式 |
| --- | --- | --- |
| `data/session.json` | 会话 ID、创建/更新时间、已提交的完整消息历史 | 首次初始化、正常完成一轮并保存历史、执行 `/clear` 时更新 |
| `data/runs/{run_id}.json` | 当次 Run 的请求快照、状态、结果或错误 | 先写 `running`，结束后以最终记录覆盖同一个文件 |
| `data/events/{run_id}.jsonl` | 当次 Run 的生命周期、模型和工具调用事件 | 按实际执行顺序追加 `run.*`、`model.*` 和 `tool.*`；存储故障或取消可能中断记录 |

- 启动时加载已有会话；会话文件不存在则创建空会话。文件损坏或不可读时明确报错并结束启动，不会静默覆盖为空会话。
- 仅 `completed` 且会话保存成功的轮次进入后续上下文；`failed`、`stopped` 或存储异常都保留此前历史。
- `/clear` 保存空历史，保留当前 `session_id` 和工具配置，也保留已有 Run 摘要和事件文件。清空保存失败时，内存历史保持原值。
- Run 摘要或事件保存失败均向外抛出异常，当前轮次不进入会话历史；具体保存顺序和可能遗留的记录见上述 Runtime 接入说明。
- 会话保存失败时，`SessionSaveError` 携带已完成的 Run，入口仍展示回答；已保存的 Run 保留，下一轮继续使用此前历史。
- `JsonSessionStore` 和 `JsonRunStore` 均通过同目录临时文件替换目标文件；`JsonEventStore` 使用追加写入。会话、Run 摘要与事件分别保存，没有跨文件事务，也不提供断电级持久性保证。

按 ID 查询摘要由 `JsonRunStore.get(run_id)` 提供，返回 `RunRecord` 或在文件不存在时返回 `None`；事件通过 `JsonEventStore.list_events(run_id)` 查询。当前没有终端查询命令。摘要文件只保留最新状态，JSONL 文件按顺序追加事件；程序不会自动判定遗留 running 记录的结果或恢复执行。

`data/` 已被 Git 忽略。重启可加载已保存会话继续聊天，但不能从某次未完成 Run 的中途继续执行。

## 快速开始

### 1. 准备环境

使用 Python 3.12 和 uv；仓库的 `.python-version` 当前指定 3.12，已有回归测试在 Python 3.12 下通过。

兼容性说明：`pyproject.toml` 仍声明 Python 3.10 及以上，但会话模型使用了 Python 3.11 才提供的 `typing.Self`，因此当前代码不兼容 Python 3.10；元数据与实现的版本要求尚待统一。

在项目根目录执行：

```bash
uv sync
```

依赖由 `pyproject.toml` 声明，`uv.lock` 记录锁定版本。

### 2. 配置模型与网页工具

在项目根目录创建 `.env`，与 `demo.py` 同级：

```dotenv
DEEPSEEK_API_KEY=替换为你的密钥
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=替换为账号可用的模型名称
TAVILY_API_KEY=替换为你的Tavily密钥
```

| 配置项 | 是否必需 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` | 是 | 模型服务的访问密钥 |
| `DEEPSEEK_MODEL` | 是 | 实际调用的模型名称 |
| `DEEPSEEK_BASE_URL` | 否 | 默认使用 `https://api.deepseek.com` |
| `TAVILY_API_KEY` | 是 | 搜索与网页提取共用的 Tavily 密钥；当前入口启动时即检查，未配置会退出 |

入口从自身所在目录加载 `.env`；已有系统环境变量优先，不会被文件中的同名变量覆盖。`.env` 已被 Git 忽略，不要将真实密钥提交到仓库。

当前入口固定启用时间、搜索和网页阅读三个工具，即使只想聊天或查询时间，也需要配置 Tavily 密钥。仓库的 `.env.example` 目前为空，请按上面的示例创建 `.env`。

### 3. 运行

```bash
uv run python demo.py
```

程序先显示会话 ID 和已加载的历史消息数量，然后持续接收输入。例如：

```text
请输入任务：请用时间工具查询 Asia/Shanghai 当前时间。
请输入任务：上一条查询的是哪个时区？
请输入任务：搜索 Agent Harness 的相关资料，最多返回 3 条，并列出来源链接。
请输入任务：请调用 read_web 阅读 https://docs.tavily.com/documentation/api-reference/endpoint/extract ，说明主要用途，并注明正文是否被截断。
请输入任务：搜索 Tavily Extract 的官方文档，选择相关链接并阅读，再总结搜索与网页提取的区别，附上来源。
请输入任务：/exit
```

每轮显示执行 ID、执行状态、停止原因，以及最终回答或错误信息。正常保存后，再次运行同一入口会加载已有历史继续对话；输入 `/clear` 清空会话历史，输入 `/exit` 或发送 EOF 退出。按 `Ctrl+C` 可以中断进程，但不会生成专门的取消状态。

一次模型调用直接给出正常回答且保存成功后，可用终端显示的 `run_id` 核对 `data/runs/{run_id}.json` 与 `data/events/{run_id}.jsonl`：摘要应为 `completed`，事件依次为 `run.started`、`model.started`、`model.succeeded`、`run.finished`，序号为 1–4。两条模型事件的 `step` 均为 1，`operation_id` 相同；Run 级事件的这两个字段为空。

如果经过多轮模型调用，应看到每轮成对的模型事件，step 递增、不同调用使用不同的 operation_id，所有事件的 seq 连续。工具事件沿用提出该调用的模型 step，并使用独立的 operation_id；`tool.started` 保存名称、模型工具调用 ID 和输入，`tool.succeeded` 保存结果。导致 Run 终止的模型或工具错误保存成功时，末尾是对应的 `model.failed` 或 `tool.failed`，随后是 `run.finished`；结束事件的 `failed_operation_id` 指向失败调用，错误类型和消息与原始异常一致。Schema 入参错误的 `tool.failed` 后可以继续出现模型和工具事件，最终 `completed` 或 `stopped` 的结束事件不携带失败引用。连续两次输入会创建不同 Run，各自从序号 1 开始。

这个入口会向模型服务发送真实请求，调用搜索或阅读工具时也会向 Tavily 发送查询或网页 URL，使用相应账户额度。`demo.py` 目前设置 `max_steps=5`，每个 Run 最多请求模型 5 次。工具预算使用默认值 `max_tool_calls=None`。要限制工具尝试次数，可以在构造 `AgentLoop` 时设置[工具调用预算](#工具调用预算)。

## 目录结构

```text
my_harness_system/
├── demo.py                       # 多轮终端入口与依赖组装
├── pyproject.toml                # 项目配置与依赖
├── uv.lock                       # 依赖锁定文件
├── Makefile                      # 测试命令
├── src/harness/
│   ├── provider/
│   │   ├── models.py             # 模型输入、响应、消息与工具调用类型
│   │   └── deepseek_provider.py  # DeepSeek 接入
│   ├── tool/
│   │   ├── models.py             # 工具定义
│   │   ├── executor.py           # 工具注册、校验、执行与调用事件
│   │   ├── current_time.py       # 当前时间工具
│   │   ├── web_search.py         # Tavily 网页搜索工具
│   │   └── read_web.py           # Tavily 网页正文提取与截断
│   ├── runtime/
│   │   ├── models.py             # LoopResult 与 RunRecord
│   │   ├── event.py              # RunEvent、八种事件数据模型与映射校验
│   │   ├── event_store.py        # MemoryEventStore 与 JsonEventStore（JSONL）
│   │   ├── run_recorder.py       # 每个 Run 的事件构造、序号分配与写入协调
│   │   ├── errors.py             # 调用失败标识、原始异常与参数错误反馈
│   │   ├── loop.py               # Agent 循环、模型调用事件与耗时
│   │   ├── runtime.py            # 执行生命周期、Run 事件与摘要保存顺序
│   │   └── store.py              # MemoryStore 与 JsonRunStore
│   ├── session/
│   │   ├── models.py             # SessionRecord
│   │   ├── chat_session.py       # 多轮上下文与历史提交
│   │   └── store.py              # JsonSessionStore
│   └── gateway/                  # 预留包，尚未实现请求路由
├── data/                         # 运行时生成，Git 忽略
│   ├── session.json              # 固定会话记录
│   ├── runs/                     # 每次执行的 JSON 摘要
│   └── events/                   # 每次执行的 JSONL 生命周期、模型和工具调用事件
└── tests/
    ├── harness_test_support.py   # 模拟模型客户端、确定性工具与组装辅助
    ├── test_provider_models.py   # 工具调用数据模型
    ├── test_runtime_integration.py # 执行链与请求快照
    ├── test_chat_session.py      # 多轮会话及历史提交边界
    ├── test_session_store.py     # 会话文件读写与故障处理
    ├── test_run_persistence.py   # Run 文件存储与持久化集成
    ├── test_run_event_models.py  # 事件上下文、八类数据校验与 JSON 往返
    ├── test_event_store.py       # 事件追加、重载、隔离与文件故障
    ├── test_run_recorder.py      # 序号、时间、调用标识、失败停用与取消
    ├── test_runtime_events.py    # 生命周期事件、保存顺序、故障与异常链
    ├── test_loop_events.py       # 模型调用事件、计时、失败关联、存储故障与取消
    ├── test_tool_executor_events.py # 工具事件、三个失败阶段、多工具与存储故障
    ├── test_tool_input_recovery.py # 参数纠错、步数限制、多调用及致命错误边界
    ├── test_web_search.py        # 搜索行为及参数校验失败的工具事件
    ├── test_read_web.py          # 网页提取行为及参数校验失败的工具事件
    └── test_web_tools_integration.py # 搜索后阅读、失败 Run 与事件文件重载
```

## 测试

```bash
uv run python -m unittest discover -s tests -v
```

也可以在完成环境安装后执行：

```bash
make test
```

2026-12-13 执行 `.venv/bin/python -B -m unittest discover -s tests -q`，**189 个正式测试全部通过**。其中两条 Runtime 集成测试覆盖[工具调用预算](#工具调用预算)的完成与停止场景。结束事件测试检查 3 种终态与 5 种停止原因的全部 15 个组合，只有 `stopped` 可以搭配 `max_tool_calls`。参数化子用例不额外计数。

| 测试文件 | 数量 | 主要覆盖 |
| --- | --- | --- |
| `test_provider_models.py` | 3 | ToolCall 默认参数、必填 ID、默认字典隔离 |
| `test_runtime_integration.py` | 13 | 模型与工具执行链、同轮超额后完成、跨轮预算耗尽后停止、最后一步参数错误反馈、请求快照、存储异常 |
| `test_chat_session.py` | 13 | 跨轮上下文、工具历史、会话隔离、重载、清空与保存失败 |
| `test_session_store.py` | 5 | 会话 JSON 读写、无效文件、读取错误、写入与替换失败 |
| `test_run_persistence.py` | 16 | Run 重载与覆盖、ID 校验、文件故障、会话关联、保存失败与取消 |
| `test_run_event_models.py` | 29 | 事件上下文、八类数据映射、状态与原因组合、耗时校验、模型响应、默认值隔离与 JSON 往返 |
| `test_event_store.py` | 23 | 内存深拷贝、追加顺序、第二次追加与重载、Run 隔离、UTF-8 与换行、损坏记录、读写错误及部分写入 |
| `test_run_recorder.py` | 14 | 序号与 step 区分、UTC 时间、UUID、Run 隔离、数据隔离、校验失败、写入失败后的停用、取消、业务失败事件及 JSONL 重载 |
| `test_runtime_events.py` | 14 | 生命周期事件与摘要一致性、保存顺序、停止原因、原始错误、Run 隔离、存储故障、异常链、取消、JSON 重载与会话历史保护 |
| `test_loop_events.py` | 13 | 模型响应与用量、事件配对、多轮调用 ID、计时、原始错误和失败引用、解析失败、三种模型事件写入故障、截断、步数上限、工具失败隔离与取消 |
| `test_tool_executor_events.py` | 12 | 工具结果与耗时、三个失败阶段、异常链、跨 Run 隔离、同轮多个工具中途失败、三种工具事件写入故障、取消及收尾故障 |
| `test_tool_input_recovery.py` | 8 | 纠错后完成、失败事件保留、反复错误步数限制、同轮结果对应、Schema 无效、工具内部同名异常、恢复后权限／注册错误、失败事件写入故障与取消 |
| `test_web_search.py` | 10 | 搜索请求与结果转换、数量限制、空结果、参数校验失败的工具事件及异常链、网络及 HTTP 错误、无效响应 |
| `test_read_web.py` | 13 | 提取请求、URL 校验、参数校验失败的工具事件及异常链、正文截断边界、空正文、HTTP 200 提取失败、网络及 HTTP 错误、无效响应 |
| `test_web_tools_integration.py` | 3 | 搜索后阅读、工具结果传回模型、完成及失败 Run 保存；搜索成功后阅读失败的事件和摘要文件重载 |

测试使用模拟模型客户端、确定性工具、HTTPX `MockTransport` 和临时目录，不读取实际会话文件、不调用真实模型或 Tavily API，也不需要真实密钥。网页工具执行真实的参数处理、请求构造和结果解析逻辑，HTTP 响应由测试提供；网络超时和连接失败通过注入异常验证，不代表测量了真实网络等待时间。重载通过重新创建 Store、Session 等对象验证；取消通过 asyncio 任务取消验证。

事件模型、存储及 Recorder 测试均已保存到 `tests/`。Recorder 测试从返回值、存储内容和异常观察行为，包含“事件已保存后才报错”和“写入期间任务取消”的故障注入；这些结果不能视为进程崩溃或断电验收。

`test_runtime_events.py` 通过真实 Runtime、Loop、Provider 和 Executor，搭配模拟模型及可注入故障的存储，验证自动 Run 事件内容、事件／摘要保存顺序、存储错误传播、双重异常链、取消、JSON 重载和事件故障后的会话历史保护。模型失败的测试已适配 `OperationExecutionError`，并检查结束事件保留原始错误类型和消息。

`test_loop_events.py` 和 `test_tool_executor_events.py` 在公开的 Loop、Executor、Runtime 和 Store 接口上验证模型／工具事件。使用可推进的时钟区分调用耗时与事件存储耗时；故障注入覆盖三种开始／结果事件在追加前报错和追加成功后报错，检查执行停止、摘要保持 running、原始异常链以及未生成伪造的后续事件。取消测试使用有超时保护的 asyncio 同步与清理，不依赖真实等待时长。

`test_tool_input_recovery.py` 使用真实 Runtime、Loop、Provider 和 Executor，检查错误说明实际进入模型请求的 `content`、原调用 ID 对应、修正调用的新 operation_id，以及 `tool.failed` 与最终 completed 的 Run 共存。同轮有效／无效调用覆盖两种顺序；失败事件写入故障和取消均覆盖写入前与已写入后的中断，确认不会继续执行其他工具或请求模型。无效 Schema、工具内部同名校验异常、权限／注册错误仍为致命错误。本批测试使用预设模型响应，不代表真实模型必然能够纠错。

`test_web_search.py` 和 `test_read_web.py` 各有一个 Executor 参数校验测试，已传入 Recorder 和 step，检查 `OperationExecutionError.original_error`、异常原因、`tool.started → tool.failed` 配对、step、operation_id、`stage="validation"`，并确认未发送 HTTP 请求。

失败过程重载测试使用真实搜索、阅读工具与模拟 HTTP 响应，覆盖同一轮或跨轮调用中的 HTTP 503 和 HTTP 200 提取失败。工具执行完毕后重新创建 `JsonRunStore` 和 `JsonEventStore`，断言搜索结果仍存在、阅读失败阶段和耗时正确、事件序号连续、调用配对和失败引用准确，且失败后没有继续请求模型。该测试验证文件重载，不代表真实服务、独立进程重启或崩溃恢复已验收。

此前真实调用已完成两项手工验收，并核对了本地 Run 中的工具调用与结果：一次直接调用 `read_web`；一次先调用两次 `web_search`，再调用两次 `read_web`，最终均正常完成。三个被读页面都触发了 12,000 字符截断，模型能够报告截断状态。这仅验证基本工具链可用，不代表回答中的每条结论均已核实，也不代表所有网页均可提取。本次文档更新未重新调用真实模型或 Tavily，也未新增生命周期事件的真实入口验收记录。本地 Run 位于 Git 忽略的 `data/` 中；真实模型终端重启、进程崩溃和断电场景尚未完成端到端验收，尚无系统性的研究任务效果评估。

## 当前限制

- Runtime、Loop 和 ToolExecutor 已记录完整执行链中的对应事件；成功保存的中间工具结果可以从事件中读取，但没有自动整理调用过程的界面、摘要修复、检查点或中断续跑。
- Runtime、Loop 和 ToolExecutor 已有事件回归测试，具体搜索／阅读失败场景已通过模拟 HTTP 的文件重载验收；真实服务和进程故障验收仍待进行。RunRecorder 只适用于新 Run 的串行记录，尚无已有序号恢复、并发写入或整组事件一致性校验。
- 截断状态和用量保存在 `model.succeeded` 中，但当前 Provider 丢弃了截断正文和工具请求，无法从事件恢复它们；模型用量可能为 `None`，未汇总到 Run，也未换算成本，因此现有记录不是完整调用审计或成本追踪。
- 终端入口使用一个固定会话文件，没有多会话选择或并发写入协调；JSON 存储没有数据库、索引或迁移机制。
- **上下文与记忆**：每轮发送完整已保存历史，尚无 token 预算、上下文裁剪或摘要。会话历史可以重载，但没有跨会话长期记忆的提取、检索、更新和失效机制。
- **工具权限与沙盒**：已有工具白名单和参数校验，但工具在主进程中串行执行，没有文件系统、网络或资源隔离，也没有按资源授权或人工审批流程。尚未提供 Shell 或模型生成代码执行工具。
- **执行控制**已覆盖模型轮数、工具尝试次数和 Schema 入参错误反馈。Schema 自身无效、权限或注册错误、工具业务与网络异常等仍会终止 Run。事件记录故障和取消向外传播。网页工具有各自的 HTTP 超时，Run 总超时、可记录的取消状态、用量预算及 Executor 自动重试尚待实现。
- **研究能力与产物**：已有搜索摘要和网页正文读取，长网页只返回前一段，尚无续读、行情或领域分析工具。成功的工具结果保存到执行事件，并在继续执行时加入消息上下文；没有独立的完整网页快照、研究产物和证据引用管理。
- **Agent 配置**：消息模型支持 system 角色，但入口尚未组装固定的 Agent 指令或加载 skills。
- 没有网页界面、HTTP 服务或用户鉴权；Gateway 目前只有骨架。
- 尚未实现任务队列、并发协调或独立于会话的长期任务进度管理。

## 后续方向

现阶段优先建设 Harness 框架，计划按以下顺序推进。

1. 设计 **Run 总超时与取消** 的处理流程，明确如何停止执行、向调用方传播，以及如何保存对应的事件和 Run 终态。
2. 完善**上下文管理**，控制历史消息与工具结果的体积，增加上下文预算、裁剪和摘要，保持工具请求与结果配对。
3. 设计**检查点与中断恢复**，明确需要保存的执行状态、恢复位置、工具副作用和安全重试规则，再实现续跑。

其他候选方向按实际需求安排：

- 用真实服务验收执行事件链、Schema 入参纠错和工具调用预算，核对终端结果和落盘事件。终端续聊、重启加载和清空历史也待用真实模型验收。
- 按业务需要扩展网页提取等工具错误的恢复，单独设计网络重试策略。
- 保存提取出的完整正文并支持分段续读，让模型能获取当前截断范围之外的内容。
- 独立保存可引用的研究证据和产物，单独设计跨会话长期记忆的读写与生命周期。
- 在接入 Shell 或模型生成代码执行前，设计并验证运行沙盒及资源权限策略；网页读取工具需明确 URL、重定向和响应大小限制。
- 逐步接入行情和研究分析工具，用固定研究任务评估完成度、证据质量、耗时和成本。
- 按实际需求增加多会话管理、skills 加载或更合适的存储实现，并统一 Python 支持版本声明。

