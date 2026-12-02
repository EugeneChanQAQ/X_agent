import re

from pathlib import Path
from pydantic import ValidationError

from harness.runtime.event import RunEvent

class MemoryEventStore:
    """按 Run 保存执行事件，数据仅保存在当前进程的内存中。"""

    def __init__(self) -> None:
        self._events: dict[str, list[RunEvent]] = {}

    async def append(self, event: RunEvent) -> None:
        """追加事件，并保存独立副本。"""

         # 先复制，避免调用者之后修改原事件影响存储。
        snapshot = event.model_copy(deep=True)

        if snapshot.run_id not in self._events:
            self._events[snapshot.run_id] = []

        self._events[snapshot.run_id].append(snapshot)

    async def list_events(self, run_id: str) -> list[RunEvent]:
        
        events = self._events.get(run_id, [])

        return [
            event.model_copy(deep=True)
            for event in events
        ]

class JsonEventStore:
    """每个 Run 使用一个 JSONL 文件，按追加顺序保存事件。"""
    def __init__(self, directory: Path) -> None:
        self._directory = Path(directory)

    def _event_path(self, run_id: str) -> Path:
        """校验 Run ID，并生成对应文件路径。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
            raise ValueError(
                "run_id 只能包含字母、数字、下划线和连字符。"
            )

        return self._directory / f"{run_id}.jsonl"

    async def append(self, event: RunEvent) -> None:
        """将一条事件追加到文件末尾。"""

        path = self._event_path(event.run_id)

        # 先序列化，再操作文件。
        # 不设置 indent，确保一条事件只占一个物理行。
        content = (
            event.model_dump_json() + "\n"
        ).encode("utf-8")

        self._directory.mkdir(parents=True, exist_ok=True)

        with path.open("a+b") as file:
            file.seek(0,2)

            if file.tell() > 0:
                # 非空文件的最后一个字节必须是换行符。
                file.seek(-1, 2)

                if file.read(1) != b"\n":
                    raise ValueError(
                        f"事件文件末尾缺少换行符，拒绝追加：{path}"
                    )

            file.write(content)
        # 退出 with 时关闭文件，并刷新 Python 的文件缓冲。

    async def list_events(self, run_id: str) -> list[RunEvent]:
        """读取指定 Run 的全部事件；文件不存在时返回空列表。"""
        path = self._event_path(run_id)

        try:
            file = path.open("r", encoding="utf-8")
        except FileNotFoundError:
            return []

        events: list[RunEvent] = []

        with file:
            for line_number, line in enumerate(file, start=1):
                if not line.endswith("\n"):
                    raise ValueError(
                        f"{path} 第 {line_number} 行缺少结束换行符。"
                    )
                
                try:
                    event = RunEvent.model_validate_json(line)
                except ValidationError as exc:
                    raise ValueError(
                        f"{path} 第 {line_number} 行"
                        "不是有效的 RunEvent。"
                    ) from exc

                if event.run_id != run_id:
                    raise ValueError(
                        f"{path} 第 {line_number} 行的 "
                        "run_id 与查询不一致。"
                    )
                events.append(event)

        return events
