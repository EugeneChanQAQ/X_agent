import asyncio

from datetime import datetime, timezone
from uuid import uuid4

from pydantic import JsonValue

from harness.runtime.event import RunEventType, RunEvent
from harness.runtime.event_store import MemoryEventStore, JsonEventStore

class EventRecordingError(RuntimeError):
    """事件保存失败，或记录器已不能继续使用。"""

class RunRecorder:
    """为一个新 Run 记录事件；调用方必须按顺序 await record()。"""

    def __init__(
            self,
            run_id: str,
            store: MemoryEventStore | JsonEventStore,
            ) -> None:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id 必须是非空白字符串。")

        self._run_id = run_id
        self._store = store
        self._next_seq = 1
        self._broken = False

    def new_operation_id(self) -> str:
        return str(uuid4())

    async def record(
            self,
            event_type: RunEventType,
            data: dict[str, JsonValue],
            *,
            step: int | None = None,
            operation_id: str | None = None,
    ) -> RunEvent:
        if self._broken:
            raise EventRecordingError(
                f"Run {self._run_id} 的记录器已不可用，不能继续记录事件。"
            )

        # 构造失败尚未接触存储，不消耗序号，也不禁用记录器
        event = RunEvent(
            run_id=self._run_id,
            seq=self._next_seq,
            event_type=event_type,
            occurred_at=datetime.now(timezone.utc),
            step=step,
            operation_id=operation_id,
            data=data,
        )

        try:
            await self._store.append(event)
        except asyncio.CancelledError:
            # 写入期间取消，无法保证事件完全没有写入
            self._broken = True
            raise

        except Exception as exc:
            self._broken = True
            raise EventRecordingError(
                f"Run {self._run_id} 的第 {event.seq} 条事件保存失败。"
            ) from exc

        # 追加成功推进序号
        self._next_seq += 1
        return event
