"""A 线算法单元测试：不依赖摄像头，可重复运行。

运行：python -m unittest tests/test_algorithm.py -v
"""

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from algorithm.detector import (
    _ear,
    _pose_visibility,
    build_camera_matrix,
    calibrate_threshold_from_samples,
    LEFT_EYE,
    RIGHT_EYE,
    FrameDetector,
)
from algorithm.focus_score import FocusScorer


class FakeLM:
    def __init__(self, x, y, z=0.0, visibility=None):
        self.x, self.y, self.z = x, y, z
        if visibility is not None:
            self.visibility = visibility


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


class FakeLandmarker:
    """假 MediaPipe landmarker，喂给 FrameDetector 跑完整 process 流程。"""

    def __init__(self, landmarks=None, pose_landmarks=None):
        self._landmarks = landmarks
        self._pose_landmarks = pose_landmarks

    def detect(self, image):
        class Res:
            pass

        res = Res()
        res.face_landmarks = [self._landmarks] if self._landmarks is not None else []
        # 默认 [object()] 没有 visibility 字段，走降级分支（有点即算在座）
        res.pose_landmarks = self._pose_landmarks if self._pose_landmarks is not None else [object()]
        return res


class TestFrameDetectorProcess(unittest.TestCase):
    """回归测试：process()/calibrate_ear() 必须调用模块级 _ear，不能用 self._ear。

    这个 bug 曾导致真实运行时每帧抛 AttributeError、分数恒为 100，
    而只测 _ear 函数的单元测试抓不到。
    """

    def test_process_with_face_computes_ear(self):
        det = FrameDetector(
            FakeLandmarker(make_eye_landmarks(0.04)),
            FakeLandmarker(),
            reading_mode=False,
            threshold_ear=config.EAR_THRESHOLD,
        )
        # 用假 BGR 帧；_to_image 走 cv2.cvtColor，需要真实 ndarray
        import numpy as np

        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        result = det.process(frame)
        self.assertIsNotNone(result["ear"], "process 应算出 EAR，而不是抛 self._ear 异常")
        self.assertGreater(result["ear"], 0)

    def test_calibrate_ear_uses_module_level_fn(self):
        det = FrameDetector(
            FakeLandmarker(make_eye_landmarks(0.04)),
            FakeLandmarker(),
            reading_mode=False,
            threshold_ear=config.EAR_THRESHOLD,
        )
        import numpy as np

        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        ear = det.calibrate_ear("open", frame)
        self.assertIsNotNone(ear, "calibrate_ear 应返回 EAR，而不是抛 self._ear 异常")
        self.assertGreater(ear, 0)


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


class FakeClock:
    """可推进的单调时钟：替代 time.monotonic，让"秒"判定可确定性测试。"""

    def __init__(self, start=0.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class TestTimeBasedJudgement(unittest.TestCase):
    """P0-1 / P0-2：持续判定必须按真实秒数，不能按帧数写死。"""

    def setUp(self):
        import numpy as np

        self.frame = np.zeros((10, 10, 3), dtype=np.uint8)
        self.open_lm = make_eye_landmarks(0.04)

    def _tick(self, det, clock, seconds, fps=15):
        events = []
        for _ in range(max(1, int(round(seconds * fps)))):
            clock.advance(1.0 / fps)
            events.append(det.process(self.frame)["event"])
        return events

    def test_head_down_needs_full_two_seconds(self):
        clock = FakeClock()
        det = FrameDetector(FakeLandmarker(self.open_lm), FakeLandmarker(), clock=clock)
        with patch("algorithm.detector._head_pitch", return_value=30.0):
            first = self._tick(det, clock, 1.0)   # 15 帧 = 1 秒，旧代码 20 帧就会误触发
            self.assertNotIn("head_down", first)
            second = self._tick(det, clock, 1.2)  # 累计 2.2 秒
            self.assertIn("head_down", second)

    def test_head_down_resets_when_looking_up(self):
        clock = FakeClock()
        det = FrameDetector(FakeLandmarker(self.open_lm), FakeLandmarker(), clock=clock)
        with patch("algorithm.detector._head_pitch", return_value=30.0):
            self._tick(det, clock, 1.5)
        with patch("algorithm.detector._head_pitch", return_value=0.0):
            self._tick(det, clock, 0.5)
        with patch("algorithm.detector._head_pitch", return_value=30.0):
            again = self._tick(det, clock, 1.0)
            self.assertNotIn("head_down", again, "抬头后必须重新计时")

    def test_low_visibility_away_only_after_duration(self):
        clock = FakeClock()
        low = [FakeLM(0.5, 0.5, visibility=0.1) for _ in range(25)]
        det = FrameDetector(
            FakeLandmarker(self.open_lm), FakeLandmarker(pose_landmarks=low), clock=clock
        )
        self.assertNotIn("away", self._tick(det, clock, 1.0))
        self.assertIn("away", self._tick(det, clock, 0.8))  # 累计 1.8 秒 > 1.5 秒

    def test_high_visibility_never_away(self):
        clock = FakeClock()
        high = [FakeLM(0.5, 0.5, visibility=0.95) for _ in range(25)]
        det = FrameDetector(
            FakeLandmarker(self.open_lm), FakeLandmarker(pose_landmarks=high), clock=clock
        )
        self.assertNotIn("away", self._tick(det, clock, 4.0))

    def test_pose_visibility_ignores_hidden_hands(self):
        body = [FakeLM(0.5, 0.5, visibility=0.0) for _ in range(25)]
        for i in (11, 12, 23, 24):
            body[i] = FakeLM(0.5, 0.5, visibility=0.9)
        self.assertAlmostEqual(_pose_visibility(body), 0.9)


class TestBlinkDebounce(unittest.TestCase):
    """P1-3：中值平滑 + 冷却，抖动不重复计数，快速眨眼仍能数到。"""

    def setUp(self):
        import numpy as np

        self.frame = np.zeros((10, 10, 3), dtype=np.uint8)
        self.clock = FakeClock()
        self.open_lm = make_eye_landmarks(0.04)
        self.closed_lm = make_eye_landmarks(0.005)
        self.face = FakeLandmarker(self.open_lm)
        self.det = FrameDetector(self.face, FakeLandmarker(), clock=self.clock)

    def _feed(self, landmarks, frames):
        self.face._landmarks = landmarks
        events = []
        for _ in range(frames):
            self.clock.advance(1.0 / 15)
            events.append(self.det.process(self.frame)["event"])
        return events

    def _blink_once(self):
        self._feed(self.open_lm, 2)
        self._feed(self.closed_lm, 1)
        return self._feed(self.open_lm, 1)[0]

    def test_jitter_blink_is_counted_once(self):
        self.assertEqual(self._blink_once(), "blink")
        self.assertIsNone(self._blink_once(), "冷却期内的第二次抖动不该再记一次")

    def test_real_blink_after_cooldown_is_counted(self):
        self.assertEqual(self._blink_once(), "blink")
        self.clock.advance(config.EAR_BLINK_COOLDOWN_SEC + 0.05)
        self.assertEqual(self._blink_once(), "blink")

    def test_reported_ear_is_median_smoothed(self):
        self._feed(self.open_lm, 2)
        self.face._landmarks = self.closed_lm
        self.clock.advance(1.0 / 15)
        result = self.det.process(self.frame)
        raw_closed = (_ear(self.closed_lm, LEFT_EYE) + _ear(self.closed_lm, RIGHT_EYE)) / 2.0
        # 窗口 [open, open, closed] 取中值应高于原始闭眼值：孤立尖峰被抹掉
        self.assertGreater(result["ear"], raw_closed)


class TestEar3DAndCalibration(unittest.TestCase):
    """P1-4 / P2-5 / P2-6。"""

    def test_z_coordinate_changes_ear(self):
        lm = [FakeLM(0.5, 0.5) for _ in range(468)]
        lm[33] = FakeLM(0.30, 0.50, 0.0)
        lm[133] = FakeLM(0.45, 0.50, 0.1)   # 只把眼宽这一条边拉上 z 分量
        for idx in (160, 158, 144, 153):
            y = 0.46 if idx in (160, 158) else 0.54
            lm[idx] = FakeLM(0.35 if idx in (160, 144) else 0.40, y)
        with patch.object(config, "EAR_USE_3D", False):
            ear_2d = _ear(lm, LEFT_EYE)
        with patch.object(config, "EAR_USE_3D", True):
            ear_3d = _ear(lm, LEFT_EYE)
        self.assertLess(ear_3d, ear_2d, "z 计入距离后分母变大，EAR 应下降")

    def test_calibration_ignores_extreme_frames(self):
        opens = [0.35] * config.CALIBRATE_FRAMES
        closes = [0.08] * (config.CALIBRATE_FRAMES - 3) + [0.40] * 3
        threshold = calibrate_threshold_from_samples(opens, closes)
        mean_based = (sum(opens) / len(opens) + sum(closes) / len(closes)) / 2.0
        self.assertIsNotNone(threshold)
        self.assertLess(threshold, mean_based, "均值被没闭紧的帧抬高，四分位应更贴近真实分界")
        self.assertAlmostEqual(threshold, (0.35 + 0.08) / 2.0, places=6)

    def test_camera_matrix_cached_per_resolution(self):
        import numpy as np

        det = FrameDetector(
            FakeLandmarker(make_eye_landmarks(0.04)), FakeLandmarker(), clock=FakeClock()
        )
        with patch("algorithm.detector.build_camera_matrix", wraps=build_camera_matrix) as spy:
            det.process(np.zeros((10, 10, 3), dtype=np.uint8))
            det.process(np.zeros((10, 10, 3), dtype=np.uint8))
            det.process(np.zeros((20, 20, 3), dtype=np.uint8))
            self.assertEqual(spy.call_count, 2, "同分辨率只建一次，换分辨率才重建")

    def test_detector_finish_calibration_keeps_both_phases(self):
        """回归：样本缓冲必须容得下 open+close 各 30 帧，旧 maxlen=30 会挤掉全部 open。"""
        import numpy as np

        det = FrameDetector(FakeLandmarker(make_eye_landmarks(0.04)), FakeLandmarker())
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        for _ in range(config.CALIBRATE_FRAMES):
            det.calibrate_ear("open", frame)
        det.face_det._landmarks = make_eye_landmarks(0.005)
        for _ in range(config.CALIBRATE_FRAMES):
            det.calibrate_ear("close", frame)
        self.assertIsNotNone(det.finish_calibration())


if __name__ == "__main__":
    unittest.main(verbosity=2)
