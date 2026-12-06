from uuid import uuid4
from datetime import  datetime, timezone

from .models import RunRecord
from harness.runtime.event import RunFinishedData
from harness.runtime.run_recorder import EventRecordingError, RunRecorder
from harness.runtime.event_store import JsonEventStore, MemoryEventStore
from harness.provider.models import LLMRequest
from harness.runtime.store import MemoryStore, JsonRunStore
from harness.runtime.loop import AgentLoop
from harness.runtime.errors import OperationExecutionError

class AgentRuntime:
    def __init__(self, loop: AgentLoop, store: JsonRunStore | MemoryStore, *, event_store: JsonEventStore | MemoryEventStore) -> None:
        self.loop = loop
        self.store = store
        self.event_store = event_store

    async def run(self, request: LLMRequest, *, session_id: str) -> RunRecord:
        run_id = str(uuid4())
        start_time = datetime.now(timezone.utc)
        request_snapshot = request.model_copy(deep=True)

        # 每次 Run 创建独立的 Recorder
        recorder = RunRecorder(
            run_id=run_id,
            store=self.event_store,
        )

        running_record = RunRecord(
            run_id=run_id,
            session_id=session_id,
            request=request_snapshot,
            status="running",
            started_at=start_time,
        )
        await self.store.save(running_record)

        # 开始事件保存成功后，才允许执行 loop
        await recorder.record(
            "run.started",
            {"session_id": session_id},
        )

        try:
            result = await self.loop.run(
                request,
                recorder=recorder,
            )

        except EventRecordingError:
            # 后续 loop 接入事件记录后，
            # 记录失败必须向外传播
            raise

        except Exception as exc:
            if isinstance(exc, OperationExecutionError):
                original_error = exc.original_error
                failed_operation_id = exc.operation_id
            else:
                original_error = exc
                failed_operation_id = None

            final_record = RunRecord(
                run_id=run_id,
                session_id=session_id,
                request=request_snapshot,
                status="failed",
                started_at=start_time,
                finished_at=datetime.now(timezone.utc),
                error=f"{type(original_error).__name__}: {original_error}",
            )

            event_data = RunFinishedData(
                status="failed",
                stop_reason="error",
                error_type=type(original_error).__name__,
                error_message=str(original_error),
                failed_operation_id=failed_operation_id,
            )

            # 在处理原始异常期间完成保存，
            # 使再次失败时保留异常上下文。
            return await self._finish_run(
                recorder=recorder,
                record=final_record,
                event_data=event_data,
            )

        else:
            status = ("completed"
                      if result.stop_reason == "completed"
                      else "stopped"
                      )
            final_record = RunRecord(
                run_id=run_id,
                session_id=session_id,
                request=request_snapshot,
                status=status,
                started_at=start_time,
                finished_at=datetime.now(timezone.utc),
                result=result,
            )

            event_data = RunFinishedData(
                status=status,
                stop_reason=result.stop_reason,
            )

            return await self._finish_run(
                recorder=recorder,
                record=final_record,
                event_data=event_data,
            )

        # await self.store.save(final_record)
        # return final_record

        # 上面那两步移动到_finish_run()中统一完成

    async def _finish_run(
            self,
            *,
            recorder: RunRecorder,
            record: RunRecord,
            event_data: RunFinishedData,
    ) -> RunRecord:
        # 先保存结束事件；失败则不更新最终摘要。
        await recorder.record(
            "run.finished",
            event_data.model_dump(mode="json"),
        )
        await self.store.save(record)
        return record


