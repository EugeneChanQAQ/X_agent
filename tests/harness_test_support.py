"""测试替身只替换模型客户端；其余执行链使用真实实现。"""

from copy import deepcopy
from types import SimpleNamespace

from harness.provider.deepseek_provider import DeepSeekProvider
from harness.provider.models import LLMRequest, Message
from harness.runtime.event_store import MemoryEventStore
from harness.runtime.loop import AgentLoop
from harness.runtime.runtime import AgentRuntime
from harness.runtime.store import MemoryStore
from harness.tool.executor import ToolExecutor
from harness.tool.models import ToolDefinition


def model_response(content="完成", *, reason="stop", calls=None):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason=reason,
            message=SimpleNamespace(content=content, tool_calls=calls or []),
        )],
        usage=None,
    )


def tool_response(*, arguments='{"value":"证据"}', name="echo", call_id="call_1"):
    call = SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )
    return model_response(None, reason="tool_calls", calls=[call])


def tool_batch(*responses):
    """把若干单次工具请求组成同一条模型响应。"""
    return model_response(
        None,
        reason="tool_calls",
        calls=[
            call
            for response in responses
            for call in response.choices[0].message.tool_calls
        ],
    )


class ScriptedClient:
    """按顺序返回预设响应，保存发送到模型端的请求快照。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        self.requests.append(deepcopy(kwargs))
        if not self.responses:
            raise AssertionError("发生了未预期的额外模型调用")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class EchoTool:
    """确定性工具：不依赖时钟或网络，记录实际执行参数。"""

    def __init__(self, error=None):
        self.definition = ToolDefinition(
            name="echo",
            description="返回输入文本",
            input_schema={
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
                "additionalProperties": False,
            },
        )
        self.calls = []
        self.error = error

    async def execute(self, arguments):
        self.calls.append(deepcopy(arguments))
        if self.error is not None:
            raise self.error
        return arguments["value"]


class RecordingStore(MemoryStore):
    def __init__(self, fail_on=None):
        super().__init__()
        self.saved = []
        self.fail_on = fail_on

    async def save(self, record):
        if len(self.saved) + 1 == self.fail_on:
            raise OSError("模拟存储失败")
        await super().save(record)
        self.saved.append(record.model_copy(deep=True))


def build_runtime(
    responses, *, tool=None, max_steps=5, max_tool_calls=None, store=None, event_store=None,
):
    client = ScriptedClient(responses)
    tool = tool if tool is not None else EchoTool()
    store = store if store is not None else RecordingStore()
    runtime = AgentRuntime(
        loop=AgentLoop(
            DeepSeekProvider(client), ToolExecutor([tool]),
            max_steps=max_steps, max_tool_calls=max_tool_calls,
        ),
        store=store,
        event_store=event_store if event_store is not None else MemoryEventStore(),
    )
    return runtime, client, tool, store


class FailingEventStore(MemoryEventStore):
    """在指定事件追加前或追加后报错，仍通过真实 Store 读取结果。"""

    def __init__(self, event_type, *, after_save=False):
        super().__init__()
        self.event_type = event_type
        self.after_save = after_save
        self.attempted = []
        self.failure = OSError("模拟事件保存失败")

    async def append(self, event):
        self.attempted.append(event.model_copy(deep=True))
        failing = event.event_type == self.event_type
        if failing and not self.after_save:
            raise self.failure
        await super().append(event)
        if failing:
            raise self.failure


class ManualClock:
    """可推进的单调时钟，计时断言不依赖机器负载或真实 sleep。"""

    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class TimedEventStore(MemoryEventStore):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock

    async def append(self, event):
        # 模拟很慢的事件写入，确保其耗时没有混进调用耗时。
        self.clock.advance(10.0)
        await super().append(event)


def build_event_runtime(responses, **kwargs):
    """真实执行链及其公开入口，供模型／工具事件回归共用。"""
    runtime, client, tool, store = build_runtime(responses, **kwargs)
    return SimpleNamespace(
        runtime=runtime,
        client=client,
        tool=tool,
        store=store,
        events=runtime.event_store,
        request=LLMRequest(
            model="test-model",
            messages=[Message(role="user", content="执行任务")],
            tools=[tool.definition],
        ),
    )
