from typing import Literal, Annotated

from pydantic import (
    BaseModel,
    field_validator,
    model_validator,
    ConfigDict,
    Field,
    AwareDatetime, # 必须携带时区
    JsonValue,
)

from harness.provider.models import LLMResponse, ToolCall



RunEventType = Literal[
    "run.started",
    "run.finished",
    "model.started",
    "model.succeeded",
    "model.failed",
    "tool.started",
    "tool.succeeded",
    "tool.failed",
]

# 添加复用的校验规则，给 tool 三个类复用字段校验
NonBlankString = Annotated[
    str,
    Field(min_length=1, pattern=r"\S"),
]

class EventData(BaseModel):
    """事件具体数据的公共配置"""
    model_config = ConfigDict(
        extra="forbid",
        allow_inf_nan=False,
    )

class ToolStartedData(EventData):
    """执行器开始处理一次工具调用"""

    tool_name: NonBlankString
    tool_call_id: NonBlankString

    # 工具没有参数也应该传入{}
    tool_input: dict[str, JsonValue]

class ToolSucceededData(EventData):
    """工具调用成功，记录实际返回给模型的内容。"""

    duration_ms: float = Field(
        ge=0,
        strict=True,
        allow_inf_nan=False,
    )

    # 空字符也可能是合法的工具结果
    content: str

class ToolFailedData(EventData):
    """工具调用失败，记录失败阶段和异常。"""

    duration_ms: float = Field(
        ge=0,
        strict=True,
        allow_inf_nan=False,
    )

    stage: Literal[
        "validation",
        "execution",
        "result_validation",
    ]

    error_type: NonBlankString

    error_message: str


class ModelStartedData(EventData):
    """开始一次模型调用"""
    model: NonBlankString

class ModelSucceededData(EventData):
    """模型调用成功返回，保存响应和耗时。"""
    duration_ms: float = Field(
        ge=0,
        strict=True,
        allow_inf_nan=False,
    )

    finish_reason: Literal[
        "stop",
        "length",
        "tool_calls",
    ]

    content: str | None = None # 模型请求调用工具时，可以没有文字内容
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def validate_response(self) -> "ModelSucceededData":
        LLMResponse(
            content=self.content,
            tool_calls=self.tool_calls,
            finish_reason=self.finish_reason,
            usage=self.usage,
        )
        return self

class ModelFailedData(EventData):
    """模型调用失败，保存耗时和异常。"""
    duration_ms: float = Field(
        ge=0,
        strict=True,
        allow_inf_nan=False,
    )
    error_type: NonBlankString

    error_message: str

class RunStartedData(EventData):
    """一次 Run 开始，记录所属会话。"""
    session_id: NonBlankString

class RunFinishedData(EventData):
    """一次 Run 结束，记录最终状态和停止原因。"""
    status: Literal[
        "stopped",
        "completed",
        "failed",
    ]

    stop_reason: Literal[
        "completed",
        "max_steps",
        "max_tool_calls",
        "output_truncated",
        "error",
    ]

    # 导致 Run 失败的调用；无法关联具体调用时为 None。
    failed_operation_id: NonBlankString | None = None

    error_type: NonBlankString | None = None
    error_message: str | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> "RunFinishedData":
        if self.status == "completed":
            if self.stop_reason != "completed":
                raise ValueError(
                    "completed 状态的 stop_reason 必须为 completed。"
                )

        elif self.status == "stopped":
            if self.stop_reason not in (
                "max_steps",
                "max_tool_calls",
                "output_truncated",
            ):
                raise ValueError(
                    "stopped 状态的 stop_reason 必须为 "
                    "max_steps、max_tool_calls 或 output_truncated。"
                )

        else:
            # status == "failed"
            if self.stop_reason != "error":
                raise ValueError(
                    "failed 状态的 stop_reason 必须为 error。"
                )

            if self.error_type is None or self.error_message is None:
                raise ValueError(
                    "failed 状态必须提供 error_type 和 error_message。"
                )

            return self

        # completed 和 stopped 都不应携带失败信息。
        if (
            self.failed_operation_id is not None
            or self.error_type is not None
            or self.error_message is not None
        ):
            raise ValueError(
                "completed 和 stopped 状态不能携带失败信息。"
            )

        return self


class RunEvent(BaseModel):
    """一次 Run 中发生的一条执行事件。"""
    # 拒绝未定义字段，及时发现字段名拼写错误
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1)
    seq: int = Field(ge=1, strict=True)
    event_type: RunEventType
    occurred_at: AwareDatetime
    step: int | None = Field(default=None, ge=1, strict=True)
    #同一次调用开始、成功或失败事件共享这个id
    operation_id: str | None = Field(default=None, min_length=1)
    # 具体事件数据，下一步再按事件类型细化结构。
    data: dict[str, JsonValue]

    @field_validator("run_id", "operation_id")
    @classmethod
    def validate_identifier(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("标识符不能是空白字符串。")
        return value

    @model_validator(mode="after")
    def validate_event_context(self) -> "RunEvent":
        is_run_event = self.event_type in (
            "run.started",
            "run.finished",
        )

        if is_run_event:
            if self.step is not None:
                raise ValueError("run 级事件的 step 必须为 None。")

            if self.operation_id is not None:
                raise ValueError("run 级事件的 operation_id 必须为 None。")

        else:
            if self.step is None:
                raise ValueError("模型和工具调用事件必须提供 step。")

            if self.operation_id is None:
                raise ValueError("模型和工具调用事件必须提供 operation_id。")

        return self

    @model_validator(mode="after")
    def validate_event_data(self) -> "RunEvent":
        data_model = EVENT_DATA_MODELS.get(self.event_type) # 本阶段只定义了三种工具事件的数据模型 后续补齐。已补齐

        if data_model is None:
            raise ValueError(
                f"事件类型未配置数据模型：{self.event_type}"
            )

        # 按 event_type 选择对应的模型，校验 data
        validated_data = data_model.model_validate(self.data)

        # 校验后转换回字典，保持 RunEvent.data 的统一结构。
        self.data = validated_data.model_dump(mode="json")

        return self

EVENT_DATA_MODELS: dict[RunEventType, type[EventData]] = {
    "tool.started": ToolStartedData,
    "tool.succeeded": ToolSucceededData,
    "tool.failed": ToolFailedData,
    "model.started": ModelStartedData,
    "model.succeeded": ModelSucceededData,
    "model.failed": ModelFailedData,
    "run.started": RunStartedData,
    "run.finished": RunFinishedData,
}