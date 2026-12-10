# 把模型返回的 ToolCall 在 Loop 循环中进行执行，然后返回 ToolMessage

from typing import Any, Protocol

from jsonschema import validate
from jsonschema.exceptions import ValidationError
from time import perf_counter

from harness.provider.models import ToolMessage, ToolCall
from harness.tool.models import ToolDefinition
from harness.runtime.errors import OperationExecutionError, ToolInputValidationError
from harness.runtime.run_recorder import RunRecorder, EventRecordingError


class ExecutableTool(Protocol):
    # 在 ToolDefinition 外面多定义一层 definition，
    # 为了集中管理工具的描述信息，方便统一校验并提供给模型
    definition: ToolDefinition

    async def execute(self, arguments: dict[str, Any]) -> str:
        ...

class ToolExecutor:
    def __init__(self, tools: list[ExecutableTool]):
        self._tools: dict[str, ExecutableTool] = {}

        for tool in tools:
            name = tool.definition.name

            if name in self._tools:
                raise ValueError(f"工具名称重复：{name}")

            self._tools[name] = tool

    async def execute(
            self,
            call: ToolCall,
            *,
            allowed_tool_names: frozenset[str],
            recorder: RunRecorder,
            step: int,
            ) -> ToolMessage:

        operation_id = recorder.new_operation_id()

        # 开始事件覆盖整个处理过程
        await recorder.record(
            "tool.started",
            {
                "tool_name": call.tool_name,
                "tool_call_id": call.tool_call_id,
                "tool_input": call.tool_input,
            },
            step=step,
            operation_id=operation_id,
        )

        started = perf_counter()
        stage = "validation"
        input_validation_error: ValidationError | None = None

        try:
            if call.tool_name not in allowed_tool_names:
                raise PermissionError(f"本次执行不允许使用工具：{call.tool_name}")

            tool = self._tools.get(call.tool_name)

            if tool is None:
                raise ValueError(f"未注册的工具：{call.tool_name}")

            try:
                # 校验调用 tool 的参数类型和规格是否符合
                validate_tool_input(
                    arguments=call.tool_input,
                    schema=tool.definition.input_schema
                )

            except ValidationError as exc:
                input_validation_error = exc
                raise

            stage = "execution"
            content = await tool.execute(call.tool_input)
            # tips：直接传入tool_input不会检查参数是否符合input_schema
            # 需要另外写检查参数逻辑

            stage = "result_validation"
            # 类型注解不会自动执行运行时检查
            if not isinstance(content, str):
                raise TypeError(f"工具{call.tool_name}必须返回字符串")

            message = ToolMessage(
                tool_name=call.tool_name,
                tool_call_id=call.tool_call_id,
                content=content,
            )

        except EventRecordingError:
            # 与 Loop 保持一致：记录故障不归类为业务失败。
            raise

        except Exception as exc:
            duration_ms = (perf_counter() - started) * 1000

            # 先保存原始失败事实
            await recorder.record(
                "tool.failed",
                {
                    "duration_ms": duration_ms,
                    "stage": stage,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                },
                step=step,
                operation_id=operation_id,
            )

            # 只有输入校验处明确识别的错误，才使用专用异常。
            if input_validation_error is not None:
                raise ToolInputValidationError(
                    operation_id=operation_id,
                    original_error=exc,
                    model_message=(
                        "工具输入校验失败，工具尚未执行。\n"
                        f"参数位置：{input_validation_error.json_path}\n"
                        f"错误原因：{input_validation_error.message}\n"
                        "请根据工具定义修正参数后重新调用。"
                    ),
                ) from exc

            raise OperationExecutionError(
                operation_id=operation_id,
                original_error=exc,
            ) from exc

        else:
            duration_ms = (perf_counter() - started) * 1000

        # 放在业务 try/except 外，保存失败直接向上传播。
        await recorder.record(
            "tool.succeeded",
            {
                "duration_ms": duration_ms,
                "content": content,
            },
            step=step,
            operation_id=operation_id,
        )

        return message

def validate_tool_input(arguments, schema) -> None:
    validate(instance=arguments, schema=schema)

        
