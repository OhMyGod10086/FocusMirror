"""线程安全的全局运行状态、计时引擎、校准状态机与事件去重。

设计要点：
1. 共享状态读写都加 RLock，对外返回副本，防止多线程互相改乱。
2. 剩余时间 remaining_sec 用 time.monotonic() 算，不受系统时间跳变影响。
3. 离座暂停按“当前帧是不是 away”来控制（离座时暂停，任一非 away 帧立刻恢复），
   防止人坐回来后倒计时一直停着不动。
4. 校准采够帧数就标成完成，后面再来的帧直接忽略，免得在 API 返回前把结果覆盖掉。
5. 事件入库与 SSE 离散事件同源去重：离座和低头刚开始时写库并入待发队列（持续状态仍按帧反映）；眨眼加 0.35s 冷却避免重复算。
"""

from __future__ import annotations

import logging
import math
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from config import VALID_CALIBRATION_PHASES, VALID_EVENTS, VALID_MODES, Config

logger = logging.getLogger(__name__)


def now_iso() -> str:
    """返回接口约定的本地 ISO 8601 时间戳（精确到秒）。"""
    return datetime.now().replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class SessionSnapshot:
    """当前会话的状态副本。"""

    active: bool
    session_id: int | None
    started_at: str | None
    duration_min: int
    duration_sec: int
    elapsed_sec: float
    paused_sec: float
    remaining_sec: int
    paused: bool
    mode: str
    focus_score: int
    event: str | None
    value: float
    ear: float | None
    ts: str
    blink_count: int
    head_down_count: int
    away_count: int
    threshold_ear: float
    camera_status: str
    algorithm_name: str
    is_mock: bool


@dataclass
class _CalibrationState:
    active: bool = False
    done: bool = False
    phase: str | None = None
    target_frames: int = 30
    samples: list[float] = field(default_factory=list)
    completed_event: threading.Event = field(default_factory=threading.Event)
    result_median: float | None = None


class AppState:
    """FocusMirror 运行时状态中心。"""

    def __init__(self, config: Config, clock: Any = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._lock = threading.RLock()

        # 会话元数据与计时
        self._session_id: int | None = None
        self._started_at: str | None = None
        self._duration_min: int = config.default_duration_min
        self._duration_sec: int = config.default_duration_min * 60
        self._start_mono: float | None = None
        self._paused_total_sec: float = 0.0
        self._away_started_mono: float | None = None

        # 运行模式与实时检测结果
        self._mode: str = config.default_mode
        self._focus_score: int = 100
        self._current_event: str | None = None
        self._current_value: float = 0.0
        self._current_ear: float | None = None
        self._last_ts: str = now_iso()

        # 统计与去重
        self._blink_count: int = 0
        self._head_down_count: int = 0
        self._away_count: int = 0
        self._active_persisted_state: str | None = None
        self._last_blink_persist_mono: float = -1e9
        self._last_blink_sse_mono: float = -1e9

        # 校准参数
        self._open_ear: float | None = None
        self._close_ear: float | None = None
        self._threshold_ear: float = config.default_threshold_ear
        self._calibration = _CalibrationState(target_frames=config.calibration_frames)

        # 评分序列缓冲（仅在活跃会话期间追加）
        self._score_series: list[dict[str, int]] = []
        self._last_score_series_t: int = -1
        self._score_series_dirty: bool = False

        # 待推送 SSE 的离散事件队列：与写库事件同源同序，避免两路去重不一致丢事件
        self._pending_sse_events: deque[str] = deque(maxlen=64)

        # 诊断信息
        self._camera_status: str = "initializing"
        self._algorithm_name: str = "pending"
        self._is_mock: bool = True

    # ------------------------------------------------------------------
    # 会话与计时
    # ------------------------------------------------------------------
    def begin_session(self, session_id: int, started_at: str, duration_min: int) -> None:
        with self._lock:
            now_mono = self._clock()
            self._session_id = session_id
            self._started_at = started_at
            self._duration_min = duration_min
            self._duration_sec = duration_min * 60
            self._start_mono = now_mono
            self._paused_total_sec = 0.0
            self._away_started_mono = now_mono if self._current_event == "away" else None
            self._blink_count = 0
            self._head_down_count = 0
            self._away_count = 0
            self._active_persisted_state = None
            self._last_blink_persist_mono = -1e9
            self._score_series = []
            self._last_score_series_t = -1
            self._score_series_dirty = False
            self._pending_sse_events.clear()

    def finish_session(self) -> tuple[SessionSnapshot, list[dict[str, int]]] | None:
        """结束当前会话，返回结束时的状态和评分记录副本。"""
        with self._lock:
            if self._session_id is None:
                return None
            # 若结束时仍在 away 暂停中，先结算暂停时长
            now_mono = self._clock()
            if self._away_started_mono is not None:
                self._paused_total_sec += max(0.0, now_mono - self._away_started_mono)
                self._away_started_mono = None
            snap = self._build_snapshot_locked(now_mono)
            series_copy = list(self._score_series)

            self._session_id = None
            self._started_at = None
            self._start_mono = None
            self._paused_total_sec = 0.0
            self._active_persisted_state = None
            self._score_series = []
            self._last_score_series_t = -1
            self._score_series_dirty = False
            self._pending_sse_events.clear()
            return snap, series_copy

    def _compute_timing_locked(self, now_mono: float) -> tuple[float, float, int, bool]:
        if self._session_id is None or self._start_mono is None:
            return 0.0, 0.0, 0, False
        wall_elapsed = max(0.0, now_mono - self._start_mono)
        paused = self._away_started_mono is not None
        active_pause = max(0.0, now_mono - self._away_started_mono) if paused else 0.0
        paused_sec = self._paused_total_sec + active_pause
        elapsed_sec = max(0.0, wall_elapsed - paused_sec)
        remaining_sec = max(0, int(math.ceil(self._duration_sec - elapsed_sec)))
        return elapsed_sec, paused_sec, remaining_sec, paused

    def _build_snapshot_locked(self, now_mono: float) -> SessionSnapshot:
        elapsed_sec, paused_sec, remaining_sec, paused = self._compute_timing_locked(now_mono)
        return SessionSnapshot(
            active=self._session_id is not None,
            session_id=self._session_id,
            started_at=self._started_at,
            duration_min=self._duration_min,
            duration_sec=self._duration_sec,
            elapsed_sec=round(elapsed_sec, 2),
            paused_sec=round(paused_sec, 2),
            remaining_sec=remaining_sec,
            paused=paused,
            mode=self._mode,
            focus_score=self._focus_score,
            event=self._current_event,
            value=self._current_value,
            ear=self._current_ear,
            ts=self._last_ts,
            blink_count=self._blink_count,
            head_down_count=self._head_down_count,
            away_count=self._away_count,
            threshold_ear=self._threshold_ear,
            camera_status=self._camera_status,
            algorithm_name=self._algorithm_name,
            is_mock=self._is_mock,
        )

    def snapshot(self) -> SessionSnapshot:
        with self._lock:
            return self._build_snapshot_locked(self._clock())

    def get_algorithm_context(self) -> dict[str, Any]:
        """构造传递给 A 线 analyze(frame, state) 的只读字典视图。"""
        with self._lock:
            return {
                "threshold_ear": self._threshold_ear,
                "open_ear": self._open_ear,
                "close_ear": self._close_ear,
                "mode": self._mode,
                "session_active": self._session_id is not None,
                "focus_score": self._focus_score,
            }

    # ------------------------------------------------------------------
    # 模式与诊断信息
    # ------------------------------------------------------------------
    def set_mode(self, mode: str) -> str:
        if mode not in VALID_MODES:
            raise ValueError(f"非法模式: {mode!r}，仅允许 {sorted(VALID_MODES)}")
        with self._lock:
            self._mode = mode
            return self._mode

    def get_mode(self) -> str:
        with self._lock:
            return self._mode

    def set_camera_status(self, status: str) -> None:
        with self._lock:
            self._camera_status = status

    def set_algorithm_info(self, name: str, is_mock: bool) -> None:
        with self._lock:
            self._algorithm_name = name
            self._is_mock = is_mock

    def get_threshold_ear(self) -> float:
        with self._lock:
            return self._threshold_ear

    # ------------------------------------------------------------------
    # 单帧算法结果写入与去重判定
    # ------------------------------------------------------------------
    def apply_analysis_result(
        self,
        *,
        focus_score: int,
        event: str | None,
        ear: float | None,
        value: float,
        ts: str | None = None,
    ) -> dict[str, Any] | None:
        """更新实时检测结果并维护暂停状态机，返回需要写入 DB 的事件（若无需入库则为 None）。"""
        if event is not None and event not in VALID_EVENTS:
            event = None
        clamped_score = max(0, min(100, int(round(focus_score))))
        ts_str = ts or now_iso()

        with self._lock:
            now_mono = self._clock()
            self._focus_score = clamped_score
            self._current_event = event
            self._current_value = float(value) if math.isfinite(value) else 0.0
            self._current_ear = ear
            self._last_ts = ts_str

            # 1) 按当前帧是不是 away 来暂停或继续计时
            if self._session_id is not None:
                if event == "away":
                    if self._away_started_mono is None:
                        self._away_started_mono = now_mono
                else:
                    if self._away_started_mono is not None:
                        self._paused_total_sec += max(0.0, now_mono - self._away_started_mono)
                        self._away_started_mono = None

            # 2) 如果处于校准采样阶段且帧 EAR 有效，收集样本
            if ear is not None:
                self._feed_calibration_locked(ear)

            # 3) 判断这一帧要不要写进数据库（去重）
            db_event: dict[str, Any] | None = None
            if event == "blink":
                self._active_persisted_state = None
                if now_mono - self._last_blink_persist_mono >= self._config.blink_cooldown_sec:
                    self._last_blink_persist_mono = now_mono
                    self._last_blink_sse_mono = now_mono
                    if self._session_id is not None:
                        self._blink_count += 1
                        db_event = {
                            "session_id": self._session_id,
                            "type": "blink",
                            "ts": ts_str,
                            "value": round(self._current_value, 4),
                        }
            elif event in ("away", "head_down"):
                if self._active_persisted_state != event:
                    self._active_persisted_state = event
                    if self._session_id is not None:
                        if event == "away":
                            self._away_count += 1
                        else:
                            self._head_down_count += 1
                        db_event = {
                            "session_id": self._session_id,
                            "type": event,
                            "ts": ts_str,
                            "value": round(self._current_value, 4),
                        }
            else:
                self._active_persisted_state = None

            # 写库事件与 SSE 离散事件同源同序：这里入队，杜绝两路去重各自丢事件
            if db_event is not None and db_event["type"] in ("blink", "head_down"):
                self._enqueue_sse_event_locked(db_event["type"])

            return db_event

    def _enqueue_sse_event_locked(self, event: str) -> None:
        # 连续同类型帧只留一条，避免旧调用方逐帧入队导致重复计数
        if event in ("blink", "head_down") and (
            not self._pending_sse_events or self._pending_sse_events[-1] != event
        ):
            self._pending_sse_events.append(event)

    def enqueue_sse_event(self, event: str) -> None:
        """兼容旧调用方：把一个离散事件排入待发 SSE 队列。"""
        with self._lock:
            self._enqueue_sse_event_locked(event)

    def drain_pending_sse_events(self) -> list[str]:
        """按发生顺序取出并清空本拍待推送的离散事件。"""
        with self._lock:
            events = list(self._pending_sse_events)
            self._pending_sse_events.clear()
            return events

    def record_score_point(self) -> None:
        """按当前已有效专注秒数记录一个评分采样点（供 1Hz 定时任务调用）。"""
        with self._lock:
            if self._session_id is None or self._start_mono is None:
                return
            elapsed_sec, _, _, paused = self._compute_timing_locked(self._clock())
            if paused:
                return
            t_sec = int(elapsed_sec)
            if t_sec <= self._last_score_series_t:
                return
            self._last_score_series_t = t_sec
            self._score_series.append({"t": t_sec, "score": self._focus_score})
            self._score_series_dirty = True

    def pop_dirty_score_series(self) -> tuple[int, list[dict[str, int]]] | None:
        """如果内存中的评分序列有新增点，返回 (session_id, 副本) 并清除脏标记。"""
        with self._lock:
            if self._session_id is None or not self._score_series_dirty:
                return None
            self._score_series_dirty = False
            return self._session_id, list(self._score_series)

    # ------------------------------------------------------------------
    # 个体 EAR 中值校准状态机
    # ------------------------------------------------------------------
    def _is_valid_ear(self, ear: float) -> bool:
        return (
            isinstance(ear, (int, float))
            and not isinstance(ear, bool)
            and math.isfinite(ear)
            and self._config.ear_min_valid < float(ear) < self._config.ear_max_valid
        )

    def start_calibration(self, phase: str, target_frames: int | None = None) -> threading.Event:
        """启动新一轮校准采样并返回完成信号 Event。"""
        if phase not in VALID_CALIBRATION_PHASES:
            raise ValueError(f"非法校准阶段: {phase!r}，仅允许 {sorted(VALID_CALIBRATION_PHASES)}")
        count = target_frames if target_frames is not None else self._config.calibration_frames
        if count <= 0:
            raise ValueError("校准采样帧数必须大于 0")
        with self._lock:
            cal = _CalibrationState(
                active=True,
                done=False,
                phase=phase,
                target_frames=count,
                samples=[],
                completed_event=threading.Event(),
                result_median=None,
            )
            self._calibration = cal
            return cal.completed_event

    def feed_calibration_sample(self, ear: float | None) -> bool:
        """向当前校准任务投喂一帧 EAR；返回本次是否刚好完成校准。"""
        if ear is None:
            return False
        with self._lock:
            return self._feed_calibration_locked(ear)

    def _feed_calibration_locked(self, ear: float) -> bool:
        cal = self._calibration
        # 关键防护：done 置位后立即拒绝继续采样，防止晚到帧覆盖结果
        if not cal.active or cal.done:
            return False
        if not self._is_valid_ear(ear):
            return False
        cal.samples.append(float(ear))
        if len(cal.samples) >= cal.target_frames:
            median_val = float(statistics.median(cal.samples))
            cal.result_median = round(median_val, 4)
            cal.done = True
            cal.active = False
            if cal.phase == "open":
                self._open_ear = cal.result_median
            elif cal.phase == "close":
                self._close_ear = cal.result_median
            # 两个阶段都采完时检查一下差值：差得太近说明可能忘了闭眼，先保留原阈值
            if self._open_ear is not None and self._close_ear is not None:
                if self._open_ear - self._close_ear < 0.02:
                    logger.warning(
                        "校准结果不太对（睁眼 %.4f 与闭眼 %.4f 太接近），保留当前阈值 %.4f",
                        self._open_ear,
                        self._close_ear,
                        self._threshold_ear,
                    )
                else:
                    self._threshold_ear = round((self._open_ear + self._close_ear) / 2.0, 4)
            else:
                open_ref = self._open_ear if self._open_ear is not None else self._config.default_open_ear
                close_ref = self._close_ear if self._close_ear is not None else self._config.default_close_ear
                if open_ref > close_ref:
                    self._threshold_ear = round((open_ref + close_ref) / 2.0, 4)
            cal.completed_event.set()
            return True
        return False

    def restore_calibration(
        self,
        *,
        open_ear: float | None,
        close_ear: float | None,
        threshold_ear: float,
    ) -> bool:
        """启动时恢复上次保存的校准阈值。"""
        if not self._is_valid_ear(threshold_ear):
            return False
        with self._lock:
            self._open_ear = round(float(open_ear), 4) if (open_ear is not None and self._is_valid_ear(open_ear)) else None
            self._close_ear = round(float(close_ear), 4) if (close_ear is not None and self._is_valid_ear(close_ear)) else None
            self._threshold_ear = round(float(threshold_ear), 4)
            return True

    def finish_calibration_result(self) -> dict[str, Any]:
        """读取最新校准结果并确保中止未完成的任务。"""
        with self._lock:
            cal = self._calibration
            cal.active = False
            return {
                "phase": cal.phase,
                "done": cal.done,
                "collected": len(cal.samples),
                "target": cal.target_frames,
                "median_ear": cal.result_median,
                "open_ear": self._open_ear,
                "close_ear": self._close_ear,
                "threshold_ear": self._threshold_ear,
            }

    def cancel_calibration(self) -> None:
        with self._lock:
            self._calibration.active = False
            self._calibration.completed_event.set()

    def get_calibration_progress(self) -> dict[str, Any] | None:
        """若当前正在校准采样，返回阶段与采集进度；否则返回 None。"""
        with self._lock:
            cal = self._calibration
            if not cal.active or cal.done:
                return None
            return {
                "phase": cal.phase,
                "collected": len(cal.samples),
                "target": cal.target_frames,
            }
