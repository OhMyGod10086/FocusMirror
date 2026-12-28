"""会话开始/结束、模式切换、报告查询和 SSE 消息拼装。"""

from __future__ import annotations

import logging
from typing import Any

from config import VALID_MODES, Config
from service.db import Database
from service.event_bus import EventBus
from service.state import AppState, now_iso

logger = logging.getLogger(__name__)


class NoActiveSessionError(RuntimeError):
    """尝试停止不存在的活跃会话时抛出。"""


class SessionService:
    """协调 AppState、Database 与 EventBus 的业务服务层。"""

    def __init__(self, config: Config, state: AppState, db: Database, event_bus: EventBus) -> None:
        self._config = config
        self._state = state
        self._db = db
        self._event_bus = event_bus

    def start_session(self, duration_min: int) -> dict[str, Any]:
        if isinstance(duration_min, bool) or not isinstance(duration_min, int):
            raise ValueError("duration_min 必须是整数")
        if not (self._config.min_duration_min <= duration_min <= self._config.max_duration_min):
            raise ValueError(
                f"duration_min 必须在 {self._config.min_duration_min} 到 {self._config.max_duration_min} 分钟之间"
            )

        if self._state.snapshot().active:
            logger.info("检测到旧的活跃会话，开启新会话前自动结束旧会话")
            self.stop_session()

        started_at = now_iso()
        session_id = self._db.create_session(started_at=started_at, duration_min=duration_min)
        self._state.begin_session(session_id=session_id, started_at=started_at, duration_min=duration_min)
        self._state.record_score_point()
        logger.info("专注会话已开始: session_id=%s, duration_min=%s", session_id, duration_min)
        return {"session_id": session_id, "started_at": started_at}

    def stop_session(self) -> dict[str, Any]:
        finished = self._state.finish_session()
        if finished is None:
            raise NoActiveSessionError("当前没有进行中的专注会话")

        snap, series = finished
        assert snap.session_id is not None
        ended_at = now_iso()
        if not series:
            series = [{"t": int(snap.elapsed_sec), "score": snap.focus_score}]
        avg_score = round(sum(float(p["score"]) for p in series) / len(series), 1)
        self._db.end_session(
            session_id=snap.session_id,
            ended_at=ended_at,
            avg_score=avg_score,
            score_series=series,
        )

        summary = {
            "session_id": snap.session_id,
            "duration_min": snap.duration_min,
            "elapsed_sec": int(round(snap.elapsed_sec)),
            "paused_sec": int(round(snap.paused_sec)),
            "blink_count": snap.blink_count,
            "head_down_count": snap.head_down_count,
            "away_count": snap.away_count,
            "mode": snap.mode,
        }
        logger.info("专注会话已结束: session_id=%s, avg_score=%s", snap.session_id, avg_score)
        return {"ended_at": ended_at, "avg_score": avg_score, "summary": summary}

    def set_mode(self, mode: str) -> dict[str, Any]:
        if mode not in VALID_MODES:
            raise ValueError(f"mode 非法: {mode!r}，仅允许 'normal' 或 'reading'")
        current = self._state.set_mode(mode)
        logger.info("运行模式已切换为: %s", current)
        return {"mode": current, "ok": True}

    def get_report(self, session_id: int) -> dict[str, Any] | None:
        return self._db.get_report(session_id)

    def get_history(self, limit: int | None = None) -> list[dict[str, Any]]:
        safe_limit = self._config.default_history_limit if limit is None else limit
        return self._db.get_history(limit=safe_limit)

    def flush_score_series(self) -> None:
        dirty = self._state.pop_dirty_score_series()
        if dirty is None:
            return
        session_id, series = dirty
        self._db.save_score_series(session_id, series)

    def build_sse_payload(self, event_override: str | None = None, *, use_override: bool = False) -> dict[str, Any]:
        """拼装接口约定的 5 字段 SSE 数据（不要增删键）。"""
        snap = self._state.snapshot()
        event_val = event_override if use_override else snap.event
        return {
            "focus_score": snap.focus_score,
            "event": event_val,
            "remaining_sec": snap.remaining_sec,
            "mode": snap.mode,
            "ts": snap.ts,
        }

    def publish_sse_tick(self, *, latched_event: str | None = None) -> dict[str, Any]:
        """记录评分点并向所有 SSE 客户端广播本拍五字段状态。

        严格对齐 C 线 FRONTEND.md 约定：
        - `away` 作为持续离座状态，在离座期间每秒持续推送，回座后恢复 `null`；
        - `blink` / `head_down` 取自 AppState 的待发队列，与数据库写入同源同序，
          同一秒内并发出现多个事件时逐条推送，不再互相挤掉；
        - `latched_event` 仅为兼容旧调用方保留。
        """
        self._state.record_score_point()
        snap = self._state.snapshot()
        pending = self._state.drain_pending_sse_events()
        if latched_event in ("blink", "head_down"):
            pending.append(latched_event)
        continuous: str | None = "away" if snap.event == "away" else None
        if pending:
            events: list[str | None] = list(pending)
            if continuous == "away":
                events.append("away")
        else:
            events = [continuous]
        last_payload: dict[str, Any] | None = None
        for event_val in events:
            last_payload = self.build_sse_payload(event_val, use_override=True)
            self._event_bus.publish(last_payload)
        assert last_payload is not None
        return last_payload
