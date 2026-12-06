"""RunRecorder 的行为回归测试，只使用内存、模拟故障和临时目录。

从 record() 的返回值、存储内容和异常观察行为，不读取 Recorder 私有字段。
这里手动提交事件，不代表 Runtime、Loop 或 ToolExecutor 已接入事件采集。
"""

import asyncio
import unittest
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from pydantic import ValidationError

from harness.runtime.event_store import JsonEventStore, MemoryEventStore
from harness.runtime.run_recorder import EventRecordingError, RunRecorder


async def cancel_and_wait(task):
    """即使用例中途失败，也清理测试创建的异步任务。"""
    if not task.done():
        task.cancel()
    with suppress(asyncio.CancelledError):
        await task


class TestRunRecorder(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = MemoryEventStore()
        self.recorder = RunRecorder("run-001", self.store)

    def test_invalid_run_ids_are_rejected(self):
        for run_id in ("", " ", "\t\n", None, 123, True):
            with self.subTest(run_id=run_id):
                with self.assertRaises(ValueError):
                    RunRecorder(run_id, self.store)

    async def test_first_event_is_saved_and_returned(self):
        """最小成功路径：调用 record，然后检查返回值和实际存储。"""
        event = await self.recorder.record(
            "run.started", {"session_id": "session-001"}
        )

        self.assertEqual(event.run_id, "run-001")
        self.assertEqual(event.seq, 1)
        self.assertEqual(event.event_type, "run.started")
        self.assertEqual(event.data, {"session_id": "session-001"})
        self.assertIsNone(event.step)
        self.assertIsNone(event.operation_id)
        self.assertEqual(await self.store.list_events("run-001"), [event])

    async def test_sequence_is_independent_of_step_and_call_identity(self):
        model_id = self.recorder.new_operation_id()
        tool_id = self.recorder.new_operation_id()
        await self.recorder.record(
            "model.started", {"model": "test-model"},
            step=1, operation_id=model_id,
        )
        await self.recorder.record(
            "model.succeeded",
            {
                "duration_ms": 12.5,
                "finish_reason": "tool_calls",
                "tool_calls": [{
                    "tool_name": "web_search",
                    "tool_call_id": "provider-call-001",
                    "tool_input": {"query": "资料"},
                }],
            },
            step=1, operation_id=model_id,
        )
        await self.recorder.record(
            "tool.started",
            {
                "tool_name": "web_search",
                "tool_call_id": "provider-call-001",
                "tool_input": {"query": "资料"},
            },
            step=1, operation_id=tool_id,
        )
        await self.recorder.record(
            "tool.succeeded", {"duration_ms": 3.0, "content": "搜索结果"},
            step=1, operation_id=tool_id,
        )

        events = await self.store.list_events("run-001")
        self.assertEqual([event.seq for event in events], [1, 2, 3, 4])
        self.assertEqual([event.step for event in events], [1, 1, 1, 1])
        self.assertEqual(
            [event.event_type for event in events],
            ["model.started", "model.succeeded", "tool.started", "tool.succeeded"],
        )
        self.assertEqual(
            [event.operation_id for event in events],
            [model_id, model_id, tool_id, tool_id],
        )
        self.assertEqual(events[2].data["tool_call_id"], "provider-call-001")
        self.assertEqual(events[3].data["content"], "搜索结果")
        self.assertEqual(events[3].data["duration_ms"], 3.0)

    async def test_interleaved_runs_have_independent_sequences(self):
        other = RunRecorder("run-002", self.store)
        first = await self.recorder.record(
            "run.started", {"session_id": "session-001"}
        )
        other_first = await other.record(
            "run.started", {"session_id": "session-002"}
        )
        second = await self.recorder.record(
            "run.finished", {"status": "completed", "stop_reason": "completed"}
        )

        self.assertEqual([first.seq, second.seq], [1, 2])
        self.assertEqual(other_first.seq, 1)
        self.assertEqual(await self.store.list_events("run-001"), [first, second])
        self.assertEqual(await self.store.list_events("run-002"), [other_first])

    async def test_operation_ids_are_distinct_without_recording_events(self):
        first = self.recorder.new_operation_id()
        second = self.recorder.new_operation_id()

        self.assertNotEqual(first, second)
        self.assertEqual(UUID(first).version, 4)
        self.assertEqual(UUID(second).version, 4)
        self.assertEqual(await self.store.list_events("run-001"), [])
        event = await self.recorder.record(
            "run.started", {"session_id": "session-001"}
        )
        self.assertEqual(event.seq, 1)

    async def test_each_event_gets_its_own_utc_timestamp(self):
        first_time = datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc)
        second_time = first_time + timedelta(seconds=2)
        # 固定时钟，避免测试依赖机器时间或执行速度。
        with patch("harness.runtime.run_recorder.datetime") as clock:
            clock.now.side_effect = [first_time, second_time]
            first = await self.recorder.record(
                "run.started", {"session_id": "session-001"}
            )
            second = await self.recorder.record(
                "run.finished", {"status": "completed", "stop_reason": "completed"}
            )

        self.assertEqual(first.occurred_at, first_time)
        self.assertEqual(second.occurred_at, second_time)
        for event in (first, second):
            self.assertEqual(event.occurred_at.utcoffset(), timedelta(0))

    async def test_input_and_return_value_mutation_do_not_change_saved_event(self):
        data = {
            "tool_name": "web_search",
            "tool_call_id": "provider-call-001",
            "tool_input": {"options": {"topics": ["科技"]}},
        }
        event = await self.recorder.record(
            "tool.started", data, step=1,
            operation_id=self.recorder.new_operation_id(),
        )
        expected = event.model_copy(deep=True)

        data["tool_input"]["options"]["topics"].append("修改输入")
        event.data["tool_input"]["options"]["topics"].append("修改返回值")
        event.seq = 99

        self.assertEqual(await self.store.list_events("run-001"), [expected])
        next_event = await self.recorder.record(
            "tool.succeeded", {"duration_ms": 0.0, "content": ""},
            step=1, operation_id=expected.operation_id,
        )
        self.assertEqual(next_event.seq, 2)

    async def test_validation_failure_does_not_write_or_consume_sequence(self):
        first = await self.recorder.record(
            "run.started", {"session_id": "session-001"}
        )
        invalid_events = [
            ("run.started", {}),
            ("model.started", {"model": "test-model"}),
        ]
        with patch.object(self.store, "append", wraps=self.store.append) as append:
            for event_type, data in invalid_events:
                with self.subTest(event_type=event_type):
                    with self.assertRaises(ValidationError):
                        await self.recorder.record(event_type, data)
            append.assert_not_awaited()

        second = await self.recorder.record(
            "run.finished", {"status": "completed", "stop_reason": "completed"}
        )
        self.assertEqual(second.seq, 2)
        self.assertEqual(await self.store.list_events("run-001"), [first, second])

    async def test_write_failure_preserves_cause_and_disables_recorder(self):
        first = await self.recorder.record(
            "run.started", {"session_id": "session-001"}
        )
        failure = OSError("模拟写入失败")
        with patch.object(self.store, "append", side_effect=failure) as append:
            with self.assertRaises(EventRecordingError) as caught:
                await self.recorder.record(
                    "run.finished",
                    {"status": "completed", "stop_reason": "completed"},
                )
            self.assertIs(caught.exception.__cause__, failure)
            append.assert_awaited_once()

        # 即使存储恢复正常，同一个 Recorder 也不能盲目重试。
        with patch.object(self.store, "append", wraps=self.store.append) as append:
            with self.assertRaises(EventRecordingError):
                await self.recorder.record(
                    "run.finished",
                    {"status": "completed", "stop_reason": "completed"},
                )
            append.assert_not_awaited()
        self.assertEqual(await self.store.list_events("run-001"), [first])

    async def test_error_after_append_does_not_trigger_duplicate_write(self):
        original_append = self.store.append
        failure = OSError("模拟保存之后才报告错误")

        async def append_then_fail(event):
            await original_append(event)
            raise failure

        with patch.object(self.store, "append", side_effect=append_then_fail) as append:
            with self.assertRaises(EventRecordingError) as caught:
                await self.recorder.record(
                    "run.started", {"session_id": "session-001"}
                )
            self.assertIs(caught.exception.__cause__, failure)
            with self.assertRaises(EventRecordingError):
                await self.recorder.record(
                    "run.started", {"session_id": "session-001"}
                )
            append.assert_awaited_once()

        # 抛错不能证明没有写入；这里的事件实际上已经保存。
        events = await self.store.list_events("run-001")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].seq, 1)
        self.assertEqual(events[0].data, {"session_id": "session-001"})

    async def test_cancellation_propagates_and_disables_recorder(self):
        for saved_before_cancel in (False, True):
            with self.subTest(saved_before_cancel=saved_before_cancel):
                store = MemoryEventStore()
                recorder = RunRecorder("run-cancelled", store)
                original_append = store.append
                entered = asyncio.Event()
                release = asyncio.Event()

                async def suspended_append(event):
                    if saved_before_cancel:
                        await original_append(event)
                    entered.set()
                    await release.wait()

                with patch.object(store, "append", side_effect=suspended_append) as append:
                    task = asyncio.create_task(recorder.record(
                        "run.started", {"session_id": "session-001"}
                    ))
                    self.addAsyncCleanup(cancel_and_wait, task)
                    # 等写入已经开始后再取消，避免依赖 sleep 和调度时机。
                    await asyncio.wait_for(entered.wait(), timeout=2)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, timeout=2)
                    self.assertTrue(task.cancelled())

                    with self.assertRaises(EventRecordingError):
                        await recorder.record(
                            "run.started", {"session_id": "session-001"}
                        )
                    append.assert_awaited_once()

                events = await store.list_events("run-cancelled")
                self.assertEqual(len(events), 1 if saved_before_cancel else 0)

    async def test_business_failure_events_do_not_disable_recorder(self):
        for kind in ("model", "tool"):
            with self.subTest(kind=kind):
                run_id = f"run-{kind}-failed"
                recorder = RunRecorder(run_id, self.store)
                operation_id = recorder.new_operation_id()
                started_data = (
                    {"model": "test-model"}
                    if kind == "model"
                    else {
                        "tool_name": "read_web",
                        "tool_call_id": "provider-call-001",
                        "tool_input": {"url": "https://example.com"},
                    }
                )
                await recorder.record(
                    f"{kind}.started", started_data,
                    step=1, operation_id=operation_id,
                )
                failed_data = {
                    "duration_ms": 0.0,
                    "error_type": "TimeoutError",
                    "error_message": "模拟调用超时",
                }
                if kind == "tool":
                    failed_data["stage"] = "execution"
                await recorder.record(
                    f"{kind}.failed", failed_data,
                    step=1, operation_id=operation_id,
                )
                finished = await recorder.record(
                    "run.finished",
                    {
                        "status": "failed",
                        "stop_reason": "error",
                        "failed_operation_id": operation_id,
                        "error_type": "TimeoutError",
                        "error_message": "模拟调用超时",
                    },
                )

                events = await self.store.list_events(run_id)
                self.assertEqual([event.seq for event in events], [1, 2, 3])
                self.assertEqual(events[1].event_type, f"{kind}.failed")
                self.assertEqual(events[1].data, failed_data)
                self.assertEqual(finished.data["failed_operation_id"], operation_id)
                self.assertEqual(events[-1], finished)


class TestRunRecorderJsonStore(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary_directory = TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.directory = Path(temporary_directory.name) / "events"
        self.store = JsonEventStore(self.directory)
        self.recorder = RunRecorder("run-001", self.store)

    async def test_reopened_store_preserves_recorded_events(self):
        first = await self.recorder.record(
            "run.started", {"session_id": "session-001"}
        )
        operation_id = self.recorder.new_operation_id()
        second = await self.recorder.record(
            "model.started", {"model": "test-model"},
            step=1, operation_id=operation_id,
        )
        third = await self.recorder.record(
            "model.succeeded",
            {
                "duration_ms": 2.5,
                "finish_reason": "stop",
                "content": "第一行资料\n第二行资料",
                "usage": {"total_tokens": 20},
            },
            step=1, operation_id=operation_id,
        )
        fourth = await self.recorder.record(
            "run.finished", {"status": "completed", "stop_reason": "completed"}
        )

        reopened = JsonEventStore(self.directory)
        loaded = await reopened.list_events("run-001")
        self.assertEqual(loaded, [first, second, third, fourth])
        self.assertEqual([event.seq for event in loaded], [1, 2, 3, 4])
        self.assertEqual(loaded[2].data["content"], "第一行资料\n第二行资料")
        self.assertEqual(loaded[2].data["usage"], {"total_tokens": 20})

    async def test_damaged_jsonl_disables_recorder_without_further_writes(self):
        await self.recorder.record("run.started", {"session_id": "session-001"})
        path = self.directory / "run-001.jsonl"
        damaged = path.read_bytes() + b'{"partial":'
        path.write_bytes(damaged)

        with self.assertRaises(EventRecordingError) as caught:
            await self.recorder.record(
                "run.finished", {"status": "completed", "stop_reason": "completed"}
            )
        self.assertIsInstance(caught.exception.__cause__, ValueError)

        with patch.object(self.store, "append", wraps=self.store.append) as append:
            with self.assertRaises(EventRecordingError):
                await self.recorder.record(
                    "run.finished",
                    {"status": "completed", "stop_reason": "completed"},
                )
            append.assert_not_awaited()
        self.assertEqual(path.read_bytes(), damaged)


if __name__ == "__main__":
    unittest.main()
