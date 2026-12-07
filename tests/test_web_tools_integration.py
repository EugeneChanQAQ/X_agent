"""使用模拟模型和 HTTP 响应，验证真实的搜索、阅读与 Runtime 执行链。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from harness.provider.deepseek_provider import DeepSeekProvider
from harness.provider.models import LLMRequest, Message
from harness.runtime.event_store import JsonEventStore, MemoryEventStore
from harness.runtime.loop import AgentLoop
from harness.runtime.runtime import AgentRuntime
from harness.runtime.store import JsonRunStore
from harness.tool.executor import ToolExecutor
from harness.tool.read_web import ReadWebTool
from harness.tool.web_search import WebSearchTool
from harness_test_support import ManualClock, RecordingStore, ScriptedClient, model_response, tool_response


class TestWebToolsIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_search_then_read_returns_evidence_to_model_and_saves_run(self):
        url = "https://example.com/article"
        requests = []

        def handle(request):
            requests.append(request)
            if request.url.path == "/search":
                return httpx.Response(200, json={"results": [
                    {"title": "官方资料", "url": url, "content": "搜索摘要"},
                ]})
            self.assertEqual(request.url.path, "/extract")
            return httpx.Response(200, json={
                "results": [{"url": url, "raw_content": "网页证据正文"}],
                "failed_results": [],
            })

        model = ScriptedClient([
            tool_response(name="web_search", arguments='{"query":"资料"}', call_id="search-1"),
            tool_response(name="read_web", arguments=json.dumps({"url": url}), call_id="read-1"),
            model_response("依据网页证据完成"),
        ])
        store = RecordingStore()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            tools = [WebSearchTool(client, "test-key"), ReadWebTool(client, "test-key")]
            runtime = AgentRuntime(
                AgentLoop(DeepSeekProvider(model), ToolExecutor(tools), max_steps=3), store,
                event_store=MemoryEventStore(),
            )
            record = await runtime.run(LLMRequest(
                model="test-model", messages=[Message(role="user", content="搜索并阅读资料")],
                tools=[tool.definition for tool in tools],
            ), session_id="web-session")

        self.assertEqual(record.status, "completed")
        self.assertEqual(record.result.final_text, "依据网页证据完成")
        self.assertEqual([request.url.path for request in requests], ["/search", "/extract"])
        self.assertEqual(json.loads(requests[1].content)["urls"], [url])
        self.assertEqual(len(model.requests), 3)
        self.assertEqual(
            {tool["function"]["name"] for tool in model.requests[0]["tools"]},
            {"web_search", "read_web"},
        )
        search_message = model.requests[1]["messages"][-1]
        self.assertEqual(search_message["role"], "tool")
        self.assertEqual(search_message["tool_call_id"], "search-1")
        self.assertEqual(json.loads(search_message["content"])["results"][0]["url"], url)
        read_message = model.requests[2]["messages"][-1]
        self.assertEqual(read_message["tool_call_id"], "read-1")
        self.assertEqual(json.loads(read_message["content"])["content"], "网页证据正文")
        self.assertEqual([saved.status for saved in store.saved], ["running", "completed"])
        self.assertEqual(await store.get(record.run_id), record)

    async def test_tool_failures_are_saved_without_another_model_call(self):
        cases = [
            (WebSearchTool, "web_search", {"query": "资料"}, 429,
             {"detail": {"error": "rate limited"}}, "HTTPStatusError"),
            (ReadWebTool, "read_web", {"url": "https://example.com"}, 200,
             {"results": [], "failed_results": [{"error": "cannot extract"}]}, "RuntimeError"),
        ]
        for tool_class, name, arguments, status, payload, error_type in cases:
            with self.subTest(tool=name):
                requests = []

                def handle(request):
                    requests.append(request)
                    return httpx.Response(status, json=payload)

                model = ScriptedClient([
                    tool_response(name=name, arguments=json.dumps(arguments)),
                ])
                store = RecordingStore()
                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    tool = tool_class(client, "test-key")
                    runtime = AgentRuntime(
                        AgentLoop(DeepSeekProvider(model), ToolExecutor([tool])), store,
                        event_store=MemoryEventStore(),
                    )
                    record = await runtime.run(LLMRequest(
                        model="test-model", messages=[Message(role="user", content="获取资料")],
                        tools=[tool.definition],
                    ), session_id="failure-session")

                self.assertEqual(record.status, "failed")
                self.assertIn(error_type, record.error)
                self.assertIsNone(record.result)
                self.assertEqual(len(requests), 1)
                self.assertEqual(len(model.requests), 1)
                self.assertEqual([saved.status for saved in store.saved], ["running", "failed"])
                self.assertEqual(await store.get(record.run_id), record)

    async def test_search_result_survives_read_failure_after_reopening_json_stores(self):
        """同轮／跨轮调用及 HTTP／提取失败，都能从文件还原此前搜索结果。"""
        url = "https://example.com/article"
        failures = [
            (503, {"detail": "unavailable"}, "HTTPStatusError", "503"),
            (200, {"results": [], "failed_results": [{"error": "cannot extract page"}]},
             "RuntimeError", "网页提取失败：cannot extract page"),
        ]
        for same_step in (False, True):
            for status, payload, error_type, error_text in failures:
                with self.subTest(same_step=same_step, status=status), TemporaryDirectory() as directory:
                    root = Path(directory)
                    clock = ManualClock()
                    requests = []

                    def handle(request):
                        requests.append(request)
                        if request.url.path == "/search":
                            clock.advance(0.125)
                            return httpx.Response(200, json={"results": [{
                                "title": "官方资料", "url": url, "content": "应被保留的搜索摘要",
                            }]})
                        self.assertEqual(request.url.path, "/extract")
                        clock.advance(0.25)
                        return httpx.Response(status, json=payload)

                    search = tool_response(
                        name="web_search", arguments='{"query":"资料"}', call_id="search-1",
                    )
                    read = tool_response(
                        name="read_web", arguments=json.dumps({"url": url}), call_id="read-1",
                    )
                    if same_step:
                        search.choices[0].message.tool_calls.extend(read.choices[0].message.tool_calls)
                        responses = [search]
                    else:
                        responses = [search, read]
                    model = ScriptedClient([*responses, model_response("不应请求本次回答")])

                    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                        tools = [WebSearchTool(client, "test-key"), ReadWebTool(client, "test-key")]
                        runtime = AgentRuntime(
                            AgentLoop(DeepSeekProvider(model), ToolExecutor(tools)),
                            JsonRunStore(root / "runs"),
                            event_store=JsonEventStore(root / "events"),
                        )
                        with patch("harness.tool.executor.perf_counter", clock):
                            record = await runtime.run(LLMRequest(
                                model="test-model",
                                messages=[Message(role="user", content="搜索并阅读资料")],
                                tools=[tool.definition for tool in tools],
                            ), session_id="failure-session")

                    # 使用新 Store 实例读取文件，不依赖原 Runtime 或存储对象的内存。
                    saved = await JsonRunStore(root / "runs").get(record.run_id)
                    events = await JsonEventStore(root / "events").list_events(record.run_id)
                    self.assertEqual(saved, record)
                    self.assertEqual(saved.status, "failed")
                    self.assertIsNone(saved.result)
                    self.assertTrue(saved.error.startswith(f"{error_type}: "))
                    self.assertEqual([event.run_id for event in events], [record.run_id] * len(events))
                    self.assertEqual([event.seq for event in events], list(range(1, len(events) + 1)))

                    expected_types = [
                        "run.started", "model.started", "model.succeeded",
                        "tool.started", "tool.succeeded",
                    ]
                    if not same_step:
                        expected_types += ["model.started", "model.succeeded"]
                    expected_types += ["tool.started", "tool.failed", "run.finished"]
                    self.assertEqual([event.event_type for event in events], expected_types)

                    calls = [event for event in events if event.event_type.startswith("tool.")]
                    search_start, search_success, read_start, read_failure = calls
                    self.assertEqual(search_start.data, {
                        "tool_name": "web_search", "tool_call_id": "search-1",
                        "tool_input": {"query": "资料"},
                    })
                    self.assertEqual(json.loads(search_success.data["content"]), {
                        "query": "资料", "results": [{
                            "title": "官方资料", "url": url, "snippet": "应被保留的搜索摘要",
                        }],
                    })
                    self.assertEqual(search_success.data["duration_ms"], 125.0)
                    self.assertEqual(read_start.data, {
                        "tool_name": "read_web", "tool_call_id": "read-1", "tool_input": {"url": url},
                    })
                    self.assertEqual(read_failure.data["stage"], "execution")
                    self.assertEqual(read_failure.data["error_type"], error_type)
                    self.assertIn(error_text, read_failure.data["error_message"])
                    self.assertEqual(read_failure.data["duration_ms"], 250.0)
                    self.assertEqual(search_start.operation_id, search_success.operation_id)
                    self.assertEqual(read_start.operation_id, read_failure.operation_id)
                    self.assertNotEqual(search_start.operation_id, read_start.operation_id)
                    self.assertEqual([event.step for event in calls], [1, 1, 1, 1] if same_step else [1, 1, 2, 2])

                    model_events = [event for event in events if event.event_type.startswith("model.")]
                    for step, index in enumerate(range(0, len(model_events), 2), start=1):
                        started, succeeded = model_events[index:index + 2]
                        self.assertEqual(started.operation_id, succeeded.operation_id)
                        self.assertEqual([started.step, succeeded.step], [step, step])
                    start_ids = [event.operation_id for event in events if event.event_type in ("model.started", "tool.started")]
                    self.assertEqual(len(start_ids), len(set(start_ids)))
                    self.assertEqual(events[-1].data, {
                        "status": "failed", "stop_reason": "error",
                        "failed_operation_id": read_failure.operation_id,
                        "error_type": error_type, "error_message": read_failure.data["error_message"],
                    })
                    self.assertEqual(saved.error, f"{error_type}: {read_failure.data['error_message']}")
                    self.assertEqual([request.url.path for request in requests], ["/search", "/extract"])
                    self.assertEqual(len(model.requests), 1 if same_step else 2)
                    if not same_step:
                        self.assertEqual(model.requests[1]["messages"][-1]["content"], search_success.data["content"])


if __name__ == "__main__":
    unittest.main()
