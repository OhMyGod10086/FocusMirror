"""A 线算法单元测试：不依赖摄像头，可重复运行。

运行：python -m unittest tests/test_algorithm.py -v
"""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from algorithm.detector import _ear, LEFT_EYE
from algorithm.focus_score import FocusScorer


class FakeLM:
    def __init__(self, x, y):
        self.x, self.y = x, y


def make_eye_landmarks(spread):
    """造一组眼部关键点，spread 越大 EAR 越大（睁眼）。"""
    lm = [FakeLM(0.5, 0.5) for _ in range(468)]
    lm[33] = FakeLM(0.30, 0.50)
    lm[133] = FakeLM(0.45, 0.50)
    lm[160] = FakeLM(0.35, 0.50 - spread)
    lm[158] = FakeLM(0.40, 0.50 - spread)
    lm[144] = FakeLM(0.35, 0.50 + spread)
    lm[153] = FakeLM(0.40, 0.50 + spread)
    return lm


class TestEar(unittest.TestCase):
    def test_open_ear_greater_than_close(self):
        open_ear = _ear(make_eye_landmarks(0.04), LEFT_EYE)
        close_ear = _ear(make_eye_landmarks(0.005), LEFT_EYE)
        self.assertGreater(open_ear, close_ear)

    def test_threshold_sits_between(self):
        open_ear = _ear(make_eye_landmarks(0.04), LEFT_EYE)
        close_ear = _ear(make_eye_landmarks(0.005), LEFT_EYE)
        self.assertLess(config.EAR_THRESHOLD, open_ear)
        self.assertGreater(config.EAR_THRESHOLD, close_ear)

    def test_zero_denominator_safe(self):
        lm = [FakeLM(0.5, 0.5) for _ in range(468)]
        self.assertEqual(_ear(lm, LEFT_EYE), 0.0)


class TestFocusScorer(unittest.TestCase):
    def test_no_events_full_score(self):
        s = FocusScorer()
        self.assertEqual(s.score()["focus_score"], 100)

    def test_away_penalty_is_main(self):
        s = FocusScorer()
        now = time.time()
        s.add_event("away", now)
        s.add_event("head_down", now)
        normal = s.score(reading_mode=False)["focus_score"]
        reading = s.score(reading_mode=True)["focus_score"]
        # 阅读模式下低头不扣分，分数应更高
        self.assertGreater(reading, normal)
        # 离座扣 15 + 低头扣 3 = 82
        self.assertEqual(normal, 100 - 15 - 3)

    def test_score_clamped_to_zero(self):
        s = FocusScorer()
        now = time.time()
        for _ in range(10):
            s.add_event("away", now)
        self.assertGreaterEqual(s.score()["focus_score"], 0)

    def test_event_values_limited(self):
        """event 只接受四种合法值，None 直接忽略。"""
        s = FocusScorer()
        s.add_event(None)
        self.assertEqual(len(s._events), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
