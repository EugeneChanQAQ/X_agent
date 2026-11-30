# My Harness System

一个用 Python 从零构建的个人 Agent Harness 项目。

当前已实现 **单 Agent 工具调用、多轮对话、会话历史持久化、Run 执行记录持久化、网页搜索和网页正文读取**，并提供终端演示入口。业务方向是个人交易研究助手；目前已跑通“搜索 → 选择链接 → 阅读正文 → 回答”的基本流程，实时行情和完整领域研究分析流程尚未实现。

进度核对日期：2026-11-30。当前进入执行事件记录阶段，已定义 `RunEvent` 公共数据模型及字段校验；具体事件数据、记录器、事件存储和执行链接入尚未完成。

## 当前能力

- **模型接入**：通过 `DeepSeekProvider` 转换内部请求与响应，异步调用模型；当前使用非流式响应。
- **执行循环**：根据模型响应执行工具，并把结果加入下一轮上下文；支持步数上限和输出截断停止。
- **工具执行**：注册工具、检查本次允许使用的工具、使用 JSON Schema 校验参数，并关联调用与结果。
- **时间工具**：演示入口已注册 `get_current_time`，可按指定时区返回带时区偏移的当前日期和时间。
- **网页搜索**：演示入口已注册 `web_search`，通过 Tavily 搜索接口返回标题、URL 和内容摘要；不读取网页全文，也不请求搜索服务生成答案。
- **网页阅读**：演示入口已注册 `read_web`，通过 Tavily Extract 提取单个 URL 的 Markdown 正文，默认最多返回前 12,000 个字符，并标明是否截断。模型可以自行选择搜索结果中的链接继续阅读，也可以直接阅读用户提供的 URL。
- **多轮会话**：`ChatSession` 为每条有效任务输入创建独立 Run，复用此前成功保存的消息历史，包括工具调用和结果。
- **会话持久化**：`JsonSessionStore` 保存固定会话，重启后加载历史；支持 `/clear` 清空历史和 `/exit` 退出。
- **Run 持久化**：`JsonRunStore` 按 `run_id` 保存执行状态、所属 `session_id`、原始请求快照，以及结果或错误；支持按 ID 读取。
- **内存存储**：保留 `MemoryStore`，读写使用深拷贝，供测试和内存运行场景使用；它保存 RunRecord，不是 Agent 的长期记忆模块。

已完成的演进顺序：最小执行闭环 → 时间工具 → 多轮会话 → 会话历史持久化 → Run 执行记录持久化 → 网页搜索 → 网页阅读及工具回归测试 → RunEvent 公共模型。运行时尚未产生或持久化逐步事件，检查点和中断续跑也尚未实现。

## 架构

演示入口使用以下执行链，箭头表示调用或读写关系：

```mermaid
flowchart TD
    Entry["demo.py：配置与终端交互"] --> Session["ChatSession：跨 Run 管理会话历史"]
    Entry --> SessionStore["JsonSessionStore：data/session.json"]
    Session --> SessionStore
    Session --> Runtime["AgentRuntime：管理一次执行"]
    Runtime --> RunStore["JsonRunStore：data/runs/{run_id}.json"]
    subgraph Execution["循环执行"]
        Loop["AgentLoop：推进模型与工具循环"]
        Provider["DeepSeekProvider：请求与响应转换"]
        Executor["ToolExecutor：校验与执行工具"]
        Loop --> Provider
        Loop --> Executor
    end
    Runtime --> Loop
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
| AgentRuntime | 保存请求快照与开始记录，调用 Loop，保存并返回结束记录；将 Loop 执行异常记录为失败 |
| AgentLoop | 请求模型、追加消息、串行执行工具、判断继续或停止 |
| DeepSeekProvider | 屏蔽供应商请求与响应格式，不负责执行工具或持久化 |
| ToolExecutor | 检查工具是否允许使用、是否已注册及参数是否合法，然后执行 |
| WebSearchTool | 调用 Tavily 搜索接口，将结果整理为包含 query 和 results 的 JSON 字符串 |
| ReadWebTool | 调用 Tavily Extract 接口，检查提取结果并返回正文、来源 URL、字符数及截断标记 |
| JsonSessionStore | 保存和加载固定会话的 ID、时间戳与有序消息 |
| JsonRunStore / MemoryStore | 保存和读取 RunRecord，不决定执行状态如何变化 |

一个 Session 包含多次 Run，一次 Run 又可能包含多次模型调用。Loop 返回 `LoopResult`，Runtime 将其与请求快照、会话 ID、执行 ID 和时间戳一起封装为 `RunRecord`：

| 执行状态 | 含义 |
| --- | --- |
| `running` | 已保存开始记录，尚未记录最终状态 |
| `completed` | Loop 正常完成并给出最终回答 |
| `stopped` | 达到 `max_steps` 或发生 `output_truncated` |
| `failed` | Loop 执行期间发生异常 |

`completed` 表示执行流程正常结束，不代表回答内容已经得到业务验证。

## 执行事件记录进度

本阶段目标：一次任务先搜索成功、再读取网页失败后，仍能从持久化记录中还原调用顺序、搜索结果、失败位置及调用耗时。该场景尚未达到验收标准。

设计上，一个 Run 对应一个 `RunRecord` 和多条 `RunEvent`，通过 `run_id` 关联。`RunRecord` 保留请求快照、状态和最终结果或错误摘要；`RunEvent` 保存执行过程中逐步发生的事实。

目前已在 `src/harness/runtime/event.py` 中实现公共模型：

| 字段 | 含义与当前校验 |
| --- | --- |
| `run_id` | 所属 Run 的标识，不能为空或纯空白 |
| `seq` | Run 内的事件序号，必须是从 1 起的正整数；当前只校验单条事件的取值 |
| `event_type` | 限定为下表中的八种事件类型 |
| `occurred_at` | 必须携带时区的事件时间 |
| `step` | 第几次模型调用，提供时必须是正整数 |
| `operation_id` | 配对同一次调用的开始与结束事件，提供时不能为空或纯空白 |
| `data` | `dict[str, JsonValue]`，具体事件的字段结构尚待细化 |

| 事件范围 | 已定义的类型 |
| --- | --- |
| Run | `run.started`、`run.finished` |
| 模型调用 | `model.started`、`model.succeeded`、`model.failed` |
| 工具调用 | `tool.started`、`tool.succeeded`、`tool.failed` |

模型拒绝未定义字段。Run 级事件的 `step` 和 `operation_id` 必须为空；模型和工具调用事件必须同时提供这两个字段。`seq` 和 `step` 使用严格整数校验，不接受字符串或布尔值。

尚待完成的部分：

- 为各类事件定义具体的 `data` 模型，并校验其与 `event_type` 的对应关系；下一步先定义工具开始、成功和失败的数据结构。
- 实现按 Run 创建的记录器和事件存储，负责序号分配、时间记录、追加保存与读取；跨事件的序号连续性和调用配对不由单条 `RunEvent` 校验。
- 接入执行链：计划由 Runtime 产生 Run 事件，Loop 产生模型调用事件，ToolExecutor 产生工具调用事件。当前三者尚未使用 `RunEvent`。
- 补充正式回归测试，验证事件重载后仍保留失败前的结果，以及事件写入失败、调用未结束等情况。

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

数据目录位于 `demo.py` 所在目录下，首次运行时按需创建：

| 路径 | 保存内容 | 更新方式 |
| --- | --- | --- |
| `data/session.json` | 会话 ID、创建/更新时间、已提交的完整消息历史 | 首次初始化、正常完成一轮并保存历史、执行 `/clear` 时更新 |
| `data/runs/{run_id}.json` | 当次 Run 的请求快照、状态、结果或错误 | 先写 `running`，结束后以最终记录覆盖同一个文件 |

- 启动时加载已有会话；会话文件不存在则创建空会话。文件损坏或不可读时明确报错并结束启动，不会静默覆盖为空会话。
- 仅 `completed` 且会话保存成功的轮次进入后续上下文；`failed`、`stopped` 或存储异常都保留此前历史。
- `/clear` 保存空历史，保留当前 `session_id` 和工具配置，也保留已有 Run 文件。清空保存失败时，内存历史保持原值。
- Run 保存失败会向外抛出异常。开始记录保存失败时不会调用模型；结束记录保存失败时可能留下 `running` 文件。
- 会话保存失败时，`SessionSaveError` 携带已完成的 Run，入口仍展示回答；已保存的 Run 保留，下一轮继续使用此前历史。
- 两类 JSON 存储均通过同目录临时文件替换目标文件。Run 和 Session 分别保存，没有跨文件事务，也不提供断电级持久性保证。

按 ID 查询由 `JsonRunStore.get(run_id)` 提供，返回 `RunRecord` 或在文件不存在时返回 `None`；当前没有终端查询命令。每个 Run 文件只保留最新记录，不是追加式事件日志。异常退出或取消后遗留的 `running` 只表示未记录到最终状态，程序不会自动判定失败或恢复执行。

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

这个入口会向模型服务发送真实请求；调用搜索或阅读工具时也会向 Tavily 发送查询或网页 URL，使用相应账户额度。当前每次 Run 的 `max_steps=5`，表示最多请求模型 5 次，并非最多执行 5 次工具调用；工具是否被调用由模型响应决定。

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
│   │   ├── executor.py           # 工具注册、校验与执行
│   │   ├── current_time.py       # 当前时间工具
│   │   ├── web_search.py         # Tavily 网页搜索工具
│   │   └── read_web.py           # Tavily 网页正文提取与截断
│   ├── runtime/
│   │   ├── models.py             # LoopResult 与 RunRecord
│   │   ├── event.py              # RunEvent 公共模型与校验，尚未接入执行链
│   │   ├── loop.py               # Agent 循环
│   │   ├── runtime.py            # 执行生命周期管理
│   │   └── store.py              # MemoryStore 与 JsonRunStore
│   ├── session/
│   │   ├── models.py             # SessionRecord
│   │   ├── chat_session.py       # 多轮上下文与历史提交
│   │   └── store.py              # JsonSessionStore
│   └── gateway/                  # 预留包，尚未实现请求路由
├── data/                         # 运行时生成，Git 忽略
│   ├── session.json              # 固定会话记录
│   └── runs/                     # 每次执行的 JSON 记录
└── tests/
    ├── harness_test_support.py   # 模拟模型客户端、确定性工具与组装辅助
    ├── test_provider_models.py   # 工具调用数据模型
    ├── test_runtime_integration.py # 执行链与请求快照
    ├── test_chat_session.py      # 多轮会话及历史提交边界
    ├── test_session_store.py     # 会话文件读写与故障处理
    ├── test_run_persistence.py   # Run 文件存储与持久化集成
    ├── test_web_search.py        # 搜索参数、结果转换与失败处理
    ├── test_read_web.py          # 网页提取、正文截断与失败处理
    └── test_web_tools_integration.py # 搜索后阅读及失败 Run 记录
```

## 测试

```bash
uv run python -m unittest discover -s tests -v
```

也可以在完成环境安装后执行：

```bash
make test
```

2026-11-27 执行 `make test` 时，**73 个测试全部通过**，其中网页工具相关测试 25 个：

| 测试文件 | 数量 | 主要覆盖 |
| --- | --- | --- |
| `test_provider_models.py` | 3 | ToolCall 默认参数、必填 ID、默认字典隔离 |
| `test_runtime_integration.py` | 11 | 模型与工具执行链、停止与失败、请求快照、存储异常 |
| `test_chat_session.py` | 13 | 跨轮上下文、工具历史、会话隔离、重载、清空与保存失败 |
| `test_session_store.py` | 5 | 会话 JSON 读写、无效文件、读取错误、写入与替换失败 |
| `test_run_persistence.py` | 16 | Run 重载与覆盖、ID 校验、文件故障、会话关联、保存失败与取消 |
| `test_web_search.py` | 10 | 搜索请求与结果转换、数量限制、空结果、参数校验、网络及 HTTP 错误、无效响应 |
| `test_read_web.py` | 13 | 提取请求、URL 校验、正文截断边界、空正文、HTTP 200 提取失败、网络及 HTTP 错误、无效响应 |
| `test_web_tools_integration.py` | 2 | 搜索后阅读、工具结果传回模型、完成及失败 Run 保存 |

测试使用模拟模型客户端、确定性工具、HTTPX `MockTransport` 和临时目录，不读取实际会话文件、不调用真实模型或 Tavily API，也不需要真实密钥。网页工具执行真实的参数处理、请求构造和结果解析逻辑，HTTP 响应由测试提供；网络超时和连接失败通过注入异常验证，不代表测量了真实网络等待时间。重载通过重新创建 Store、Session 等对象验证；取消通过 asyncio 任务取消验证。

2026-11-30 对 `RunEvent` 公共模型进行了 33 个临时校验用例检查，全部符合预期，JSON 序列化后重载也保持一致。这些检查尚未保存为 `tests/` 下的正式测试，不计入上面的 73 个测试；现有测试套件尚未覆盖 `RunEvent`。

真实调用已完成两项手工验收，并核对了本地 Run 中的工具调用与结果：一次直接调用 `read_web`；一次先调用两次 `web_search`，再调用两次 `read_web`，最终均正常完成。三个被读页面都触发了 12,000 字符截断，模型能够报告截断状态。这仅验证基本工具链可用，不代表回答中的每条结论均已核实，也不代表所有网页均可提取。本地 Run 位于 Git 忽略的 `data/` 中；真实模型终端重启、进程崩溃和断电场景尚未完成端到端验收，尚无系统性的研究任务效果评估。

## 当前限制

- Run 仍只保存开始和结束记录；`RunEvent` 目前仅完成公共模型，尚无逐步事件采集与持久化。失败记录保留原始请求和错误，但不包含完整中途消息；检查点和中断续跑尚未实现。
- 截断响应不进入结果消息历史，模型用量也未汇总到 Run，因此现有记录不是完整调用审计或成本追踪。
- 终端入口使用一个固定会话文件，没有多会话选择或并发写入协调；JSON 存储没有数据库、索引或迁移机制。
- **上下文与记忆**：每轮发送完整已保存历史，尚无 token 预算、上下文裁剪或摘要。会话历史可以重载，但没有跨会话长期记忆的提取、检索、更新和失效机制。
- **工具权限与沙盒**：已有工具白名单和参数校验，但工具在主进程中串行执行，没有文件系统、网络或资源隔离，也没有按资源授权或人工审批流程。尚未提供 Shell 或模型生成代码执行工具。
- **执行控制**：除模型步数限制和网页工具自身的 HTTP 超时外，没有统一的任务总超时、工具调用预算、用量预算或可记录的取消状态；没有 harness 层的错误分类与重试策略，工具异常会终止本次 Run。
- **研究能力与产物**：已有搜索摘要和网页正文读取，长网页只返回前一段，尚无续读、行情或领域分析工具。工具结果保存在消息中，没有独立的完整网页快照、研究产物和证据引用管理。
- **Agent 配置**：消息模型支持 system 角色，但入口尚未组装固定的 Agent 指令或加载 skills。
- 没有网页界面、HTTP 服务或用户鉴权；Gateway 目前只有骨架。
- 尚未实现任务队列、并发协调或独立于会话的长期任务进度管理。

## 后续方向

当前按以下顺序推进运行管理能力：

1. **执行事件记录**：细化事件数据模型，完成记录器、事件存储及执行链接入，验收“搜索成功后阅读失败仍能还原前一步结果”。同时明确事件写入失败和未结束调用的语义。
2. **错误处理与执行控制**：区分可反馈给模型的工具错误与必须终止的错误，再加入统一超时、取消和预算。
3. **上下文管理**：控制历史消息与工具结果的体积，增加上下文预算、裁剪和摘要。
4. **检查点与中断恢复**：明确需要保存的执行状态、工具副作用和安全重试规则，再实现续跑。

其他候选方向按实际需求安排：

- 补齐真实模型下的终端续聊、重启加载和清空历史验收，随功能演进维护网页工具与执行链回归测试。
- 保存提取出的完整正文并支持分段续读，让模型能获取当前截断范围之外的内容。
- 独立保存可引用的研究证据和产物，单独设计跨会话长期记忆的读写与生命周期。
- 在接入 Shell 或模型生成代码执行前，设计并验证运行沙盒及资源权限策略；网页读取工具需明确 URL、重定向和响应大小限制。
- 逐步接入行情和研究分析工具，用固定研究任务评估完成度、证据质量、耗时和成本。
- 按实际需求增加多会话管理、skills 加载或更合适的存储实现，并统一 Python 支持版本声明。

