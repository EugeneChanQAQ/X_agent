"""事件存储测试，只使用内存和临时目录，不访问项目中的真实运行记录。

学习提示：
- IsolatedAsyncioTestCase 支持 async 测试方法，可以直接 await 存储接口。
- TemporaryDirectory 配合 addCleanup，让每个测试获得独立目录并自动清理。
- subTest 用同一条规则检查多组输入；patch 用来确定性地模拟文件系统失败。
- 这里只验证存储接口，尚未验证 Runtime 自动生成或关联执行事件。
"""

import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic import ValidationError

from harness.runtime.event import RunEvent
from harness.runtime.event_store import JsonEventStore, MemoryEventStore


def make_event(run_id="run-001", seq=1):
    """返回合法事件；嵌套字典和列表用于检查深拷贝，固定时间避免时钟依赖。"""
    return RunEvent(
        run_id=run_id,
        seq=seq,
        event_type="tool.started",
        occurred_at=datetime(2026, 12, 2, 8, 30, tzinfo=timezone.utc),
        step=1,
        operation_id=f"operation-{seq}",
        data={
            "tool_name": "web_search",
            "tool_call_id": f"search-{seq}",
            "tool_input": {
                "query": "研究资料",
                "options": {"topics": ["科技", "市场"]},
            },
        },
    )


class TestMemoryEventStore(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = MemoryEventStore()

    async def test_missing_run_returns_an_independent_empty_list(self):
        events = await self.store.list_events("missing")
        self.assertEqual(events, [])

        events.append(make_event())
        self.assertEqual(await self.store.list_events("missing"), [])

    async def test_append_keeps_every_event_in_insertion_order(self):
        # 存储层保持追加顺序；序号生成和连续性由后续记录器负责。
        events = [make_event(seq=2), make_event(seq=1), make_event(seq=3)]
        for event in events:
            await self.store.append(event)

        self.assertEqual(await self.store.list_events("run-001"), events)

    async def test_interleaved_runs_are_isolated(self):
        first, other, second = make_event(), make_event("run-002"), make_event(seq=2)
        for event in (first, other, second):
            await self.store.append(event)

        self.assertEqual(await self.store.list_events("run-001"), [first, second])
        self.assertEqual(await self.store.list_events("run-002"), [other])

    async def test_append_saves_a_deep_copy_of_the_event(self):
        event = make_event()
        expected = event.model_copy(deep=True)
        await self.store.append(event)

        event.run_id = "changed"
        event.data["tool_input"]["options"]["topics"].append("修改")

        self.assertEqual(await self.store.list_events("run-001"), [expected])
        self.assertEqual(await self.store.list_events("changed"), [])

    async def test_read_returns_independent_list_and_nested_events(self):
        event = make_event()
        await self.store.append(event)
        loaded = await self.store.list_events(event.run_id)

        loaded[0].seq = 99
        loaded[0].data["tool_input"]["options"]["topics"].clear()
        # 先验证嵌套内容隔离，再验证清空返回列表不会清空内部列表。
        self.assertEqual(await self.store.list_events(event.run_id), [event])
        loaded.clear()
        self.assertEqual(await self.store.list_events(event.run_id), [event])

    async def test_later_append_does_not_change_an_earlier_read(self):
        first, second = make_event(), make_event(seq=2)
        await self.store.append(first)
        earlier_read = await self.store.list_events(first.run_id)

        await self.store.append(second)

        self.assertEqual(earlier_read, [first])
        self.assertEqual(await self.store.list_events(first.run_id), [first, second])

    async def test_store_instances_have_independent_memory(self):
        await self.store.append(make_event())
        another_store = MemoryEventStore()
        self.assertEqual(await another_store.list_events("run-001"), [])


class TestJsonEventStore(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary_directory = TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        # 使用尚不存在的子目录，可以检查查询是否意外创建目录。
        self.directory = Path(temporary_directory.name) / "events"
        self.store = JsonEventStore(self.directory)

    async def test_missing_run_returns_empty_without_creating_files(self):
        self.assertEqual(await self.store.list_events("missing"), [])
        self.assertFalse(self.directory.exists())

    async def test_second_append_preserves_first_event_and_survives_reopening(self):
        """核心回归：第二次追加必须执行成功，保护曾经误用 tell() 的位置。"""
        # 准备：保存第一条事件，并记下实际文件内容。
        first, second = make_event(), make_event(seq=2)
        await self.store.append(first)
        path = self.directory / "run-001.jsonl"
        before = path.read_bytes()

        # 执行：追加第二条，再用一个新 Store 从磁盘读取。
        await self.store.append(second)
        reopened = JsonEventStore(self.directory)
        loaded = await reopened.list_events("run-001")

        # 断言：旧内容仍在，新增事件完整，顺序正确。
        self.assertTrue(path.read_bytes().startswith(before))
        self.assertEqual(loaded, [first, second])
        self.assertEqual(len(path.read_bytes().splitlines()), 2)

    async def test_reopened_store_can_continue_appending_in_file_order(self):
        first, second = make_event(seq=2), make_event(seq=1)
        await self.store.append(first)
        reopened = JsonEventStore(self.directory)

        await reopened.append(second)

        self.assertEqual(await self.store.list_events("run-001"), [first, second])

    async def test_interleaved_runs_use_separate_files(self):
        first, other, second = make_event(), make_event("run-002"), make_event(seq=2)
        for event in (first, other, second):
            await self.store.append(event)

        reopened = JsonEventStore(self.directory)
        self.assertEqual(await reopened.list_events("run-001"), [first, second])
        self.assertEqual(await reopened.list_events("run-002"), [other])
        self.assertEqual(
            {path.name for path in self.directory.iterdir()},
            {"run-001.jsonl", "run-002.jsonl"},
        )

    async def test_mutating_input_or_loaded_events_does_not_change_file(self):
        event = make_event()
        expected = event.model_copy(deep=True)
        await self.store.append(event)

        event.run_id = "changed"
        event.data["tool_input"]["options"]["topics"].append("修改输入")
        self.assertEqual(await self.store.list_events("run-001"), [expected])
        self.assertEqual(await self.store.list_events("changed"), [])

        loaded = await self.store.list_events("run-001")
        loaded[0].data["tool_input"]["options"]["topics"].clear()
        self.assertEqual(await self.store.list_events("run-001"), [expected])
        loaded.clear()
        self.assertEqual(await self.store.list_events("run-001"), [expected])

    async def test_unicode_and_content_newlines_stay_inside_one_json_record(self):
        event = RunEvent(
            run_id="run-001", seq=1, event_type="tool.succeeded",
            occurred_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
            step=1, operation_id="operation-1",
            data={"duration_ms": 12.5, "content": '中文资料 📚\n第二行\r\n"引号"和\\路径'},
        )
        await self.store.append(event)

        raw = (self.directory / "run-001.jsonl").read_bytes()
        self.assertEqual(raw.count(b"\n"), 1)
        self.assertTrue(raw.endswith(b"\n"))
        # 正文换行被 JSON 转义；UTF-8 解码和 JSON 解析后应完全恢复。
        self.assertEqual(RunEvent.model_validate_json(raw.decode("utf-8")), event)
        self.assertEqual(await self.store.list_events(event.run_id), [event])

    async def test_existing_empty_file_can_be_read_and_appended(self):
        self.directory.mkdir()
        (self.directory / "run-001.jsonl").touch()
        self.assertEqual(await self.store.list_events("run-001"), [])

        event = make_event()
        await self.store.append(event)
        self.assertEqual(await self.store.list_events(event.run_id), [event])

    async def test_invalid_run_ids_are_rejected_before_file_access(self):
        for run_id in ("", " ", "../escape", "/absolute", "a/b", "a\\b", ".", ".."):
            with self.subTest(run_id=run_id):
                with self.assertRaisesRegex(ValueError, "run_id"):
                    await self.store.list_events(run_id)
                # model_copy(update=...) 不会重新校验，专门用于检查存储层自己的防线。
                invalid = make_event().model_copy(update={"run_id": run_id})
                with self.assertRaisesRegex(ValueError, "run_id"):
                    await self.store.append(invalid)
        self.assertFalse(self.directory.exists())

    async def test_corrupt_records_report_line_and_keep_original_file(self):
        first = make_event()
        await self.store.append(first)
        path = self.directory / "run-001.jsonl"
        prefix = path.read_bytes()

        for corrupt_line in (b"{broken}\n", b"{}\n", b"\n"):
            with self.subTest(corrupt_line=corrupt_line):
                damaged = prefix + corrupt_line
                path.write_bytes(damaged)
                with self.assertRaisesRegex(ValueError, "第 2 行") as caught:
                    await self.store.list_events("run-001")
                self.assertIn(str(path), str(caught.exception))
                # 包装后的异常仍保留底层 Pydantic 错误，方便排查具体字段。
                self.assertIsInstance(caught.exception.__cause__, ValidationError)
                self.assertEqual(path.read_bytes(), damaged)

    async def test_mismatched_run_id_is_rejected_without_modification(self):
        first, other = make_event(), make_event("another-run")
        await self.store.append(first)
        path = self.directory / "run-001.jsonl"
        damaged = path.read_bytes() + (other.model_dump_json() + "\n").encode("utf-8")
        path.write_bytes(damaged)

        with self.assertRaisesRegex(ValueError, "第 2 行.*run_id"):
            await self.store.list_events("run-001")
        self.assertEqual(path.read_bytes(), damaged)

    async def test_missing_final_newline_blocks_read_and_further_append(self):
        first, second = make_event(), make_event(seq=2)
        await self.store.append(first)
        path = self.directory / "run-001.jsonl"
        prefix = path.read_bytes()

        # 完整 JSON 但没有换行，也不满足当前存储格式对记录结束的约定。
        for tail in (b'{"partial":', second.model_dump_json().encode("utf-8")):
            with self.subTest(tail=tail):
                damaged = prefix + tail
                path.write_bytes(damaged)
                with self.assertRaisesRegex(ValueError, "第 2 行.*换行"):
                    await self.store.list_events("run-001")
                with self.assertRaisesRegex(ValueError, "缺少换行符"):
                    await self.store.append(second)
                self.assertEqual(path.read_bytes(), damaged)

    async def test_invalid_utf8_is_reported_without_overwriting_file(self):
        await self.store.append(make_event())
        path = self.directory / "run-001.jsonl"
        damaged = path.read_bytes() + b"\xff\n"
        path.write_bytes(damaged)

        with self.assertRaises(UnicodeDecodeError):
            await self.store.list_events("run-001")
        self.assertEqual(path.read_bytes(), damaged)

    async def test_read_permission_error_is_not_treated_as_missing_file(self):
        await self.store.append(make_event())
        with patch.object(Path, "open", side_effect=PermissionError("模拟读取被拒绝")):
            with self.assertRaisesRegex(PermissionError, "模拟读取被拒绝"):
                await self.store.list_events("run-001")

    async def test_append_open_failure_preserves_existing_records(self):
        first = make_event()
        await self.store.append(first)
        path = self.directory / "run-001.jsonl"
        before = path.read_bytes()

        with patch.object(Path, "open", side_effect=PermissionError("模拟写入被拒绝")):
            with self.assertRaisesRegex(PermissionError, "模拟写入被拒绝"):
                await self.store.append(make_event(seq=2))

        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(await self.store.list_events("run-001"), [first])

    async def test_serialization_failure_happens_before_directory_creation(self):
        event = make_event()
        with patch.object(RunEvent, "model_dump_json", side_effect=ValueError("模拟序列化失败")):
            with self.assertRaisesRegex(ValueError, "模拟序列化失败"):
                await self.store.append(event)
        self.assertFalse(self.directory.exists())

    async def test_partial_write_preserves_old_prefix_and_blocks_next_append(self):
        """故障注入：真实写入部分字节后抛错，验证半条记录不会被继续拼接。"""
        first, second = make_event(), make_event(seq=2)
        await self.store.append(first)
        path = self.directory / "run-001.jsonl"
        before = path.read_bytes()
        original_open = Path.open

        class PartialWriteFile:
            def __init__(self, file):
                self.file = file

            def __enter__(self):
                self.file.__enter__()
                return self

            def __exit__(self, *args):
                return self.file.__exit__(*args)

            def __getattr__(self, name):
                # seek、tell、read 等操作仍使用真实文件。
                return getattr(self.file, name)

            def write(self, content):
                self.file.write(content[:10])
                self.file.flush()
                raise OSError("模拟追加中断")

        def interrupted_open(target, mode="r", *args, **kwargs):
            file = original_open(target, mode, *args, **kwargs)
            if target == path and mode == "a+b":
                return PartialWriteFile(file)
            return file

        with patch.object(Path, "open", new=interrupted_open):
            with self.assertRaisesRegex(OSError, "模拟追加中断"):
                await self.store.append(second)

        damaged = path.read_bytes()
        self.assertEqual(damaged[:len(before)], before)
        self.assertEqual(len(damaged), len(before) + 10)
        self.assertFalse(damaged.endswith(b"\n"))
        self.assertEqual(RunEvent.model_validate_json(damaged.split(b"\n")[0]), first)

        # 当前读取策略是遇到损坏就报错，不会自动返回前缀或修复文件。
        with self.assertRaisesRegex(ValueError, "第 2 行.*换行"):
            await self.store.list_events("run-001")
        with self.assertRaisesRegex(ValueError, "缺少换行符"):
            await self.store.append(make_event(seq=3))
        self.assertEqual(path.read_bytes(), damaged)


if __name__ == "__main__":
    unittest.main()
