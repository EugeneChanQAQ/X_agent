"""Runtime 事件集成回归：真实执行链搭配模拟模型、内存和临时文件存储。

通过 Runtime.run、Store.get/list_events 观察行为，不调用 Runtime 私有方法。
存储替身用于观察已约定的保存顺序、注入故障；不会访问真实 API 或 data/。
只筛选 Run 生命周期事件断言，允许后续 Loop/Executor 添加中间调用事件。
"""

import asyncio
import unittest
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.provider.deepseek_provider import DeepSeekProvider
from harness.provider.models import LLMRequest, Message
from harness.runtime.errors import OperationExecutionError
from harness.runtime.event_store import JsonEventStore, MemoryEventStore
from harness.runtime.loop import AgentLoop
from harness.runtime.run_recorder import EventRecordingError
from harness.runtime.runtime import AgentRuntime
from harness.runtime.store import JsonRunStore, MemoryStore
from harness.session.chat_session import ChatSession
from harness.session.models import SessionRecord
from harness.session.store import JsonSessionStore
from harness.tool.executor import ToolExecutor
from harness_test_support import EchoTool, ScriptedClient, model_response, tool_response


def run_events(events):
    return [event for event in events if event.event_type.startswith("run.")]


class ObservedRunStore(MemoryStore):
    """仍执行真实内存保存，可以在指定状态保存前模拟存储错误。"""

    def __init__(self, trace, *, fail_status=None):
        super().__init__()
        self.trace = trace
        self.fail_status = fail_status
        self.attempted = []
        self.failure = OSError("模拟 Run 摘要保存失败")

    async def save(self, record):
        self.trace.append(("record", record.status))
        self.attempted.append(record.model_copy(deep=True))
        if record.status == self.fail_status:
            raise self.failure
        await super().save(record)


class ObservedEventStore(MemoryEventStore):
    def __init__(self, trace, *, fail_event=None):
        super().__init__()
        self.trace = trace
        self.fail_event = fail_event
        self.attempted = []
        self.failure = OSError("模拟事件保存失败")

    async def append(self, event):
        self.trace.append(("event", event.event_type))
        self.attempted.append(event.model_copy(deep=True))
        if event.event_type == self.fail_event:
            raise self.failure
        await super().append(event)


class ObservedClient(ScriptedClient):
    def __init__(self, responses, trace):
        super().__init__(responses)
        self.trace = trace

    async def create(self, **kwargs):
        self.trace.append(("model", "called"))
        return await super().create(**kwargs)


class TestRuntimeEvents(unittest.IsolatedAsyncioTestCase):
    def build(self, responses, *, max_steps=5, tool=None, fail_status=None, fail_event=None):
        trace = []
        store = ObservedRunStore(trace, fail_status=fail_status)
        events = ObservedEventStore(trace, fail_event=fail_event)
        client = ObservedClient(responses, trace)
        tool = tool if tool is not None else EchoTool()
        runtime = AgentRuntime(
            loop=AgentLoop(DeepSeekProvider(client), ToolExecutor([tool]), max_steps),
            store=store,
            event_store=events,
        )
        request = LLMRequest(
            model="test-model",
            messages=[Message(role="user", content="执行任务")],
            tools=[tool.definition],
        )
        return runtime, request, client, store, events, trace

    async def test_completed_run_has_matching_lifecycle_events_and_summary(self):
        runtime, request, _, store, events, _ = self.build([model_response("完成")])

        record = await runtime.run(request, session_id="session-001")

        loaded = await events.list_events(record.run_id)
        lifecycle = run_events(loaded)
        self.assertEqual(
            [event.event_type for event in lifecycle], ["run.started", "run.finished"]
        )
        self.assertEqual([event.run_id for event in lifecycle], [record.run_id] * 2)
        self.assertEqual(lifecycle[0].seq, 1)
        self.assertEqual(lifecycle[-1].seq, len(loaded))
        self.assertEqual(lifecycle[0].data, {"session_id": "session-001"})
        self.assertEqual(lifecycle[1].data, {
            "status": "completed", "stop_reason": "completed",
            "failed_operation_id": None, "error_type": None, "error_message": None,
        })
        for event in lifecycle:
            self.assertIsNone(event.step)
            self.assertIsNone(event.operation_id)
        self.assertEqual(await store.get(record.run_id), record)
        self.assertEqual(record.status, "completed")

    async def test_lifecycle_is_persisted_before_execution_and_final_summary(self):
        runtime, request, _, _, _, trace = self.build([model_response()])

        await runtime.run(request, session_id="session-001")

        # 这里的保存顺序是接口约定：开始失败不得执行，结束失败不得更新摘要。
        lifecycle_trace = [
            entry for entry in trace
            if entry[0] != "event" or entry[1].startswith("run.")
        ]
        self.assertEqual(lifecycle_trace, [
            ("record", "running"),
            ("event", "run.started"),
            ("model", "called"),
            ("event", "run.finished"),
            ("record", "completed"),
        ])

    async def test_stopped_runs_preserve_their_stop_reason(self):
        cases = [
            ([tool_response()], 1, "max_steps"),
            ([model_response("半句话", reason="length")], 5, "output_truncated"),
        ]
        for responses, max_steps, reason in cases:
            with self.subTest(reason=reason):
                runtime, request, _, store, events, _ = self.build(
                    responses, max_steps=max_steps
                )
                record = await runtime.run(request, session_id="session-001")
                lifecycle = run_events(await events.list_events(record.run_id))

                self.assertEqual(len(lifecycle), 2)
                self.assertEqual(lifecycle[-1].data, {
                    "status": "stopped", "stop_reason": reason,
                    "failed_operation_id": None, "error_type": None,
                    "error_message": None,
                })
                self.assertEqual(record.status, "stopped")
                self.assertEqual(record.result.stop_reason, reason)
                self.assertEqual(await store.get(record.run_id), record)

    async def test_execution_failures_are_recorded_with_original_error_details(self):
        cases = [
            ([ValueError("模型不可用")], None, "ValueError", "模型不可用"),
            ([tool_response()], EchoTool(error=RuntimeError("工具不可用")),
             "RuntimeError", "工具不可用"),
            ([RuntimeError("")], None, "RuntimeError", ""),
        ]
        for responses, tool, error_type, message in cases:
            with self.subTest(error_type=error_type, message=message):
                runtime, request, _, store, events, _ = self.build(responses, tool=tool)
                record = await runtime.run(request, session_id="session-001")
                lifecycle = run_events(await events.list_events(record.run_id))

                self.assertEqual(len(lifecycle), 2)
                self.assertEqual(lifecycle[-1].data["status"], "failed")
                self.assertEqual(lifecycle[-1].data["stop_reason"], "error")
                self.assertEqual(lifecycle[-1].data["error_type"], error_type)
                self.assertEqual(lifecycle[-1].data["error_message"], message)
                self.assertEqual(record.error, f"{error_type}: {message}")
                self.assertIsNone(record.result)
                self.assertEqual(await store.get(record.run_id), record)

    async def test_reused_runtime_keeps_run_ids_and_event_sequences_separate(self):
        runtime, request, _, _, events, _ = self.build([
            model_response("第一轮"), model_response("第二轮"),
        ])
        first = await runtime.run(request, session_id="session-001")
        second = await runtime.run(request, session_id="session-002")

        self.assertNotEqual(first.run_id, second.run_id)
        for record, session_id in ((first, "session-001"), (second, "session-002")):
            loaded = await events.list_events(record.run_id)
            self.assertEqual([event.seq for event in loaded], list(range(1, len(loaded) + 1)))
            self.assertTrue(all(event.run_id == record.run_id for event in loaded))
            lifecycle = run_events(loaded)
            self.assertEqual(len(lifecycle), 2)
            self.assertEqual(lifecycle[0].data["session_id"], session_id)

    async def test_initial_summary_failure_prevents_events_and_model_call(self):
        runtime, request, client, store, events, _ = self.build(
            [], fail_status="running"
        )

        with self.assertRaises(OSError) as caught:
            await runtime.run(request, session_id="session-001")

        self.assertIs(caught.exception, store.failure)
        self.assertEqual(client.requests, [])
        self.assertEqual(events.attempted, [])
        self.assertEqual(len(store.attempted), 1)
        self.assertIsNone(await store.get(store.attempted[0].run_id))

    async def test_start_event_failure_leaves_running_summary_without_model_call(self):
        runtime, request, client, store, events, _ = self.build(
            [], fail_event="run.started"
        )

        with self.assertRaises(EventRecordingError) as caught:
            await runtime.run(request, session_id="session-001")

        self.assertIs(caught.exception.__cause__, events.failure)
        self.assertEqual(client.requests, [])
        self.assertEqual([record.status for record in store.attempted], ["running"])
        self.assertEqual([event.event_type for event in events.attempted], ["run.started"])
        run_id = store.attempted[0].run_id
        self.assertEqual((await store.get(run_id)).status, "running")
        self.assertEqual(await events.list_events(run_id), [])

    async def test_finish_event_failure_does_not_save_final_summary(self):
        runtime, request, client, store, events, _ = self.build(
            [model_response()], fail_event="run.finished"
        )

        with self.assertRaises(EventRecordingError) as caught:
            await runtime.run(request, session_id="session-001")

        self.assertIs(caught.exception.__cause__, events.failure)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual([record.status for record in store.attempted], ["running"])
        self.assertEqual(
            [event.event_type for event in run_events(events.attempted)],
            ["run.started", "run.finished"],
        )
        run_id = store.attempted[0].run_id
        self.assertEqual((await store.get(run_id)).status, "running")
        self.assertEqual(
            [event.event_type for event in run_events(await events.list_events(run_id))],
            ["run.started"],
        )

    async def test_final_summary_failure_keeps_finished_event_and_running_summary(self):
        runtime, request, client, store, events, _ = self.build(
            [model_response()], fail_status="completed"
        )

        with self.assertRaises(OSError) as caught:
            await runtime.run(request, session_id="session-001")

        self.assertIs(caught.exception, store.failure)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(
            [record.status for record in store.attempted], ["running", "completed"]
        )
        run_id = store.attempted[0].run_id
        self.assertEqual((await store.get(run_id)).status, "running")
        lifecycle = run_events(await events.list_events(run_id))
        self.assertEqual(
            [event.event_type for event in lifecycle], ["run.started", "run.finished"]
        )
        self.assertEqual(lifecycle[-1].data["status"], "completed")

    async def test_finalization_failures_preserve_original_execution_exception(self):
        for failed_storage in ("event", "summary"):
            with self.subTest(failed_storage=failed_storage):
                original_error = ValueError("原始模型异常")
                runtime, request, _, store, events, _ = self.build(
                    [original_error],
                    fail_event="run.finished" if failed_storage == "event" else None,
                    fail_status="failed" if failed_storage == "summary" else None,
                )
                expected_type = EventRecordingError if failed_storage == "event" else OSError

                with self.assertRaises(expected_type) as caught:
                    await runtime.run(request, session_id="session-001")

                if failed_storage == "event":
                    self.assertIs(caught.exception.__cause__, events.failure)
                    execution_error = events.failure.__context__
                else:
                    self.assertIs(caught.exception, store.failure)
                    execution_error = store.failure.__context__

                self.assertIsInstance(execution_error, OperationExecutionError)
                self.assertIs(execution_error.original_error, original_error)
                self.assertIs(execution_error.__cause__, original_error)

                run_id = store.attempted[0].run_id
                loaded = await events.list_events(run_id)
                model_failure = next(
                    event for event in loaded
                    if event.event_type == "model.failed"
                )
                self.assertEqual(
                    execution_error.operation_id, model_failure.operation_id
                )
                self.assertEqual((await store.get(run_id)).status, "running")

    async def test_recording_error_from_execution_propagates_without_finalization(self):
        # 从模拟模型入口注入，验证该异常穿过真实执行链后仍保持原样。
        original_error = EventRecordingError("模拟执行期间的记录错误")
        runtime, request, _, store, events, _ = self.build([original_error])

        with self.assertRaises(EventRecordingError) as caught:
            await runtime.run(request, session_id="session-001")

        self.assertIs(caught.exception, original_error)
        self.assertEqual([record.status for record in store.attempted], ["running"])
        self.assertEqual(
            [event.event_type for event in run_events(events.attempted)], ["run.started"]
        )
        run_id = store.attempted[0].run_id
        self.assertEqual((await store.get(run_id)).status, "running")

    async def test_cancellation_during_execution_leaves_unfinished_lifecycle(self):
        runtime, request, client, store, events, _ = self.build([])
        entered = asyncio.Event()

        async def wait_for_cancellation(**kwargs):
            entered.set()
            await asyncio.Future()

        # 只替换测试模型客户端的响应，Runtime、Loop、Provider 均真实执行。
        client.create = wait_for_cancellation
        task = asyncio.create_task(runtime.run(request, session_id="session-001"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)

            self.assertTrue(task.cancelled())
            self.assertEqual([record.status for record in store.attempted], ["running"])
            run_id = store.attempted[0].run_id
            self.assertEqual((await store.get(run_id)).status, "running")
            self.assertEqual(
                [event.event_type for event in run_events(await events.list_events(run_id))],
                ["run.started"],
            )
        finally:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def test_reopened_json_stores_preserve_matching_events_and_summary(self):
        cases = [
            ([model_response("完整回答")], "completed"),
            ([model_response(reason="length")], "stopped"),
            ([ValueError("模型不可用")], "failed"),
        ]
        for responses, status in cases:
            with self.subTest(status=status), TemporaryDirectory() as temporary:
                directory = Path(temporary)
                client = ScriptedClient(responses)
                runtime = AgentRuntime(
                    loop=AgentLoop(DeepSeekProvider(client), ToolExecutor([])),
                    store=JsonRunStore(directory / "runs"),
                    event_store=JsonEventStore(directory / "events"),
                )
                request = LLMRequest(
                    model="test-model", messages=[Message(role="user", content="执行任务")]
                )
                record = await runtime.run(request, session_id="session-001")

                saved = await JsonRunStore(directory / "runs").get(record.run_id)
                loaded = await JsonEventStore(directory / "events").list_events(record.run_id)
                lifecycle = run_events(loaded)
                self.assertEqual(saved, record)
                self.assertEqual(saved.status, status)
                self.assertEqual(
                    [event.event_type for event in lifecycle], ["run.started", "run.finished"]
                )
                self.assertTrue(all(event.run_id == saved.run_id for event in loaded))
                self.assertEqual(lifecycle[0].data["session_id"], saved.session_id)
                self.assertEqual(lifecycle[-1].data["status"], status)

    async def test_event_failure_preserves_session_history_for_followup(self):
        for failed_event in ("run.started", "run.finished"):
            with self.subTest(failed_event=failed_event), TemporaryDirectory() as temporary:
                runtime, _, client, _, events, _ = self.build(
                    [model_response("回答一"), model_response("回答二")],
                    fail_event=failed_event,
                )
                now = datetime.now(timezone.utc)
                initial = SessionRecord(
                    session_id="session-001", created_at=now, updated_at=now,
                    messages=[
                        Message(role="user", content="以前的问题"),
                        Message(role="assistant", content="以前的回答"),
                    ],
                )
                session_store = JsonSessionStore(Path(temporary) / "session.json")
                session_store.save(initial)
                session = ChatSession(runtime, "test-model", [], session_store, initial)

                with self.assertRaises(EventRecordingError):
                    await session.send_message("未提交的问题")
                self.assertEqual(session_store.load(), initial)

                # 存储恢复后发起新 Run；从下一次模型请求验证内存历史也没有被污染。
                events.fail_event = None
                followup = await session.send_message("继续")
                self.assertEqual(followup.status, "completed")
                self.assertEqual(
                    [message["content"] for message in client.requests[-1]["messages"]],
                    ["以前的问题", "以前的回答", "继续"],
                )


if __name__ == "__main__":
    unittest.main()
