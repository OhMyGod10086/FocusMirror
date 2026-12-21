"""给 SSE 推送消息用的事件总线（每个打开的页面各自一个队列，互不抢消息）。

- 多标签页同时打开时收到的消息一致；
- 某个页面卡住导致队列满了，就丢掉最旧的消息，不会卡住后端或其他页面；
- 断开连接时自动把队列删掉。
"""

from __future__ import annotations

import json
import queue
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from config import VALID_EVENTS, VALID_MODES

SSE_REQUIRED_KEYS = frozenset({"focus_score", "event", "remaining_sec", "mode", "ts"})


def validate_sse_payload(payload: dict[str, Any]) -> None:
    """检查 SSE 消息是不是刚好那 5 个字段。"""
    keys = set(payload.keys())
    if keys != SSE_REQUIRED_KEYS:
        raise ValueError(
            f"SSE 字段不对: 需要 {sorted(SSE_REQUIRED_KEYS)}，实际 {sorted(keys)}"
        )
    if payload["event"] is not None and payload["event"] not in VALID_EVENTS:
        raise ValueError(f"SSE event 字段非法: {payload['event']!r}")
    if payload["mode"] not in VALID_MODES:
        raise ValueError(f"SSE mode 字段非法: {payload['mode']!r}")


class EventBus:
    """线程安全的轻量级内存 Pub-Sub 总线。"""

    def __init__(self, max_queue_size: int = 32) -> None:
        self._max_queue_size = max(1, int(max_queue_size))
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue[dict[str, Any] | None]] = []
        self._closed = False

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    @contextmanager
    def subscribe(self) -> Iterator[queue.Queue[dict[str, Any] | None]]:
        q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            if self._closed:
                q.put_nowait(None)
            else:
                self._subscribers.append(q)
        try:
            yield q
        finally:
            with self._lock:
                if q in self._subscribers:
                    self._subscribers.remove(q)

    def publish(self, payload: dict[str, Any]) -> int:
        """检查格式后发给所有正在连接的页面；返回成功发出的数量。"""
        validate_sse_payload(payload)
        message = dict(payload)
        delivered = 0
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(message)
                delivered += 1
            except queue.Full:
                # 丢弃最旧消息，保证慢客户端拿到最新状态且不阻塞生产者
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(message)
                    delivered += 1
                except queue.Full:
                    pass
        return delivered

    def close_all(self) -> None:
        """发个 None 通知各个连接关闭。"""
        with self._lock:
            self._closed = True
            targets = list(self._subscribers)
            self._subscribers.clear()
        for q in targets:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass


def format_sse_message(payload: dict[str, Any]) -> str:
    """将负载序列化为标准 SSE data 帧（UTF-8 原样输出中文）。"""
    validate_sse_payload(payload)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"data: {encoded}\n\n"
