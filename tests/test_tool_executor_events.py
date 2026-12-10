"""工具事件回归：通过 Executor/Runtime 和存储接口验证，不调用真实服务。"""

import asyncio
import unittest
from contextlib import suppress
from unittest.mock import patch

from jsonschema.exceptions import ValidationError

from harness.provider.models import ToolCall
from harness.runtime.errors import OperationExecutionError, ToolInputValidationError
from harness.runtime.event_store import MemoryEventStore
from harness.runtime.run_recorder import EventRecordingError, RunRecorder
from harness.tool.executor import ToolExecutor
from harness_test_support import (
    EchoTool,
    FailingEventStore,
    ManualClock,
    RecordingStore,
    TimedEventStore,
    build_event_runtime,
    model_response,
    tool_response,
)


class TestToolExecutorEvents(unittest.IsolatedAsyncioTestCase):
    async def test_success_preserves_result_and_excludes_event_storage_time(self):
        for content in ("工具结果", ""):
            with self.subTest(content=content):
                clock = ManualClock()
                events = TimedEventStore(clock)
                recorder = RunRecorder("tool-only", events)
                tool = EchoTool()

                async def execute(arguments):
                    started = await events.list_events("tool-only")
                    self.assertEqual([event.event_type for event in started], ["tool.started"])
                    clock.advance(0.5)
                    return content

                tool.execute = execute
                with patch("harness.tool.executor.perf_counter", clock):
                    message = await ToolExecutor([tool]).execute(
                        ToolCall(tool_call_id="call-1", tool_name="echo", tool_input={"value": "输入"}),
                        allowed_tool_names=frozenset({"echo"}), recorder=recorder, step=2,
                    )

                loaded = await events.list_events("tool-only")
                self.assertEqual([event.event_type for event in loaded], ["tool.started", "tool.succeeded"])
                self.assertEqual([event.seq for event in loaded], [1, 2])
                self.assertEqual([event.step for event in loaded], [2, 2])
                self.assertEqual(loaded[0].operation_id, loaded[1].operation_id)
                self.assertEqual(loaded[0].data, {
                    "tool_name": "echo", "tool_call_id": "call-1", "tool_input": {"value": "输入"},
                })
                self.assertEqual(loaded[1].data, {"duration_ms": 500.0, "content": content})
                self.assertEqual(message.content, content)
                self.assertEqual(message.tool_name, "echo")
                self.assertEqual(message.tool_call_id, "call-1")

    async def test_validation_failures_are_recorded_before_tool_execution(self):
        cases = [
            ("echo", {"value": "输入"}, frozenset(), PermissionError),
            ("missing", {"value": "输入"}, frozenset({"missing"}), ValueError),
            ("echo", {"value": 42}, frozenset({"echo"}), ValidationError),
        ]
        for name, arguments, allowed, error_type in cases:
            with self.subTest(error=error_type.__name__):
                events = MemoryEventStore()
                tool = EchoTool()
                recorder = RunRecorder("tool-only", events)

                with self.assertRaises(OperationExecutionError) as caught:
                    await ToolExecutor([tool]).execute(
                        ToolCall(tool_call_id="call-1", tool_name=name, tool_input=arguments),
                        allowed_tool_names=allowed, recorder=recorder, step=1,
                    )

                loaded = await events.list_events("tool-only")
                self.assertEqual([event.event_type for event in loaded], ["tool.started", "tool.failed"])
                self.assertEqual(tool.calls, [])
                self.assertEqual(loaded[-1].data["stage"], "validation")
                self.assertEqual(loaded[-1].data["error_type"], error_type.__name__)
                self.assertGreaterEqual(loaded[-1].data["duration_ms"], 0)
                self.assertEqual(loaded[0].operation_id, loaded[-1].operation_id)
                self.assertEqual(caught.exception.operation_id, loaded[-1].operation_id)
                self.assertIsInstance(caught.exception.original_error, error_type)
                self.assertIs(caught.exception.__cause__, caught.exception.original_error)
                if error_type is ValidationError:
                    self.assertIsInstance(caught.exception, ToolInputValidationError)
                    self.assertIn("$.value", caught.exception.model_message)
                    self.assertIn("string", caught.exception.model_message)
                else:
                    self.assertNotIsInstance(caught.exception, ToolInputValidationError)

    async def test_execution_failure_preserves_original_error_and_duration(self):
        original = RuntimeError("")
        clock = ManualClock()
        events = TimedEventStore(clock)
        tool = EchoTool(original)
        execute = tool.execute

        async def timed_failure(arguments):
            clock.advance(0.25)
            return await execute(arguments)

        tool.execute = timed_failure
        with patch("harness.tool.executor.perf_counter", clock):
            with self.assertRaises(OperationExecutionError) as caught:
                await ToolExecutor([tool]).execute(
                    ToolCall(tool_call_id="call-1", tool_name="echo", tool_input={"value": "输入"}),
                    allowed_tool_names=frozenset({"echo"}),
                    recorder=RunRecorder("tool-only", events), step=1,
                )

        loaded = await events.list_events("tool-only")
        self.assertEqual([event.event_type for event in loaded], ["tool.started", "tool.failed"])
        self.assertEqual(loaded[-1].data, {
            "duration_ms": 250.0, "stage": "execution",
            "error_type": "RuntimeError", "error_message": "",
        })
        self.assertIs(caught.exception.original_error, original)
        self.assertIs(caught.exception.__cause__, original)
        self.assertEqual(caught.exception.operation_id, loaded[-1].operation_id)

    async def test_nonstring_result_is_a_result_validation_failure(self):
        for content in (None, 42, {"result": "内容"}):
            with self.subTest(content=content):
                tool = EchoTool()

                async def execute(arguments):
                    return content

                tool.execute = execute
                harness = build_event_runtime([tool_response()], tool=tool)
                record = await harness.runtime.run(harness.request, session_id="s")
                events = await harness.events.list_events(record.run_id)

                self.assertEqual(events[-2].event_type, "tool.failed")
                self.assertEqual(events[-2].data["stage"], "result_validation")
                self.assertEqual(events[-2].data["error_type"], "TypeError")
                self.assertEqual(events[-1].data["error_type"], "TypeError")
                self.assertEqual(events[-1].data["failed_operation_id"], events[-2].operation_id)
                self.assertNotIn("tool.succeeded", [event.event_type for event in events])
                self.assertIsNone(record.result)

    async def test_reused_executor_keeps_runs_and_call_ids_separate(self):
        events = MemoryEventStore()
        executor = ToolExecutor([EchoTool()])
        pairs = []
        for run_id in ("run-one", "run-two"):
            await executor.execute(
                ToolCall(tool_call_id="same-model-id", tool_name="echo", tool_input={"value": run_id}),
                allowed_tool_names=frozenset({"echo"}),
                recorder=RunRecorder(run_id, events), step=1,
            )
            pair = await events.list_events(run_id)
            self.assertEqual([event.run_id for event in pair], [run_id, run_id])
            self.assertEqual([event.seq for event in pair], [1, 2])
            self.assertEqual(pair[0].operation_id, pair[1].operation_id)
            self.assertEqual(pair[1].data["content"], run_id)
            pairs.append(pair)
        self.assertNotEqual(pairs[0][0].operation_id, pairs[1][0].operation_id)

    async def test_second_tool_failure_preserves_first_result_and_skips_remaining_work(self):
        original = ValueError("第二个工具失败")
        tool = EchoTool()
        execute = tool.execute

        async def selective_failure(arguments):
            if arguments["value"] == "bad":
                tool.error = original
            return await execute(arguments)

        tool.execute = selective_failure
        response = tool_response(arguments='{"value":"先前证据"}', call_id="c1")
        response.choices[0].message.tool_calls.extend([
            tool_response(arguments='{"value":"bad"}', call_id="c2").choices[0].message.tool_calls[0],
            tool_response(arguments='{"value":"不得执行"}', call_id="c3").choices[0].message.tool_calls[0],
        ])
        harness = build_event_runtime([response, model_response()], tool=tool)

        record = await harness.runtime.run(harness.request, session_id="s")

        events = await harness.events.list_events(record.run_id)
        calls = [event for event in events if event.event_type.startswith("tool.")]
        self.assertEqual([event.event_type for event in calls], [
            "tool.started", "tool.succeeded", "tool.started", "tool.failed",
        ])
        self.assertEqual([event.step for event in calls], [1, 1, 1, 1])
        self.assertEqual(calls[0].operation_id, calls[1].operation_id)
        self.assertEqual(calls[2].operation_id, calls[3].operation_id)
        self.assertNotEqual(calls[0].operation_id, calls[2].operation_id)
        self.assertNotEqual(calls[0].operation_id, events[1].operation_id)
        self.assertEqual(calls[1].data["content"], "先前证据")
        self.assertEqual(calls[2].data["tool_call_id"], "c2")
        self.assertEqual(events[-1].data["failed_operation_id"], calls[-1].operation_id)
        self.assertEqual(events[-1].data["error_type"], "ValueError")
        self.assertEqual(events[-1].data["error_message"], "第二个工具失败")
        self.assertEqual([event.seq for event in events], list(range(1, 9)))
        self.assertEqual(tool.calls, [{"value": "先前证据"}, {"value": "bad"}])
        self.assertEqual(len(harness.client.requests), 1)
        self.assertEqual(record.error, "ValueError: 第二个工具失败")

    async def test_start_event_write_failure_prevents_tool_execution(self):
        for after_save in (False, True):
            with self.subTest(after_save=after_save):
                store = FailingEventStore("tool.started", after_save=after_save)
                harness = build_event_runtime([tool_response()], event_store=store)

                with self.assertRaises(EventRecordingError) as caught:
                    await harness.runtime.run(harness.request, session_id="s")

                self.assertIs(caught.exception.__cause__, store.failure)
                self.assertEqual(harness.tool.calls, [])
                self.assertEqual([event.event_type for event in store.attempted], [
                    "run.started", "model.started", "model.succeeded", "tool.started",
                ])
                self.assertEqual([record.status for record in harness.store.saved], ["running"])
                loaded = await store.list_events(harness.store.saved[0].run_id)
                self.assertEqual(len(loaded), 4 if after_save else 3)

    async def test_success_event_write_failure_stops_remaining_tools_and_model(self):
        for after_save in (False, True):
            with self.subTest(after_save=after_save):
                store = FailingEventStore("tool.succeeded", after_save=after_save)
                response = tool_response(call_id="c1")
                response.choices[0].message.tool_calls.extend(
                    tool_response(arguments='{"value":"不得执行"}', call_id="c2").choices[0].message.tool_calls
                )
                harness = build_event_runtime([response, model_response()], event_store=store)

                with self.assertRaises(EventRecordingError):
                    await harness.runtime.run(harness.request, session_id="s")

                self.assertEqual(harness.tool.calls, [{"value": "证据"}])
                self.assertEqual(len(harness.client.requests), 1)
                self.assertEqual([event.event_type for event in store.attempted], [
                    "run.started", "model.started", "model.succeeded", "tool.started", "tool.succeeded",
                ])
                self.assertEqual([record.status for record in harness.store.saved], ["running"])

    async def test_failure_event_write_error_keeps_original_context(self):
        for after_save in (False, True):
            with self.subTest(after_save=after_save):
                original = ValueError("工具原始异常")
                store = FailingEventStore("tool.failed", after_save=after_save)
                harness = build_event_runtime([tool_response()], tool=EchoTool(original), event_store=store)

                with self.assertRaises(EventRecordingError) as caught:
                    await harness.runtime.run(harness.request, session_id="s")

                self.assertIs(caught.exception.__cause__, store.failure)
                self.assertIs(store.failure.__context__, original)
                self.assertEqual([event.event_type for event in store.attempted], [
                    "run.started", "model.started", "model.succeeded", "tool.started", "tool.failed",
                ])
                self.assertEqual([record.status for record in harness.store.saved], ["running"])

    async def test_recording_error_from_tool_propagates_without_terminal_events(self):
        original = EventRecordingError("工具内部记录失败")
        harness = build_event_runtime([tool_response()], tool=EchoTool(original))

        with self.assertRaises(EventRecordingError) as caught:
            await harness.runtime.run(harness.request, session_id="s")

        self.assertIs(caught.exception, original)
        events = await harness.events.list_events(harness.store.saved[0].run_id)
        self.assertEqual([event.event_type for event in events], [
            "run.started", "model.started", "model.succeeded", "tool.started",
        ])
        self.assertEqual([record.status for record in harness.store.saved], ["running"])

    async def test_cancelled_tool_leaves_no_terminal_tool_or_run_event(self):
        harness = build_event_runtime([tool_response()])
        entered = asyncio.Event()

        async def suspend(arguments):
            entered.set()
            await asyncio.Future()

        harness.tool.execute = suspend
        task = asyncio.create_task(harness.runtime.run(harness.request, session_id="s"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)

            run_id = harness.store.saved[0].run_id
            events = await harness.events.list_events(run_id)
            self.assertEqual([event.event_type for event in events], [
                "run.started", "model.started", "model.succeeded", "tool.started",
            ])
            self.assertEqual((await harness.store.get(run_id)).status, "running")
            self.assertEqual(len(harness.client.requests), 1)
        finally:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def test_finalization_failure_preserves_tool_error_chain(self):
        for failed_storage in ("event", "summary"):
            with self.subTest(failed_storage=failed_storage):
                original = ValueError("工具原始异常")
                events = FailingEventStore("run.finished") if failed_storage == "event" else MemoryEventStore()
                store = RecordingStore(fail_on=2 if failed_storage == "summary" else None)
                harness = build_event_runtime(
                    [tool_response()], tool=EchoTool(original), event_store=events, store=store,
                )
                expected_error = EventRecordingError if failed_storage == "event" else OSError

                with self.assertRaises(expected_error) as caught:
                    await harness.runtime.run(harness.request, session_id="s")

                storage_error = caught.exception.__cause__ if failed_storage == "event" else caught.exception
                execution_error = storage_error.__context__
                self.assertIsInstance(execution_error, OperationExecutionError)
                self.assertIs(execution_error.original_error, original)
                self.assertIs(execution_error.__cause__, original)
                run_id = harness.store.saved[0].run_id
                loaded = await events.list_events(run_id)
                failed = next(event for event in loaded if event.event_type == "tool.failed")
                self.assertEqual(execution_error.operation_id, failed.operation_id)
                self.assertEqual((await store.get(run_id)).status, "running")
