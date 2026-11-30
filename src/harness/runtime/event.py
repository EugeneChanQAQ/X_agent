from typing import Literal

from pydantic import (
    BaseModel,
    field_validator,
    model_validator,
    ConfigDict,
    Field,
    AwareDatetime, # 必须携带时区
    JsonValue,
)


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