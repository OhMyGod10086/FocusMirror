"""A 线算法单元测试：不依赖摄像头，可重复运行。

运行：python -m unittest tests/test_algorithm.py -v
"""

import math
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

    def _tick_pose(self, det, clock, ratio, seconds, fps=15):
        """按给定姿态 ratio 连续喂帧（低头判据已改为只认姿态通道）。"""
        det.pose_det._pose_landmarks = make_pose_landmarks(ratio)
        events = []
        for _ in range(max(1, int(round(seconds * fps)))):
            clock.advance(1.0 / fps)
            events.append(det.process(self.frame)["event"])
        return events

    def test_head_down_relative_to_baseline_needs_full_two_seconds(self):
        """低头 = 姿态 ratio 相对个人基线升高且过绝对下限，且要满 2 秒。"""
        clock = FakeClock()
        det = FrameDetector(FakeLandmarker(self.open_lm), FakeLandmarker(), clock=clock)
        # 前 30 帧正常坐姿：ratio=0.35，建立基线
        warmup = self._tick_pose(det, clock, 0.35, config.PITCH_BASELINE_FRAMES / 15.0)
        self.assertNotIn("head_down", warmup, "基线采样期不该触发")
        # 低头：ratio 升到 0.80（相对基线 +0.45，且 >绝对下限 0.58）
        first = self._tick_pose(det, clock, 0.80, 1.0)
        self.assertNotIn("head_down", first, "低头不满 2 秒不触发")
        second = self._tick_pose(det, clock, 0.80, 2.2)
        self.assertIn("head_down", second)

    def test_big_pitch_swing_with_normal_pose_is_not_head_down(self):
        """核心回归：pitch 大幅波动（实测正常坐姿 -21~-46°）但姿态正常，绝不触发低头。

        用户实测一会话误记 43 次，那 43 条 value 全是 -21~-46° 的 pitch，
        根因就是旧逻辑让无守门的 pitch 通道独立触发。现在 pitch 只显示不判低头。
        """
        clock = FakeClock()
        det = FrameDetector(FakeLandmarker(self.open_lm), FakeLandmarker(), clock=clock)
        self._tick_pose(det, clock, 0.35, config.PITCH_BASELINE_FRAMES / 15.0)  # 建基线
        for fake_pitch in (-21.0, -46.0, -33.0, -40.0):
            with patch("algorithm.detector._head_pitch", return_value=fake_pitch):
                events = self._tick_pose(det, clock, 0.35, 1.2)  # 姿态始终正常
                self.assertNotIn("head_down", events,
                                 f"pitch={fake_pitch} 大幅波动但姿态正常，不该触发低头")

    def test_head_down_resets_when_looking_up(self):
        clock = FakeClock()
        det = FrameDetector(FakeLandmarker(self.open_lm), FakeLandmarker(), clock=clock)
        self._tick_pose(det, clock, 0.35, config.PITCH_BASELINE_FRAMES / 15.0)  # 建基线
        self._tick_pose(det, clock, 0.80, 1.5)  # 低头 1.5 秒，未触发
        self._tick_pose(det, clock, 0.35, 0.5)  # 抬头，计时清零
        again = self._tick_pose(det, clock, 0.80, 1.0)
        self.assertNotIn("head_down", again, "抬头后必须重新计时满 2 秒")

    def test_low_visibility_away_only_after_duration(self):
        """真离座场景：脸跟丢 + 躯干几乎不可见，持续 3 秒才判离座。"""
        clock = FakeClock()
        low = [FakeLM(0.5, 0.5, visibility=0.1) for _ in range(25)]
        det = FrameDetector(
            FakeLandmarker(), FakeLandmarker(pose_landmarks=low), clock=clock
        )
        self.assertNotIn("away", self._tick(det, clock, 2.0), "2 秒不够，不给短暂遮挡记离座")
        self.assertIn("away", self._tick(det, clock, 1.2))  # 累计 3.2 秒 > 3.0 秒

    def test_face_present_with_low_pose_visibility_is_not_away(self):
        """回归：脸可见时躯干可见度再低也不算离座。

        真实误报场景：用户坐在摄像头前（脸稳定可见、blink 正常记录），
        但身体前倾/手挡使姿态躯干 visibility 掉到 0.1，旧版每秒记一次离座。
        """
        clock = FakeClock()
        low = [FakeLM(0.5, 0.5, visibility=0.1) for _ in range(25)]
        det = FrameDetector(
            FakeLandmarker(self.open_lm), FakeLandmarker(pose_landmarks=low), clock=clock
        )
        self.assertNotIn("away", self._tick(det, clock, 4.0), "脸可见一律算在座")

    def test_hand_cover_face_with_visible_torso_is_not_away(self):
        """回归：遮眼/低头时脸跟丢但躯干仍在画面(0.35)，不算离座。"""
        clock = FakeClock()
        mid = [FakeLM(0.5, 0.5, visibility=0.35) for _ in range(25)]
        det = FrameDetector(
            FakeLandmarker(), FakeLandmarker(pose_landmarks=mid), clock=clock
        )
        self.assertNotIn("away", self._tick(det, clock, 5.0), "躯干可见度 0.35 说明人还在座")

    def test_brief_hand_cover_under_three_sec_is_not_away(self):
        """回归：短暂遮眼 2 秒后恢复，绝不能记离座（实测曾记 2 次）。"""
        clock = FakeClock()
        mk = lambda v: [FakeLM(0.5, 0.5, visibility=v) for _ in range(25)]
        pose = FakeLandmarker(pose_landmarks=mk(0.1))
        det = FrameDetector(FakeLandmarker(), pose, clock=clock)
        self.assertNotIn("away", self._tick(det, clock, 2.0), "2 秒遮挡不算离座")
        pose._pose_landmarks = mk(0.9)
        self.assertNotIn("away", self._tick(det, clock, 4.0), "恢复后仍不该补记离座")

    def test_away_hysteresis_no_repeat_on_jitter(self):
        """回归：一次离座期间可见度在阈值附近抖动，不反复进出重复计数。"""
        clock = FakeClock()
        mk = lambda v: [FakeLM(0.5, 0.5, visibility=v) for _ in range(25)]
        pose = FakeLandmarker(pose_landmarks=mk(0.1))
        det = FrameDetector(FakeLandmarker(), pose, clock=clock)
        self.assertIn("away", self._tick(det, clock, 3.2), "几乎不可见 3.2 秒应进入离座")
        pose._pose_landmarks = mk(0.30)  # 抖动进滞后带 0.20~0.40
        self.assertIn("away", self._tick(det, clock, 0.5), "滞后带内应保持离座")
        pose._pose_landmarks = mk(0.95)  # 真回座
        self.assertNotIn("away", self._tick(det, clock, 0.2), "可见度恢复应回座")
        pose._pose_landmarks = mk(0.1)   # 再次离座需重新计时
        self.assertNotIn("away", self._tick(det, clock, 2.0), "回座后再离座需重新计满 3 秒")
        self.assertIn("away", self._tick(det, clock, 1.2))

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

    def test_face_3d_y_axis_matches_image_coordinates(self):
        """回归：下巴 y 必须为正（图像 y 向下），否则 solvePnP 解出翻面姿态、低头永远不触发。

        原版下巴 y=-63.6 导致 pitch=-149°，是这个 bug 的根因。
        """
        from algorithm.detector import FACE_3D_POINTS

        points = {idx: (x, y, z) for idx, x, y, z in FACE_3D_POINTS}
        chin_y = points[152][1]
        nose_y = points[1][1]
        self.assertGreater(chin_y, nose_y, "下巴在鼻尖下方，3D y 必须更大（与图像同向）")
        # 眼睛在鼻尖上方，y 应为负
        self.assertLess(points[33][1], nose_y)

    def test_synthetic_head_down_angle_is_recovered(self):
        """用已知角度的 3D 旋转投影再反解，验证 pitch 公式与参考点自洽。"""
        import cv2
        import numpy as np

        from algorithm.detector import FACE_3D_POINTS, build_camera_matrix

        cm, _ = build_camera_matrix(640, 480)
        fx, cx, cy = cm[0][0], cm[0][2], cm[1][2]
        pts3 = np.array([[x, y, z] for _, x, y, z in FACE_3D_POINTS], dtype=np.float64)
        angle = 25.0
        a = math.radians(angle)
        Rx = np.array([[1, 0, 0], [0, math.cos(a), -math.sin(a)], [0, math.sin(a), math.cos(a)]])
        rot = (Rx @ pts3.T).T
        z = rot[:, 2] + 400
        p2 = np.column_stack([fx * rot[:, 0] / z + cx, fx * rot[:, 1] / z + cy])
        ok, rv, _ = cv2.solvePnP(pts3, p2, cm, np.zeros((4, 1), dtype=np.float64))
        self.assertTrue(ok)
        R, _ = cv2.Rodrigues(rv)
        recovered = math.degrees(math.atan2(R[2][1], R[2][2]))
        self.assertAlmostEqual(recovered, angle, delta=2.0, msg="低头角应能被 pitch 公式准确还原")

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


def make_pose_landmarks(nose_drop_ratio, ear_span=0.15, shoulder_span=0.15):
    """造姿态关键点：同时驱动「旧 ratio_ear」与「新 nssh」两套低头几何量。

    - 旧 ratio_ear = (鼻尖y - 双耳中点y) / 耳距 = nose_drop_ratio（兼容既有断言）
    - 新 nssh     = (鼻尖y - 肩中点y) / 肩宽 = nose_drop_ratio - 0.85

    标定实测正常坐姿 nssh≈−0.50（对应 ratio 0.35）、明显低头≈−0.07（对应 0.80）、
    短时浅低头≈−0.27（对应 0.55），此线性映射与标定数据吻合；两套量纲下
    「基线 + 0.22」的门槛等价，既有测试的相对大小关系全部保持不变。
    调小 ear_span 模拟侧头/转身的耳距虚高；调小 shoulder_span 测肩宽可靠性守门。
    """
    body = [FakeLM(0.5, 0.5, visibility=1.0) for _ in range(25)]
    ear_mid_y = 0.5
    shoulder_mid_y = ear_mid_y + 0.85 * shoulder_span
    body[7] = FakeLM(0.5 - ear_span / 2, ear_mid_y, visibility=1.0)    # 左耳
    body[8] = FakeLM(0.5 + ear_span / 2, ear_mid_y, visibility=1.0)    # 右耳
    body[11] = FakeLM(0.5 - shoulder_span / 2, shoulder_mid_y, visibility=1.0)  # 左肩
    body[12] = FakeLM(0.5 + shoulder_span / 2, shoulder_mid_y, visibility=1.0)  # 右肩
    body[0] = FakeLM(0.5, ear_mid_y + ear_span * nose_drop_ratio, visibility=1.0)  # 鼻
    return body


class TestHeadDownPoseFallback(unittest.TestCase):
    """回归：低头时脸朝下会跟丢，姿态通道必须能独立触发低头。

    这是用户实测 bug：低头画面显示 Status:normal / EAR:--，低头事件从不触发。
    根因是低头判定完全写在 face 分支里，脸一丢 pitch=None 就跳过。
    """

    def setUp(self):
        import numpy as np

        self.frame = np.zeros((10, 10, 3), dtype=np.uint8)
        self.clock = FakeClock()

    def _tick(self, det, pose, seconds, fps=15):
        det.pose_det._pose_landmarks = pose
        events = []
        for _ in range(max(1, int(round(seconds * fps)))):
            self.clock.advance(1.0 / fps)
            events.append(det.process(self.frame)["event"])
        return events

    def test_head_down_without_face_via_pose(self):
        """脸全程跟丢（face=None），仅靠姿态关键点也能判出低头。"""
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        # 正常坐姿 ratio≈0.35，采满基线
        self._tick(det, make_pose_landmarks(0.35), config.PITCH_BASELINE_FRAMES / 15.0)
        # 低头 ratio≈0.80（相对基线 +0.45 > 阈值 0.18）
        with patch("algorithm.detector._head_pitch", return_value=None):
            first = self._tick(det, make_pose_landmarks(0.80), 1.0)
            self.assertNotIn("head_down", first, "低头不满 2 秒不触发")
            second = self._tick(det, make_pose_landmarks(0.80), 2.2)
            self.assertIn("head_down", second, "脸丢了也必须靠姿态通道触发低头")

    def test_normal_posture_no_false_head_down(self):
        """正常坐姿（ratio 稳定在基线附近）不该误判低头。"""
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        events = self._tick(det, make_pose_landmarks(0.35), 4.0)
        self.assertNotIn("head_down", events)

    def test_head_down_resets_when_sitting_up_without_face(self):
        """脸跟丢时，坐直后低头计时同样要清零。"""
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        self._tick(det, make_pose_landmarks(0.35), config.PITCH_BASELINE_FRAMES / 15.0)
        self._tick(det, make_pose_landmarks(0.80), 1.5)   # 低头未触发
        self._tick(det, make_pose_landmarks(0.35), 0.5)   # 坐直，清零
        again = self._tick(det, make_pose_landmarks(0.80), 1.0)
        self.assertNotIn("head_down", again, "坐直后须重新计时满 2 秒")

    def test_one_head_down_with_jitterfires_only_once(self):
        """核心回归：一次低头即使 ratio 在滞后带抖动，也只能上报一次。

        用户实测低头一次却记 3 次（23:11:07/11/11/11:17）——ratio 在阈值
        附近抖动，event 在 head_down/None 间跳变，下游去重被 None 重置。
        修法：进入 基线+0.20 / 退出 基线+0.14 的滞后带 + 同一次低头只上报一次。
        """
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        self._tick(det, make_pose_landmarks(0.35), config.PITCH_BASELINE_FRAMES / 15.0)  # 建基线
        # 低头 3.2 秒 → 应触发且只触发一次（1 秒中值平滑约 0.5s 延迟 + 1 秒确认 + 2 秒上报）
        down1 = self._tick(det, make_pose_landmarks(0.80), 3.2)
        self.assertEqual(down1.count("head_down"), 1, "一次低头应只上报一次")
        # 保持低头，ratio 在滞后带 0.55 抖动 3 秒（未真正抬头）→ 不能再报
        jitter = self._tick(det, make_pose_landmarks(0.55), 3.0)
        self.assertNotIn("head_down", jitter, "抖动未真正抬头，不该重复上报")
        # 继续低头回到 0.80 → 仍不能报
        still_down = self._tick(det, make_pose_landmarks(0.80), 2.0)
        self.assertNotIn("head_down", still_down, "同一次低头期间始终只报一次")
        # 真正抬头（0.35 < 退出下限）→ 解锁
        self._tick(det, make_pose_landmarks(0.35), 0.5)
        # 再次低头 → 应能重新上报一次
        down2 = self._tick(det, make_pose_landmarks(0.80), 3.2)
        self.assertEqual(down2.count("head_down"), 1, "抬头后再次低头应重新上报一次")

    def test_pose_ratio_helper(self):
        from algorithm.detector import _pose_head_drop_ratio

        self.assertAlmostEqual(_pose_head_drop_ratio(make_pose_landmarks(0.35)), 0.35, places=3)
        self.assertAlmostEqual(_pose_head_drop_ratio(make_pose_landmarks(0.80)), 0.80, places=3)
        self.assertIsNone(_pose_head_drop_ratio([]), "关键点不足应返回 None")


class TestHeadDownFalsePositive(unittest.TestCase):
    """回归：正常坐姿不能被误判为低头（用户实测一会话误记 43 次）。

    根因两个：
    1) 基线采一次就锁死，换坐姿/换时间点后失配；
    2) 只看相对基线，没有绝对下限，正常波动也能超阈。

    修法：基线滚动自适应 + 相对个人基线门槛（baseline + HEAD_DROP_BASELINE_OFFSET）
    + 耳距可靠性下限 + 连续超门槛确认，挡住正常坐姿上沿与关键点尖峰。
    """

    def setUp(self):
        import numpy as np

        self.frame = np.zeros((10, 10, 3), dtype=np.uint8)
        self.clock = FakeClock()

    def _tick(self, det, pose, seconds, fps=15):
        det.pose_det._pose_landmarks = pose
        events = []
        for _ in range(max(1, int(round(seconds * fps)))):
            self.clock.advance(1.0 / fps)
            events.append(det.process(self.frame)["event"])
        return events

    def test_normal_ratio_wobble_no_false_positive(self):
        """基线采自 0.35，之后在真实测得的 0.41~0.47 间波动，不该误判低头。"""
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        self._tick(det, make_pose_landmarks(0.35), config.PITCH_BASELINE_FRAMES / 15.0)
        events = []
        for ratio in (0.41, 0.47, 0.42, 0.46, 0.45, 0.44):
            events += self._tick(det, make_pose_landmarks(ratio), 0.5)
        self.assertNotIn("head_down", events, "正常坐姿波动不能被误判低头")

    def test_baseline_drift_adapts(self):
        """基线锁定在 0.35 后，坐姿长期变为 0.45，基线应自适应跟上而非持续误判。"""
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        self._tick(det, make_pose_landmarks(0.35), config.PITCH_BASELINE_FRAMES / 15.0)
        old_baseline = det._head_drop_baseline
        # 长期保持 0.45（正常坐姿，低于绝对下限），基线应滚动跟上
        self._tick(det, make_pose_landmarks(0.45), 8.0)
        self.assertGreater(det._head_drop_baseline, old_baseline, "基线应随正常坐姿上移")
        events = self._tick(det, make_pose_landmarks(0.45), 3.0)
        self.assertNotIn("head_down", events, "基线跟上后不该再误判")

    def test_adaptive_floor_blocks_false_positive(self):
        """门槛随个人基线走：正常波动（< baseline+0.22）不误判，真低头能触发。"""
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        # 手工置个人基线为 nssh=-0.50（对应标定正常坐姿 ratio 0.35）
        det._head_drop_baseline = -0.50
        det._head_drop_samples.extend([-0.50] * config.PITCH_BASELINE_FRAMES)
        # nssh=-0.50 相对基线 +0 < +0.22，仍是正常波动
        events = self._tick(det, make_pose_landmarks(0.35), 3.0)
        self.assertNotIn("head_down", events, "未过自适应门槛，必须守门")
        # 真低头 ratio=0.60（nssh=-0.25，相对基线 +0.25 > +0.22）仍能触发
        with patch("algorithm.detector._head_pitch", return_value=None):
            events = self._tick(det, make_pose_landmarks(0.60), 3.2)
        self.assertIn("head_down", events, "真低头必须仍能触发")

    def test_normal_posture_upper_bound_never_triggers(self):
        """本次误报复现：基线 0.354 时旧门槛 0.554，正常坐姿上沿已到 0.527。

        用户实测「根本没低头却记低头」，MJPEG 实测正常坐姿 ratio 在 0.33~0.53
        之间随坐姿漂移，且 pitch 同时大幅波动（-20~-29°）也不该参与低头触发。
        """
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        self._tick(det, make_pose_landmarks(0.35), config.PITCH_BASELINE_FRAMES / 15.0)
        events = []
        with patch("algorithm.detector._head_pitch", return_value=-28.0):
            for ratio in (0.50, 0.53, 0.51, 0.527, 0.49, 0.52):
                events += self._tick(det, make_pose_landmarks(ratio), 1.0)
        self.assertNotIn("head_down", events, "正常坐姿上沿持续 6 秒也不该判低头")

    def test_short_ratio_spike_is_not_head_down(self):
        """连续确认守门：不足 HEAD_DROP_ENTER_CONFIRM_SEC 的尖峰不算低头。"""
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        self._tick(det, make_pose_landmarks(0.35), config.PITCH_BASELINE_FRAMES / 15.0)
        events = self._tick(det, make_pose_landmarks(0.70),
                            config.HEAD_DROP_ENTER_CONFIRM_SEC * 0.6)
        events += self._tick(det, make_pose_landmarks(0.35), 3.0)
        self.assertNotIn("head_down", events, "短时尖峰必须被连续确认挡掉")
        # 持续真低头仍能触发，确认期算在 2 秒时长里
        with patch("algorithm.detector._head_pitch", return_value=None):
            real = self._tick(det, make_pose_landmarks(0.80), 3.2)
        self.assertIn("head_down", real, "连续确认不能误伤真低头")

    def test_narrow_ear_span_never_inflates_ratio(self):
        """耳距过小（侧头/转身）时比值不可靠，直接不参与低头判定。"""
        from algorithm.detector import _pose_head_drop_ratio

        narrow = make_pose_landmarks(0.80, ear_span=0.05)
        self.assertIsNone(_pose_head_drop_ratio(narrow), "耳距过小应返回 None")
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        events = self._tick(det, narrow, 4.0)
        self.assertNotIn("head_down", events, "耳距虚高不能被当成低头")

    def test_low_camera_angle_head_down_triggers(self):
        """回归：换人/换摄像头角度后个人基线偏低（0.30），低头 ratio=0.54 也应触发。

        旧版写死绝对下限 0.58，导致许梓歆三场真机测试低头全记 0。
        新门槛 = 0.30 + 0.20 = 0.50，0.54 跨得过去；正常波动 0.30~0.36 不误报。
        """
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        self._tick(det, make_pose_landmarks(0.30), config.PITCH_BASELINE_FRAMES / 15.0)
        wobble = []
        for ratio in (0.32, 0.35, 0.34, 0.36, 0.33, 0.31):
            wobble += self._tick(det, make_pose_landmarks(ratio), 0.2)
        self.assertNotIn("head_down", wobble, "低基线正常坐姿波动不该误判")
        down = self._tick(det, make_pose_landmarks(0.54), 3.2)
        self.assertEqual(down.count("head_down"), 1, "低基线用户的真实低头必须触发且只报一次")

    def test_nssh_helper_matches_calibration(self):
        """新主判据的量纲与 12/28 标定一致：正常 −0.50、明显低头 −0.05。"""
        from algorithm.detector import _pose_nose_shoulder_ratio

        self.assertAlmostEqual(_pose_nose_shoulder_ratio(make_pose_landmarks(0.35)),
                               -0.50, places=3)
        self.assertAlmostEqual(_pose_nose_shoulder_ratio(make_pose_landmarks(0.80)),
                               -0.05, places=3)
        self.assertIsNone(_pose_nose_shoulder_ratio([]), "关键点不足应返回 None")

    def test_narrow_shoulder_span_never_inflates_nssh(self):
        """肩宽过小（关键点错位/侧身）时该帧不可靠，不参与低头判定。"""
        from algorithm.detector import _pose_nose_shoulder_ratio

        narrow = make_pose_landmarks(0.80, shoulder_span=0.05)
        self.assertIsNone(_pose_nose_shoulder_ratio(narrow), "肩宽过小应返回 None")
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        events = self._tick(det, narrow, 4.0)
        self.assertNotIn("head_down", events, "肩宽不可靠帧不能被当成低头")

    def test_short_shallow_head_down_not_reported_but_real_one_is(self):
        """核心回归：60 秒自然帧里那种短时浅低头不记事件，真低头仍检出。

        标定参数扫描结论：浅低头会短暂越过门槛（最长连续 1.44s），
        但撑不过「1 秒确认 + 2 秒上报」；明显持续低头则必须记且只记一次。
        """
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        self._tick(det, make_pose_landmarks(0.35), config.PITCH_BASELINE_FRAMES / 15.0)
        # nssh=-0.25 越过门槛 -0.28，但只持续 1.4 秒
        shallow = self._tick(det, make_pose_landmarks(0.60), 1.4)
        self.assertNotIn("head_down", shallow, "短时浅低头不该记事件")
        self._tick(det, make_pose_landmarks(0.35), 3.0)  # 坐直
        with patch("algorithm.detector._head_pitch", return_value=None):
            real = self._tick(det, make_pose_landmarks(0.80), 3.2)
        self.assertEqual(real.count("head_down"), 1, "真低头仍须检出且只报一次")

    def test_baseline_does_not_drift_down_while_sitting(self):
        """旧 bug 根因：基线越坐越低会把门槛一起拖下来造成误报。"""
        det = FrameDetector(FakeLandmarker(None), FakeLandmarker(), clock=self.clock)
        self._tick(det, make_pose_landmarks(0.35), config.PITCH_BASELINE_FRAMES / 15.0)
        base = det._head_drop_baseline
        events = []
        for ratio in (0.30, 0.32, 0.28, 0.34, 0.31):
            events += self._tick(det, make_pose_landmarks(ratio), 2.0)
        self.assertNotIn("head_down", events, "正常坐姿持续 10 秒不该误判")
        self.assertGreaterEqual(det._head_drop_baseline, base - 0.05,
                                "中位数 + 30 秒窗口应挡住基线持续下移")


if __name__ == "__main__":
    unittest.main(verbosity=2)
