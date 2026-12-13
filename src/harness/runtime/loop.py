from time import perf_counter

from harness.runtime.models import LoopResult
from harness.provider.models import LLMRequest, Message, ToolMessage
from harness.runtime.run_recorder import RunRecorder
from harness.runtime.run_recorder import EventRecordingError
from harness.runtime.errors import OperationExecutionError, ToolInputValidationError

class AgentLoop:
    def __init__(
            self, provider,
            tool_executor,
            max_steps: int = 10,
            *,
            max_tool_calls: int | None = None,
            ):
        if max_steps <= 0:
            raise ValueError("max_steps 必须大于 0")

        if max_tool_calls is not None and (
            not isinstance(max_tool_calls, int) or
            isinstance(max_tool_calls, bool) or
            max_tool_calls < 0
        ):
            raise ValueError("max_tool_calls 必须是非负整数或 None")

        self.provider = provider
        self.tool_executor = tool_executor
        self.max_steps = max_steps
        self.max_tool_calls = max_tool_calls

    async def run(
            self,
            request: LLMRequest,
            *,
            recorder: RunRecorder,
            ) -> LoopResult:

        working_request = request.model_copy(deep=True)
        messages: list[Message | ToolMessage] = working_request.messages
        allowed_tool_names = frozenset(
            tool.name for tool in working_request.tools
        )

        used_tool_calls = 0 # 每次 run 重置工具次数

        for step in range(1, self.max_steps+1):
            # 用当前消息构建本轮请求
            # 调用provider
            # 检查响应并追加 assistant 消息
            # 根据结束原因返回，或者执行工具
            current_request = LLMRequest(
                model=working_request.model,
                messages=messages,
                tools=working_request.tools,
            )
            operation_id = recorder.new_operation_id()

            # 开始事件保存成功后，再调用 provider
            await recorder.record(
                "model.started",
                {"model": current_request.model},
                step=step,
                operation_id=operation_id
            )

            # 耗时覆盖 generate()，不包含事件存储时间
            started = perf_counter()

            try:
                response = await self.provider.generate(current_request)
            except EventRecordingError:
                # 记录故障继续向上传播，不归类为模型执行失败
                raise

            except Exception as exc:
                duration_ms = (perf_counter() - started) * 1000

                await recorder.record(
                    "model.failed",
                    {
                        "duration_ms": duration_ms,
                        "error_type": type(exc).__name__,
                        "error_message": str(exc)
                    },
                    step=step,
                    operation_id=operation_id
                )

                # 失败事件写入成功后，把调用信息交给 Runtime
                raise OperationExecutionError(
                    operation_id=operation_id,
                    original_error=exc
                ) from exc
            
            else:
                duration_ms = (perf_counter() - started) * 1000

            # 放在 Provider 的 try/except 外，
            # 避免把保存失败记成模型执行失败。
            await recorder.record(
                "model.succeeded",
                {
                    "duration_ms": duration_ms,
                    "finish_reason": response.finish_reason,
                    "content": response.content,
                    "tool_calls": [
                        call.model_dump(mode="json")
                        for call in response.tool_calls
                    ],
                    "usage": response.usage,
                },
                step=step,
                operation_id=operation_id,
            )
            

            # finish_reason 为 length 时，v1.0 先简单处理 LoopResult的信息
            # 这里注意要放在messages.append前面，不然可能会导致截断的 message 流入占用上下文且影响模型（具体看 Runtime 如何复用）
            # 后续要处理，因为 Runtime 后续可能会直接把 LoopResult.messages 全部作为新请求的历史

            # 输出截断时直接结束，不将本轮响应加入消息历史。
            # 避免后续复用 messages 时，将部分输出或未执行的工具调用带入模型上下文。
            if response.finish_reason == "length":
                return LoopResult(
                    messages=messages,
                    final_text=None,
                    stop_reason="output_truncated",
                )

            messages.append(
                Message(
                    role="assistant",
                    content=response.content,
                    tool_calls=response.tool_calls
                )
            )

            # 维护 LoopResult 中的 Message 部分

            # finish_reason 为 stop 时，本次 loop 结束，返回 Loop 结果
            if response.finish_reason == "stop":
                return LoopResult(
                    messages=messages,
                    final_text=response.content,
                    stop_reason="completed",
                )

            # finish_reason 为 tool_calls 时，进行工具调用
            # 1. 追加 assistant 消息，记录模型提出的工具调用
            # 2. 遍历 tool_calls，逐个交给工具执行器（v1.0 还未考虑工具能否并行、是否互相依赖的问题）
            # 3. Tool 返回结果追加到 messages 中
            # 4. 进入下一轮模型调用，让模型看到工具结果
            # Tips: 如果最后一轮是调用工具，那应返回max_steps，并不会再调用模型
            elif response.finish_reason == "tool_calls":
                tool_list = response.tool_calls

                budget_exhausted_at_start = (
                    self.max_tool_calls is not None
                    and used_tool_calls >= self.max_tool_calls
                )

                for tool_call in tool_list:

                    if (
                        self.max_tool_calls is not None and
                        used_tool_calls >= self.max_tool_calls
                        ):
                        skipped_message = ToolMessage(
                            tool_name=tool_call.tool_name,
                            tool_call_id=tool_call.tool_call_id,
                            content="本次 Run 的工具调用次数已达上限，此调用已跳过。",
                        )
                        messages.append(skipped_message)
                        continue

                    used_tool_calls += 1

                    try:
                        tool_message = await self.tool_executor.execute(
                            tool_call,
                            allowed_tool_names=allowed_tool_names,
                            recorder=recorder,
                            step=step,
                            )
                    except ToolInputValidationError as exc:
                        tool_message = ToolMessage(
                            tool_name=tool_call.tool_name,
                            tool_call_id=tool_call.tool_call_id,
                            content=exc.model_message,
                        )
                    messages.append(tool_message)

                if budget_exhausted_at_start:
                    return LoopResult(
                        messages=messages,
                        final_text=None,
                        stop_reason="max_tool_calls",
                    )

        # 超过最大循环次数，返回 LoopResult
        return LoopResult(
            messages=messages,
            final_text=None,
            stop_reason="max_steps",
        )
