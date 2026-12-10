"""工具参数纠错的真实执行链回归；模型响应与事件存储故障由测试提供。"""

import asyncio
import unittest
from contextlib import suppress

from jsonschema.exceptions import ValidationError

from harness.runtime.event_store import MemoryEventStore
from harness.runtime.run_recorder import EventRecordingError
from harness_test_support import (
    EchoTool, FailingEventStore, build_event_runtime, model_response, tool_response,
)


def tool_batch(*responses):
    """把若干单次工具请求组成同一条模型响应。"""
    return model_response(
        None,
        reason="tool_calls",
        calls=[
            call
            for response in responses
            for call in response.choices[0].message.tool_calls
        ],
    )


class TestToolInputRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_corrected_arguments_complete_run_and_preserve_failed_attempt(self):
        harness = build_event_runtime([
            tool_response(arguments='{"value":42}', call_id="bad"),
            tool_response(arguments='{"value":"修正后的证据"}', call_id="fixed"),
            model_response("根据证据完成"),
        ])
        original_request = harness.request.model_copy(deep=True)

        record = await harness.runtime.run(harness.request, session_id="s")

        self.assertEqual(record.status, "completed")
        self.assertEqual(record.result.final_text, "根据证据完成")
        self.assertIsNone(record.error)
        self.assertEqual(harness.tool.calls, [{"value": "修正后的证据"}])
        self.assertEqual(len(harness.client.requests), 3)
        self.assertEqual(harness.request, original_request)
        self.assertEqual(record.request, original_request)
        self.assertEqual(await harness.store.get(record.run_id), record)

        # 检查实际发给模型的 payload，确保错误写入 content 而非仅存 metadata。
        feedback = harness.client.requests[1]["messages"][-1]
        self.assertEqual(feedback["role"], "tool")
        self.assertEqual(feedback["tool_call_id"], "bad")
        self.assertIn("$.value", feedback["content"])
        self.assertIn("string", feedback["content"])
        self.assertEqual(harness.client.requests[2]["messages"][-1], {
            "role": "tool", "tool_call_id": "fixed", "content": "修正后的证据",
        })
        self.assertEqual(record.result.messages[2].content, feedback["content"])

        events = await harness.events.list_events(record.run_id)
        self.assertEqual([event.event_type for event in events], [
            "run.started", "model.started", "model.succeeded",
            "tool.started", "tool.failed",
            "model.started", "model.succeeded", "tool.started", "tool.succeeded",
            "model.started", "model.succeeded", "run.finished",
        ])
        self.assertEqual([event.seq for event in events], list(range(1, 13)))
        bad_start, failed, good_start, succeeded = events[3], events[4], events[7], events[8]
        self.assertEqual(bad_start.data["tool_call_id"], "bad")
        self.assertEqual(bad_start.data["tool_input"], {"value": 42})
        self.assertEqual(good_start.data["tool_call_id"], "fixed")
        self.assertEqual(bad_start.operation_id, failed.operation_id)
        self.assertEqual(good_start.operation_id, succeeded.operation_id)
        self.assertNotEqual(failed.operation_id, succeeded.operation_id)
        self.assertEqual([event.step for event in (bad_start, failed, good_start, succeeded)],
                         [1, 1, 2, 2])
        self.assertEqual(failed.data["stage"], "validation")
        self.assertEqual(failed.data["error_type"], "ValidationError")
        self.assertIn("string", failed.data["error_message"])
        self.assertEqual(events[-1].data["status"], "completed")
        self.assertIsNone(events[-1].data["failed_operation_id"])
        self.assertIsNone(events[-1].data["error_type"])
        self.assertIsNone(events[-1].data["error_message"])

    async def test_repeated_invalid_arguments_stop_at_max_steps(self):
        harness = build_event_runtime([
            tool_response(arguments='{"value":42}', call_id=f"bad-{step}")
            for step in range(1, 4)
        ], max_steps=3)

        record = await harness.runtime.run(harness.request, session_id="s")

        self.assertEqual(record.status, "stopped")
        self.assertEqual(record.result.stop_reason, "max_steps")
        self.assertIsNone(record.error)
        self.assertIsNone(record.result.final_text)
        self.assertEqual(harness.tool.calls, [])
        self.assertEqual(len(harness.client.requests), 3)
        self.assertEqual(record.result.messages[-1].tool_call_id, "bad-3")
        for index in (1, 2):
            feedback = harness.client.requests[index]["messages"][-1]
            self.assertEqual(feedback["tool_call_id"], f"bad-{index}")
            self.assertIn("$.value", feedback["content"])
        events = await harness.events.list_events(record.run_id)
        failures = [event for event in events if event.event_type == "tool.failed"]
        self.assertEqual([event.step for event in failures], [1, 2, 3])
        self.assertEqual(len({event.operation_id for event in failures}), 3)
        self.assertFalse(any(event.event_type == "tool.succeeded" for event in events))
        self.assertEqual(events[-1].data["stop_reason"], "max_steps")
        self.assertIsNone(events[-1].data["failed_operation_id"])

    async def test_mixed_calls_all_have_results_before_next_model_request(self):
        for bad_first in (True, False):
            with self.subTest(bad_first=bad_first):
                bad = tool_response(arguments='{"value":42}', call_id="bad")
                good = tool_response(arguments='{"value":"有效结果"}', call_id="good")
                calls = [bad, good] if bad_first else [good, bad]
                harness = build_event_runtime([tool_batch(*calls), model_response()])

                record = await harness.runtime.run(harness.request, session_id="s")

                self.assertEqual(record.status, "completed")
                self.assertEqual(harness.tool.calls, [{"value": "有效结果"}])
                self.assertEqual(len(harness.client.requests), 2)
                messages = harness.client.requests[1]["messages"]
                self.assertEqual([message["role"] for message in messages],
                                 ["user", "assistant", "tool", "tool"])
                expected_ids = ["bad", "good"] if bad_first else ["good", "bad"]
                self.assertEqual([call["id"] for call in messages[1]["tool_calls"]],
                                 expected_ids)
                self.assertEqual([message["tool_call_id"] for message in messages[2:]],
                                 expected_ids)
                results = {message["tool_call_id"]: message["content"]
                           for message in messages[2:]}
                self.assertIn("$.value", results["bad"])
                self.assertEqual(results["good"], "有效结果")

    async def test_invalid_schema_is_fatal_without_executing_tool(self):
        tool = EchoTool()
        tool.definition.input_schema["properties"]["value"]["type"] = "unknown_type"
        harness = build_event_runtime([tool_response(), model_response()], tool=tool)

        record = await harness.runtime.run(harness.request, session_id="s")

        self.assertEqual(record.status, "failed")
        self.assertIn("SchemaError", record.error)
        self.assertEqual(tool.calls, [])
        self.assertEqual(len(harness.client.requests), 1)
        events = await harness.events.list_events(record.run_id)
        self.assertEqual(events[-2].event_type, "tool.failed")
        self.assertEqual(events[-2].data["stage"], "validation")
        self.assertEqual(events[-2].data["error_type"], "SchemaError")
        self.assertEqual(events[-1].data["failed_operation_id"], events[-2].operation_id)

    async def test_validation_error_from_tool_body_is_fatal(self):
        original = ValidationError("工具内部校验失败")
        tool = EchoTool(error=original)
        harness = build_event_runtime([tool_response(), model_response()], tool=tool)

        record = await harness.runtime.run(harness.request, session_id="s")

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error, f"ValidationError: {original}")
        self.assertEqual(tool.calls, [{"value": "证据"}])
        self.assertEqual(len(harness.client.requests), 1)
        events = await harness.events.list_events(record.run_id)
        self.assertEqual(events[-2].event_type, "tool.failed")
        self.assertEqual(events[-2].data["stage"], "execution")
        self.assertEqual(events[-2].data["error_type"], "ValidationError")
        self.assertEqual(events[-1].data["failed_operation_id"], events[-2].operation_id)

    async def test_failure_event_write_error_prevents_recovery_and_remaining_calls(self):
        for after_save in (False, True):
            with self.subTest(after_save=after_save):
                store = FailingEventStore("tool.failed", after_save=after_save)
                response = tool_batch(
                    tool_response(arguments='{"value":42}', call_id="bad"),
                    tool_response(call_id="must-not-run"),
                )
                harness = build_event_runtime([response, model_response()], event_store=store)

                with self.assertRaises(EventRecordingError) as caught:
                    await harness.runtime.run(harness.request, session_id="s")

                self.assertIs(caught.exception.__cause__, store.failure)
                self.assertIsInstance(store.failure.__context__, ValidationError)
                self.assertEqual(harness.tool.calls, [])
                self.assertEqual(len(harness.client.requests), 1)
                self.assertEqual([record.status for record in harness.store.saved], ["running"])
                expected_types = [
                    "run.started", "model.started", "model.succeeded", "tool.started",
                ]
                self.assertEqual([event.event_type for event in store.attempted],
                                 expected_types + ["tool.failed"])
                run_id = harness.store.saved[0].run_id
                events = await store.list_events(run_id)
                self.assertEqual([event.event_type for event in events],
                                 expected_types + (["tool.failed"] if after_save else []))
                self.assertEqual((await harness.store.get(run_id)).status, "running")

    async def test_fatal_call_after_input_error_stops_remaining_work(self):
        for allowed, error_type in ((False, "PermissionError"), (True, "ValueError")):
            with self.subTest(allowed_but_unregistered=allowed):
                response = tool_batch(
                    tool_response(arguments='{"value":42}', call_id="bad"),
                    tool_response(name="missing", call_id="fatal"),
                    tool_response(call_id="must-not-run"),
                )
                harness = build_event_runtime([response, model_response()])
                if allowed:
                    harness.request.tools.append(
                        harness.tool.definition.model_copy(update={"name": "missing"}),
                    )

                record = await harness.runtime.run(harness.request, session_id="s")

                self.assertEqual(record.status, "failed")
                self.assertIn(error_type, record.error)
                self.assertEqual(harness.tool.calls, [])
                self.assertEqual(len(harness.client.requests), 1)
                events = await harness.events.list_events(record.run_id)
                starts = [event for event in events if event.event_type == "tool.started"]
                self.assertEqual([event.data["tool_call_id"] for event in starts],
                                 ["bad", "fatal"])
                self.assertEqual(events[-2].event_type, "tool.failed")
                self.assertEqual(events[-2].data["error_type"], error_type)
                self.assertEqual(events[-1].data["failed_operation_id"], starts[-1].operation_id)
                self.assertFalse(any(event.event_type == "tool.succeeded" for event in events))

    async def test_cancelled_failure_event_write_does_not_resume_loop(self):
        for after_save in (False, True):
            with self.subTest(after_save=after_save):
                entered = asyncio.Event()

                class SuspendedFailureStore(MemoryEventStore):
                    async def append(self, event):
                        if event.event_type != "tool.failed":
                            return await super().append(event)
                        if after_save:
                            await super().append(event)
                        entered.set()
                        await asyncio.Future()

                store = SuspendedFailureStore()
                response = tool_batch(
                    tool_response(arguments='{"value":42}', call_id="bad"),
                    tool_response(call_id="must-not-run"),
                )
                harness = build_event_runtime([response, model_response()], event_store=store)
                task = asyncio.create_task(harness.runtime.run(harness.request, session_id="s"))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=2)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, timeout=2)

                    self.assertEqual(len(harness.client.requests), 1)
                    self.assertEqual(harness.tool.calls, [])
                    self.assertEqual([record.status for record in harness.store.saved], ["running"])
                    run_id = harness.store.saved[0].run_id
                    events = await store.list_events(run_id)
                    self.assertEqual([event.event_type for event in events], [
                        "run.started", "model.started", "model.succeeded", "tool.started",
                    ] + (["tool.failed"] if after_save else []))
                    self.assertEqual((await harness.store.get(run_id)).status, "running")
                finally:
                    if not task.done():
                        task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
