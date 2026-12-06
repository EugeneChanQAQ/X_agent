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