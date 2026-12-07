"""通过 Loop/Runtime 和事件读取接口验证模型调用，不访问真实模型。"""

import asyncio
import unittest
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import patch

from harness.runtime.errors import OperationExecutionError
from harness.runtime.run_recorder import EventRecordingError, RunRecorder
from harness_test_support import (
    EchoTool,
    FailingEventStore,
    ManualClock,
    TimedEventStore,
    build_event_runtime,
    model_response,
    tool_response,
)


class TestLoopEvents(unittest.IsolatedAsyncioTestCase):
    async def test_success_records_payload_and_excludes_storage_time(self):
        for usage in (None, {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}):
            with self.subTest(usage=usage):
                clock = ManualClock()
                raw = model_response("完整回答")
                raw.usage = SimpleNamespace(model_dump=lambda: usage) if usage else None
                harness = build_event_runtime([raw], event_store=TimedEventStore(clock))
                create = harness.client.create

                async def timed_create(**kwargs):
                    run_id = harness.store.saved[0].run_id
                    started = await harness.events.list_events(run_id)
                    self.assertEqual(
                        [event.event_type for event in started],
                        ["run.started", "model.started"],
                    )
                    clock.advance(0.125)
                    return await create(**kwargs)

                harness.client.create = timed_create
                with patch("harness.runtime.loop.perf_counter", clock):
                    record = await harness.runtime.run(harness.request, session_id="s")

                events = await harness.events.list_events(record.run_id)
                self.assertEqual([event.event_type for event in events], [
                    "run.started", "model.started", "model.succeeded", "run.finished",
                ])
                self.assertEqual([event.seq for event in events], [1, 2, 3, 4])
                self.assertEqual(events[1].data, {"model": "test-model"})
                self.assertEqual(events[2].data, {
                    "duration_ms": 125.0, "finish_reason": "stop",
                    "content": "完整回答", "tool_calls": [], "usage": usage,
                })
                self.assertEqual([events[1].step, events[2].step], [1, 1])
                self.assertEqual(events[1].operation_id, events[2].operation_id)
                self.assertEqual(record.result.final_text, "完整回答")

    async def test_multiple_steps_pair_calls_and_preserve_tool_requests(self):
        harness = build_event_runtime([tool_response(), model_response("完成")])

        record = await harness.runtime.run(harness.request, session_id="s")

        events = await harness.events.list_events(record.run_id)
        self.assertEqual([event.event_type for event in events], [
            "run.started", "model.started", "model.succeeded",
            "tool.started", "tool.succeeded", "model.started", "model.succeeded",
            "run.finished",
        ])
        self.assertEqual([event.seq for event in events], list(range(1, 9)))
        models = [event for event in events if event.event_type.startswith("model.")]
        self.assertEqual([event.step for event in models], [1, 1, 2, 2])
        self.assertEqual(models[0].operation_id, models[1].operation_id)
        self.assertEqual(models[2].operation_id, models[3].operation_id)
        self.assertNotEqual(models[0].operation_id, models[2].operation_id)
        self.assertEqual(models[1].data["tool_calls"], [{
            "tool_call_id": "call_1", "tool_name": "echo", "tool_input": {"value": "证据"},
        }])
        self.assertEqual(harness.client.requests[1]["messages"][-1]["content"], "证据")

    async def test_model_failure_preserves_original_details_and_duration(self):
        for original in (ValueError("模型不可用"), RuntimeError("")):
            with self.subTest(error=type(original).__name__):
                clock = ManualClock()
                harness = build_event_runtime([original], event_store=TimedEventStore(clock))
                create = harness.client.create

                async def timed_failure(**kwargs):
                    clock.advance(0.25)
                    return await create(**kwargs)

                harness.client.create = timed_failure
                with patch("harness.runtime.loop.perf_counter", clock):
                    record = await harness.runtime.run(harness.request, session_id="s")

                events = await harness.events.list_events(record.run_id)
                self.assertEqual([event.event_type for event in events], [
                    "run.started", "model.started", "model.failed", "run.finished",
                ])
                self.assertEqual(events[2].data, {
                    "duration_ms": 250.0, "error_type": type(original).__name__,
                    "error_message": str(original),
                })
                self.assertEqual(events[1].operation_id, events[2].operation_id)
                self.assertEqual(events[1].step, events[2].step)
                self.assertEqual(events[-1].data, {
                    "status": "failed", "stop_reason": "error",
                    "failed_operation_id": events[2].operation_id,
                    "error_type": type(original).__name__, "error_message": str(original),
                })
                self.assertEqual(record.error, f"{type(original).__name__}: {original}")
                self.assertIsNone(record.result)

    async def test_direct_loop_failure_exposes_call_id_and_original_cause(self):
        original = ValueError("模型失败")
        harness = build_event_runtime([original])
        recorder = RunRecorder("loop-only", harness.events)

        with self.assertRaises(OperationExecutionError) as caught:
            await harness.runtime.loop.run(harness.request, recorder=recorder)

        events = await harness.events.list_events("loop-only")
        self.assertEqual([event.event_type for event in events], ["model.started", "model.failed"])
        self.assertIs(caught.exception.original_error, original)
        self.assertIs(caught.exception.__cause__, original)
        self.assertEqual(caught.exception.operation_id, events[-1].operation_id)

    async def test_second_model_failure_references_second_call(self):
        harness = build_event_runtime([tool_response(), ValueError("第二轮失败")])

        record = await harness.runtime.run(harness.request, session_id="s")

        events = await harness.events.list_events(record.run_id)
        failed = next(event for event in events if event.event_type == "model.failed")
        self.assertEqual(failed.step, 2)
        self.assertNotEqual(failed.operation_id, events[1].operation_id)
        self.assertEqual(events[-1].data["failed_operation_id"], failed.operation_id)
        self.assertEqual(len(harness.client.requests), 2)

    async def test_provider_response_parse_failure_is_model_failure(self):
        harness = build_event_runtime([tool_response(arguments="invalid-json")])

        record = await harness.runtime.run(harness.request, session_id="s")

        events = await harness.events.list_events(record.run_id)
        self.assertEqual([event.event_type for event in events], [
            "run.started", "model.started", "model.failed", "run.finished",
        ])
        self.assertEqual(events[-2].data["error_type"], "ValueError")
        self.assertEqual(events[-1].data["failed_operation_id"], events[-2].operation_id)
        self.assertEqual(harness.tool.calls, [])

    async def test_start_event_write_failure_prevents_model_request(self):
        for after_save in (False, True):
            with self.subTest(after_save=after_save):
                store = FailingEventStore("model.started", after_save=after_save)
                harness = build_event_runtime([model_response()], event_store=store)

                with self.assertRaises(EventRecordingError) as caught:
                    await harness.runtime.run(harness.request, session_id="s")

                self.assertIs(caught.exception.__cause__, store.failure)
                self.assertEqual(harness.client.requests, [])
                self.assertEqual([event.event_type for event in store.attempted], [
                    "run.started", "model.started",
                ])
                self.assertEqual([record.status for record in harness.store.saved], ["running"])
                loaded = await store.list_events(harness.store.saved[0].run_id)
                self.assertEqual(len(loaded), 2 if after_save else 1)

    async def test_success_event_write_failure_prevents_tools_and_next_model(self):
        for after_save in (False, True):
            with self.subTest(after_save=after_save):
                store = FailingEventStore("model.succeeded", after_save=after_save)
                harness = build_event_runtime(
                    [tool_response(), model_response()], event_store=store,
                )

                with self.assertRaises(EventRecordingError):
                    await harness.runtime.run(harness.request, session_id="s")

                self.assertEqual(harness.tool.calls, [])
                self.assertEqual(len(harness.client.requests), 1)
                self.assertEqual([event.event_type for event in store.attempted], [
                    "run.started", "model.started", "model.succeeded",
                ])
                self.assertEqual([record.status for record in harness.store.saved], ["running"])

    async def test_failure_event_write_error_preserves_execution_error_context(self):
        for after_save in (False, True):
            with self.subTest(after_save=after_save):
                original = ValueError("原始模型异常")
                store = FailingEventStore("model.failed", after_save=after_save)
                harness = build_event_runtime([original], event_store=store)

                with self.assertRaises(EventRecordingError) as caught:
                    await harness.runtime.run(harness.request, session_id="s")

                self.assertIs(caught.exception.__cause__, store.failure)
                self.assertIs(store.failure.__context__, original)
                self.assertEqual([event.event_type for event in store.attempted], [
                    "run.started", "model.started", "model.failed",
                ])
                self.assertEqual([record.status for record in harness.store.saved], ["running"])

    async def test_truncated_response_is_recorded_but_not_added_to_history(self):
        harness = build_event_runtime([model_response("半句话", reason="length")])

        record = await harness.runtime.run(harness.request, session_id="s")

        events = await harness.events.list_events(record.run_id)
        self.assertEqual(events[-2].event_type, "model.succeeded")
        self.assertEqual(events[-2].data["finish_reason"], "length")
        # 当前 Provider 会丢弃截断正文和工具请求，Loop 记录其解析后的响应。
        self.assertIsNone(events[-2].data["content"])
        self.assertEqual(events[-2].data["tool_calls"], [])
        self.assertEqual(record.result.stop_reason, "output_truncated")
        self.assertEqual(record.result.messages, harness.request.messages)

    async def test_max_steps_records_last_model_and_tool_without_extra_request(self):
        harness = build_event_runtime([tool_response()], max_steps=1)

        record = await harness.runtime.run(harness.request, session_id="s")

        events = await harness.events.list_events(record.run_id)
        self.assertEqual([event.event_type for event in events], [
            "run.started", "model.started", "model.succeeded",
            "tool.started", "tool.succeeded", "run.finished",
        ])
        self.assertEqual(record.result.stop_reason, "max_steps")
        self.assertEqual(events[-1].data["stop_reason"], "max_steps")
        self.assertEqual(harness.tool.calls, [{"value": "证据"}])
        self.assertEqual(len(harness.client.requests), 1)

    async def test_tool_failure_is_not_classified_as_model_failure(self):
        harness = build_event_runtime(
            [tool_response()], tool=EchoTool(RuntimeError("工具失败")),
        )

        record = await harness.runtime.run(harness.request, session_id="s")

        events = await harness.events.list_events(record.run_id)
        self.assertEqual([event.event_type for event in events], [
            "run.started", "model.started", "model.succeeded",
            "tool.started", "tool.failed", "run.finished",
        ])
        self.assertEqual(events[-1].data["failed_operation_id"], events[-2].operation_id)
        self.assertEqual(record.error, "RuntimeError: 工具失败")

    async def test_cancelled_model_leaves_started_events_and_running_summary(self):
        harness = build_event_runtime([])
        entered = asyncio.Event()

        async def suspend(**kwargs):
            entered.set()
            await asyncio.Future()

        harness.client.create = suspend
        task = asyncio.create_task(harness.runtime.run(harness.request, session_id="s"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)

            run_id = harness.store.saved[0].run_id
            events = await harness.events.list_events(run_id)
            self.assertEqual([event.event_type for event in events], ["run.started", "model.started"])
            self.assertEqual((await harness.store.get(run_id)).status, "running")
            self.assertEqual(harness.tool.calls, [])
        finally:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task
