"""A 线算法没接上时用的模拟算法（方便本地调试）。

行为说明：
- 专注分在 80–96 区间内平滑波动，模拟真实专注会话；
- 默认每约 8 秒触发一次模拟眨眼（ear 降至约 0.13，触发 blink 事件）；
- 平时返回正常睁眼 EAR（约 0.30–0.33），便于本地验证 /api/calibrate 与 /demo 联动；
- 不用装额外视觉库就能直接跑。
"""

from __future__ import annotations

import math
import time
from typing import Any


class MockAnalyzer:
    """带 analyze(frame, state) 方法的模拟分析器。"""

    name = "MockAnalyzer (模拟算法)"
    is_mock = True

    def __init__(self, blink_interval_sec: float = 8.0, blink_duration_sec: float = 0.28) -> None:
        self._blink_interval = max(1.0, float(blink_interval_sec))
        self._blink_duration = max(0.05, float(blink_duration_sec))
        self._started_at = time.monotonic()
        self._last_blink_bucket = -1

    def analyze(self, frame: Any = None, state: dict[str, Any] | None = None) -> dict[str, Any]:
        del frame  # Mock 不读取像素内容
        elapsed = time.monotonic() - self._started_at
        threshold_ear = 0.21
        if isinstance(state, dict) and isinstance(state.get("threshold_ear"), (int, float)):
            threshold_ear = float(state["threshold_ear"])

        # 平滑波动的专注分（82–95 之间起伏）
        wave = math.sin(elapsed / 9.0) * 4.5 + math.cos(elapsed / 23.0) * 2.5
        focus_score = max(72, min(98, int(round(88 + wave))))

        # 定时模拟眨眼（刚开始眨眼那一帧返回 blink，其余帧返回 None）
        bucket = int(elapsed // self._blink_interval)
        phase_in_bucket = elapsed - bucket * self._blink_interval

        if bucket > 0 and phase_in_bucket < self._blink_duration:
            # 眨眼期间 EAR 低于阈值
            ear = round(min(0.13, max(0.08, threshold_ear - 0.08)), 4)
            is_edge = bucket != self._last_blink_bucket
            if is_edge:
                self._last_blink_bucket = bucket
                event = "blink"
                focus_score = max(0, focus_score - 1)
            else:
                event = None
            return {
                "focus_score": focus_score,
                "event": event,
                "ear": ear,
                "value": ear,
            }

        # 正常睁眼阶段 EAR 轻微自然抖动
        ear = round(0.31 + math.sin(elapsed * 2.3) * 0.015, 4)
        return {
            "focus_score": focus_score,
            "event": None,
            "ear": ear,
            "value": ear,
        }
