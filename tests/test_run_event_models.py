"""RunEvent 数据契约测试：只构造和序列化模型，不调用模型服务或工具。

阅读顺序：先看第一个测试的“准备 → 执行 → 断言”，再看 subTest 如何
复用同一条规则检查多个输入。assertRaises 检查预期异常；JSON 往返测试
检查序列化后是否仍能恢复相同数据，不代表事件已经接入文件存储。
"""

import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from pydantic import ValidationError

from harness.runtime.event import RunEvent


# 固定时间让测试可重复，不依赖运行测试的时刻或机器时区。
EVENT_TIME = datetime(2026, 12, 2, 8, 30, tzinfo=timezone.utc)


def event_input(event_type, data):
    """提供合法的公共字段，让测试集中改变自己要检查的输入。"""
    value = {
        "run_id": "run-001",
        "seq": 1,
        "event_type": event_type,
        "occurred_at": EVENT_TIME,
        "data": deepcopy(data),
    }
    if not event_type.startswith("run."):
        value.update(step=1, operation_id="operation-001")
    return value


def example_inputs():
    """八种事件的合法示例；每次返回新对象，避免测试之间共享可变数据。"""
    payloads = {
        "run.started": {"session_id": "session-001"},
        "run.finished": {
            "status": "failed", "stop_reason": "error",
            "failed_operation_id": "operation-001",
            "error_type": "RuntimeError", "error_message": "网页提取失败",
        },
        "model.started": {"model": "test-model"},
        "model.succeeded": {
            "duration_ms": 125.5, "finish_reason": "stop", "content": "完成",
            "tool_calls": [],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
        "model.failed": {
            "duration_ms": 12.5, "error_type": "RuntimeError", "error_message": "模型不可用",
        },
        "tool.started": {
            "tool_name": "web_search", "tool_call_id": "search-1",
            "tool_input": {"query": "资料", "max_results": 3},
        },
        "tool.succeeded": {
            "duration_ms": 25.5,
            "content": '{"results":[{"title":"资料","url":"https://example.com"}]}',
        },
        "tool.failed": {
            "duration_ms": 15.5, "stage": "execution",
            "error_type": "RuntimeError", "error_message": "网页提取失败",
        },
    }
    return {kind: event_input(kind, data) for kind, data in payloads.items()}


class TestRunEventContext(unittest.TestCase):
    def test_run_started_preserves_identity_and_has_no_call_context(self):
        """最简单的成功用例：验证调用者最终能拿到的字段。"""
        # 准备：构造输入，Run 级事件不提供 step 和 operation_id。
        value = event_input("run.started", {"session_id": "session-001"})

        # 执行：经过真实的 Pydantic 字段和跨字段校验。
        event = RunEvent(**value)

        # 断言：检查行为结果，而不是调用了哪个内部校验方法。
        self.assertEqual(event.run_id, "run-001")
        self.assertEqual(event.seq, 1)
        self.assertEqual(event.occurred_at, EVENT_TIME)
        self.assertEqual(event.data, {"session_id": "session-001"})
        self.assertIsNone(event.step)
        self.assertIsNone(event.operation_id)

    def test_run_events_reject_call_context(self):
        for kind in ("run.started", "run.finished"):
            for field, value in (("step", 1), ("operation_id", "operation-001")):
                # subTest 会标明失败的参数，也能继续检查剩余参数。
                with self.subTest(event_type=kind, field=field):
                    payload = example_inputs()[kind]
                    payload[field] = value
                    with self.assertRaisesRegex(ValidationError, field):
                        RunEvent(**payload)

    def test_call_events_require_both_step_and_operation_id(self):
        """回归保护：曾经的 else 缩进错误会绕过这些检查。"""
        for kind, example in example_inputs().items():
            if kind.startswith("run."):
                continue
            for field in ("step", "operation_id"):
                for missing in (True, False):
                    with self.subTest(event_type=kind, field=field, missing=missing):
                        payload = deepcopy(example)
                        if missing:
                            del payload[field]
                        else:
                            payload[field] = None
                        with self.assertRaisesRegex(ValidationError, field):
                            RunEvent(**payload)

    def test_sequence_and_step_require_positive_integers(self):
        for field in ("seq", "step"):
            for value in (0, -1, "1", True, 1.0):
                with self.subTest(field=field, value=value):
                    payload = example_inputs()["model.started"]
                    payload[field] = value
                    with self.assertRaises(ValidationError) as caught:
                        RunEvent(**payload)
                    # 字段错误检查 loc，比匹配整段异常文案更稳定。
                    self.assertEqual(caught.exception.errors()[0]["loc"], (field,))

    def test_blank_identifiers_are_rejected(self):
        for field in ("run_id", "operation_id"):
            for value in ("", " \t\n"):
                with self.subTest(field=field, value=value):
                    payload = example_inputs()["model.started"]
                    payload[field] = value
                    with self.assertRaises(ValidationError):
                        RunEvent(**payload)

    def test_timestamp_requires_timezone_and_preserves_offset(self):
        payload = example_inputs()["run.started"]
        payload["occurred_at"] = EVENT_TIME.replace(tzinfo=None)
        with self.assertRaises(ValidationError):
            RunEvent(**payload)

        local_time = EVENT_TIME.astimezone(timezone(timedelta(hours=8)))
        payload["occurred_at"] = local_time
        event = RunEvent(**payload)
        self.assertEqual(event.occurred_at, EVENT_TIME)
        self.assertEqual(event.occurred_at.utcoffset(), timedelta(hours=8))

    def test_required_envelope_fields_cannot_be_omitted(self):
        for field in ("run_id", "seq", "event_type", "occurred_at", "data"):
            with self.subTest(field=field):
                payload = example_inputs()["run.started"]
                del payload[field]
                with self.assertRaises(ValidationError) as caught:
                    RunEvent(**payload)
                self.assertEqual(caught.exception.errors()[0]["loc"], (field,))
                self.assertEqual(caught.exception.errors()[0]["type"], "missing")

    def test_unknown_event_types_and_extra_fields_are_rejected(self):
        for field, value in (("event_type", "tool.unknown"), ("unexpected", True)):
            with self.subTest(field=field):
                payload = example_inputs()["tool.started"]
                payload[field] = value
                with self.assertRaises(ValidationError):
                    RunEvent(**payload)


class TestEventDataValidation(unittest.TestCase):
    def test_all_event_types_reject_empty_payloads(self):
        """从 RunEvent 入口验证映射确实生效，防止遗漏某种事件后跳过校验。"""
        for kind in example_inputs():
            with self.subTest(event_type=kind):
                with self.assertRaises(ValidationError):
                    RunEvent(**event_input(kind, {}))

    def test_all_event_types_reject_extra_payload_fields(self):
        for kind, payload in example_inputs().items():
            with self.subTest(event_type=kind):
                payload["data"]["unexpected"] = True
                with self.assertRaises(ValidationError):
                    RunEvent(**payload)

    def test_event_type_selects_the_matching_payload_rules(self):
        cases = (
            ("tool.succeeded", {"model": "test-model"}),
            ("model.started", {"session_id": "session-001"}),
            ("run.started", {"status": "completed", "stop_reason": "completed"}),
        )
        for kind, data in cases:
            with self.subTest(event_type=kind):
                with self.assertRaises(ValidationError):
                    RunEvent(**event_input(kind, data))

    def test_durations_accept_zero_and_reject_invalid_numbers(self):
        kinds = ("tool.succeeded", "tool.failed", "model.succeeded", "model.failed")
        for kind in kinds:
            for value in (0, 1, 1.25):
                with self.subTest(event_type=kind, valid_duration=value):
                    payload = example_inputs()[kind]
                    payload["data"]["duration_ms"] = value
                    self.assertEqual(RunEvent(**payload).data["duration_ms"], value)
            for value in (-1, float("inf"), float("-inf"), float("nan"), "1", True):
                with self.subTest(event_type=kind, invalid_duration=value):
                    payload = example_inputs()[kind]
                    payload["data"]["duration_ms"] = value
                    with self.assertRaises(ValidationError):
                        RunEvent(**payload)

    def test_payload_identifiers_cannot_be_blank(self):
        cases = (
            ("run.started", "session_id"), ("model.started", "model"),
            ("tool.started", "tool_name"), ("tool.started", "tool_call_id"),
            ("tool.failed", "error_type"), ("model.failed", "error_type"),
            ("run.finished", "error_type"), ("run.finished", "failed_operation_id"),
        )
        for kind, field in cases:
            with self.subTest(event_type=kind, field=field):
                payload = example_inputs()[kind]
                payload["data"][field] = " \t"
                with self.assertRaises(ValidationError):
                    RunEvent(**payload)

    def test_tool_input_must_be_explicit_but_can_be_empty(self):
        payload = example_inputs()["tool.started"]
        payload["data"]["tool_input"] = {}
        self.assertEqual(RunEvent(**payload).data["tool_input"], {})

        for value in (None, []):
            with self.subTest(tool_input=value):
                payload["data"]["tool_input"] = value
                with self.assertRaises(ValidationError):
                    RunEvent(**payload)
        del payload["data"]["tool_input"]
        with self.assertRaises(ValidationError):
            RunEvent(**payload)

    def test_tool_result_can_be_empty_but_cannot_be_missing_or_null(self):
        payload = example_inputs()["tool.succeeded"]
        payload["data"]["content"] = ""
        self.assertEqual(RunEvent(**payload).data["content"], "")

        payload["data"]["content"] = None
        with self.assertRaises(ValidationError):
            RunEvent(**payload)
        del payload["data"]["content"]
        with self.assertRaises(ValidationError):
            RunEvent(**payload)

    def test_tool_failure_stage_is_constrained(self):
        for stage in ("validation", "execution", "result_validation"):
            with self.subTest(stage=stage):
                payload = example_inputs()["tool.failed"]
                payload["data"]["stage"] = stage
                self.assertEqual(RunEvent(**payload).data["stage"], stage)
        payload["data"]["stage"] = "unknown"
        with self.assertRaises(ValidationError):
            RunEvent(**payload)

    def test_call_failures_require_error_fields_but_allow_empty_messages(self):
        for kind in ("tool.failed", "model.failed"):
            payload = example_inputs()[kind]
            payload["data"]["error_message"] = ""
            self.assertEqual(RunEvent(**payload).data["error_message"], "")
            for field in ("error_type", "error_message"):
                with self.subTest(event_type=kind, missing_field=field):
                    invalid = deepcopy(payload)
                    del invalid["data"][field]
                    with self.assertRaises(ValidationError):
                        RunEvent(**invalid)

    def test_non_json_objects_are_rejected_inside_payloads(self):
        for kind, field in (("tool.started", "tool_input"), ("model.succeeded", "usage")):
            with self.subTest(event_type=kind, field=field):
                payload = example_inputs()[kind]
                payload["data"][field] = {"nested": [object()]}
                with self.assertRaises(ValidationError):
                    RunEvent(**payload)


class TestModelEventData(unittest.TestCase):
    def test_success_preserves_requested_tool_calls(self):
        call = {
            "tool_call_id": "search-1", "tool_name": "web_search",
            "tool_input": {"query": "资料", "max_results": 3},
        }
        event = RunEvent(**event_input("model.succeeded", {
            "duration_ms": 100, "finish_reason": "tool_calls",
            "content": None, "tool_calls": [call], "usage": None,
        }))
        self.assertEqual(event.data["tool_calls"], [call])
        self.assertIsNone(event.data["content"])
        loaded = RunEvent.model_validate_json(event.model_dump_json())
        self.assertEqual(loaded.data["tool_calls"], [call])

    def test_truncated_response_can_have_no_content_or_tool_calls(self):
        event = RunEvent(**event_input("model.succeeded", {
            "duration_ms": 100, "finish_reason": "length",
        }))
        self.assertIsNone(event.data["content"])
        self.assertEqual(event.data["tool_calls"], [])
        self.assertEqual(event.data["finish_reason"], "length")

    def test_invalid_responses_are_rejected_through_run_event(self):
        cases = (
            {"finish_reason": "stop", "content": None},
            {"finish_reason": "tool_calls", "content": None, "tool_calls": []},
            {"finish_reason": "tool_calls", "content": "继续", "tool_calls": []},
            {"finish_reason": "unknown", "content": "完成"},
            {"finish_reason": None, "content": "完成"},
            {"finish_reason": "tool_calls", "tool_calls": [{"tool_name": "web_search"}]},
        )
        for response in cases:
            with self.subTest(response=response):
                with self.assertRaises(ValidationError):
                    RunEvent(**event_input("model.succeeded", {"duration_ms": 1, **response}))

    def test_unknown_usage_is_distinct_from_zero_usage(self):
        for usage in (None, {"total_tokens": 0}, {"total_tokens": 15}):
            with self.subTest(usage=usage):
                payload = example_inputs()["model.succeeded"]
                payload["data"]["usage"] = usage
                event = RunEvent(**payload)
                loaded = RunEvent.model_validate_json(event.model_dump_json())
                self.assertEqual(loaded.data["usage"], usage)

    def test_default_tool_call_lists_are_independent(self):
        payload = event_input("model.succeeded", {"duration_ms": 1, "finish_reason": "length"})
        first = RunEvent(**payload)
        second = RunEvent(**payload)
        first.data["tool_calls"].append({
            "tool_call_id": "call-1", "tool_name": "web_search", "tool_input": {},
        })
        self.assertEqual(second.data["tool_calls"], [])
        self.assertNotIn("tool_calls", payload["data"])


class TestRunFinishedData(unittest.TestCase):
    def test_status_and_stop_reason_combinations(self):
        """用规则表检查全部组合，避免只测 completed 的正常路径。"""
        valid_pairs = {
            ("completed", "completed"),
            ("stopped", "max_steps"),
            ("stopped", "max_tool_calls"),
            ("stopped", "output_truncated"),
            ("failed", "error"),
        }
        for status in ("completed", "stopped", "failed"):
            for reason in ("completed", "max_steps", "max_tool_calls", "output_truncated", "error"):
                with self.subTest(status=status, stop_reason=reason):
                    data = {"status": status, "stop_reason": reason}
                    if status == "failed":
                        data.update(error_type="RuntimeError", error_message="失败")
                    payload = event_input("run.finished", data)
                    if (status, reason) in valid_pairs:
                        event = RunEvent(**payload)
                        self.assertEqual(event.data["status"], status)
                        self.assertEqual(event.data["stop_reason"], reason)
                    else:
                        with self.assertRaises(ValidationError):
                            RunEvent(**payload)

    def test_failed_run_requires_error_type_and_message(self):
        for field in ("error_type", "error_message"):
            for missing in (True, False):
                with self.subTest(field=field, missing=missing):
                    payload = example_inputs()["run.finished"]
                    if missing:
                        del payload["data"][field]
                    else:
                        payload["data"][field] = None
                    with self.assertRaises(ValidationError):
                        RunEvent(**payload)

    def test_failed_run_allows_empty_message_and_optional_call_reference(self):
        for reference in (None, "operation-read-001"):
            with self.subTest(failed_operation_id=reference):
                event = RunEvent(**event_input("run.finished", {
                    "status": "failed", "stop_reason": "error",
                    "error_type": "RuntimeError", "error_message": "",
                    "failed_operation_id": reference,
                }))
                self.assertEqual(event.data["failed_operation_id"], reference)
                self.assertEqual(event.data["error_message"], "")
                # 引用位于 data 中，不应改变 Run 事件自身的调用上下文。
                self.assertIsNone(event.operation_id)
                self.assertIsNone(event.step)

    def test_nonfailed_runs_cannot_carry_failure_details(self):
        for status, reason in (("completed", "completed"), ("stopped", "max_steps")):
            for field, value in (
                ("failed_operation_id", "operation-001"),
                ("error_type", "RuntimeError"),
                ("error_message", ""),
            ):
                with self.subTest(status=status, field=field):
                    payload = event_input("run.finished", {
                        "status": status, "stop_reason": reason, field: value,
                    })
                    with self.assertRaises(ValidationError):
                        RunEvent(**payload)

    def test_run_finished_cannot_have_running_status(self):
        with self.assertRaises(ValidationError):
            RunEvent(**event_input("run.finished", {
                "status": "running", "stop_reason": "completed",
            }))


class TestRunEventSerialization(unittest.TestCase):
    def test_all_eight_event_types_round_trip_without_losing_data(self):
        for kind, payload in example_inputs().items():
            with self.subTest(event_type=kind):
                original = deepcopy(payload)
                event = RunEvent(**payload)

                # 模拟“保存为 JSON 文本 → 重新解析”；此处尚未涉及文件存储。
                loaded = RunEvent.model_validate_json(event.model_dump_json())

                self.assertEqual(loaded, event)
                self.assertEqual(payload, original)
                # 除了比较往返一致，还与原始数据比对，防止构造时已经丢数据。
                for field, value in original["data"].items():
                    self.assertEqual(loaded.data[field], value)


if __name__ == "__main__":
    unittest.main()
