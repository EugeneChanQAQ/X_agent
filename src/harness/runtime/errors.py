class OperationExecutionError(RuntimeError):
    """一次模型或工具调用失败，携带调用标识和原始异常。"""
    def __init__(
            self,
            *,
            operation_id: str,
            original_error: Exception,
    ) -> None:
        self.operation_id = operation_id
        self.original_error = original_error

        super().__init__(
            f"调用 {operation_id} 失败："
            f"{type(original_error).__name__}: {original_error}"
        )


class ToolInputValidationError(OperationExecutionError):
    """工具执行前的输入校验失败，携带可反馈给模型的说明。"""
    def __init__(
            self,
            *,
            operation_id: str,
            original_error: Exception,
            model_message: str,
    ) -> None:
        super().__init__(
            operation_id=operation_id,
            original_error=original_error,
        )
        self.model_message = model_message