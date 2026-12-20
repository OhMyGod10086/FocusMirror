"""A 线：专注度评分与滑动窗口统计。

评分口径（对齐文档与实验报告）：
- 离座扣大头（-15）、低头轻扣（-3）、眨眼异常轻扣（-2）
- 阅读模式下低头不扣分
- 分数是"基于可见姿态的参考指标"，不是客观真理
"""

from collections import deque
from datetime import datetime, timezone

import config


def iso_now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class FocusScorer:
    """维护 10 秒滑动窗口，按事件累计扣分，输出 0~100 分。"""

    def __init__(self, window_sec=None):
        self.window = window_sec or config.SCORE_WINDOW_SEC
        self._events = deque()  # (timestamp, event)

    def add_event(self, event, ts=None):
        if event is None:
            return
        self._events.append((ts or datetime.now().timestamp(), event))
        self._prune()

    def _prune(self):
        now = datetime.now().timestamp()
        while self._events and now - self._events[0][0] > self.window:
            self._events.popleft()

    def score(self, reading_mode=False):
        """返回当前窗口内的分数（0~100）和事件计数。"""
        self._prune()
        away = sum(1 for _, e in self._events if e == "away")
        head_down = sum(1 for _, e in self._events if e == "head_down")
        blink = sum(1 for _, e in self._events if e == "blink")

        penalty = away * config.PENALTY_AWAY
        if not reading_mode:
            penalty += head_down * config.PENALTY_HEAD_DOWN
        # 眨眼频率异常：仅在窗口内确有数据、且眨眼过多时轻扣一次。
        # 注意：blink==0 不扣分——会话刚开始、或用户正处于离座状态时，
        # 没有眨眼是正常的，不能误判为异常（D 线测试发现并修正）。
        if blink > 8:
            penalty += config.PENALTY_BLINK_ABNORMAL

        value = max(0.0, min(100.0, config.SCORE_BASE - penalty))
        return {
            "focus_score": round(value),
            "away_count": away,
            "head_down_count": head_down,
            "blink_count": blink,
        }
