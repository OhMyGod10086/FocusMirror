"""A 线核心：MediaPipe 新版 Tasks API 关键点提取与姿态判定。

职责：
1. build_detectors() 初始化两个 landmarker（模型只加载一次，全程复用）
2. FrameDetector.process(frame) 对单帧返回判定结果字典
3. EAR 眨眼（连续帧防抖）、低头（pitch 角）、离座（置信度）三类判定
4. 阅读模式开关：开启后不再判低头

关键点编号与老接口一致，EAR 公式不变，只是取结果的方式换成新版字段。
"""

import math
from collections import deque

import cv2
import mediapipe as mp
from mediapipe.tasks import python as mp_tasks
from mediapipe.tasks.python import vision

import config

# MediaPipe Face Mesh 眼部关键点索引（6 点 EAR）
LEFT_EYE = [33, 160, 158, 133, 153, 144]
RIGHT_EYE = [362, 385, 387, 263, 373, 380]

# 头部姿态估计用的 3D 参考点（人脸模型坐标，单位与归一化比例经验值）
# 索引对应 Face Mesh：鼻尖 1、下巴 152、左眼外角 33、右眼外角 263、左脸颊 234、右脸颊 454
FACE_3D_POINTS = [
    (1, 0.0, 0.0, 0.0),
    (152, 0.0, -63.6, -12.5),
    (33, -28.9, 41.0, -5.0),
    (263, 28.9, 41.0, -5.0),
    (234, -58.0, 5.0, -20.0),
    (454, 58.0, 5.0, -20.0),
]


def build_detectors():
    """初始化 FaceLandmarker 与 PoseLandmarker，模型只加载一次。"""
    face_opt = vision.FaceLandmarkerOptions(
        base_options=mp_tasks.BaseOptions(model_asset_path=str(config.FACE_MODEL)),
        running_mode=vision.RunningMode.IMAGE,
        num_faces=1,
    )
    pose_opt = vision.PoseLandmarkerOptions(
        base_options=mp_tasks.BaseOptions(model_asset_path=str(config.POSE_MODEL)),
        running_mode=vision.RunningMode.IMAGE,
        num_poses=1,
    )
    return (
        vision.FaceLandmarker.create_from_options(face_opt),
        vision.PoseLandmarker.create_from_options(pose_opt),
    )


def _ear(landmarks, indices):
    """算单眼 EAR = (|p2-p6| + |p3-p5|) / (2*|p1-p4|)。"""
    pts = [landmarks[i] for i in indices]
    p1, p2, p3, p4, p5, p6 = pts

    def dist(a, b):
        return math.hypot(a.x - b.x, a.y - b.y)

    denom = 2.0 * dist(p1, p4)
    if denom == 0:
        return 0.0
    return (dist(p2, p6) + dist(p3, p5)) / denom


def _head_pitch(face_landmarks, image_w, image_h):
    """用 solvePnP 求头部 pitch 角（度）。无法求解时返回 None。"""
    try:
        face_3d, face_2d = [], []
        for idx, x3, y3, z3 in FACE_3D_POINTS:
            lm = face_landmarks[idx]
            face_3d.append((x3, y3, z3))
            face_2d.append((lm.x * image_w, lm.y * image_h))
        import numpy as np
        focal = image_w
        camera_matrix = np.array(
            [[focal, 0, image_w / 2], [0, focal, image_h / 2], [0, 0, 1]],
            dtype=np.float64,
        )
        dist_coeff = np.zeros((4, 1), dtype=np.float64)
        ok, rvec, _ = cv2.solvePnP(
            np.array(face_3d, dtype=np.float64),
            np.array(face_2d, dtype=np.float64),
            camera_matrix,
            dist_coeff,
        )
        if not ok:
            return None
        rot_mat, _ = cv2.Rodrigues(rvec)
        # pitch = 绕 X 轴旋转角
        pitch = math.degrees(math.atan2(rot_mat[2][1], rot_mat[2][2]))
        return pitch
    except Exception:
        return None


class FrameDetector:
    """逐帧检测器，内部维护连续帧计数用于防抖。"""

    def __init__(self, face_det, pose_det, reading_mode=False, threshold_ear=None):
        self.face_det = face_det
        self.pose_det = pose_det
        self.reading_mode = reading_mode
        self.threshold_ear = threshold_ear or config.EAR_THRESHOLD
        self._eye_closed_frames = 0
        self._head_down_frames = 0
        self._away_frames = 0
        self._ear_history = deque(maxlen=30)

    def set_reading_mode(self, enabled):
        self.reading_mode = enabled

    def set_threshold(self, value):
        self.threshold_ear = value

    def calibrate_ear(self, phase, frame):
        """校准：单帧贡献一个 EAR 样本。phase='open'/'close'。"""
        face = self.face_det.detect(self._to_image(frame)).face_landmarks
        if not face:
            return None
        lm = face[0]
        ear = (self._ear(lm, LEFT_EYE) + self._ear(lm, RIGHT_EYE)) / 2.0
        self._ear_history.append((phase, ear))
        return ear

    def finish_calibration(self):
        """取睁眼/闭眼各的一组样本，返回建议阈值（两者中值）。"""
        opens = [e for p, e in self._ear_history if p == "open"]
        closes = [e for p, e in self._ear_history if p == "close"]
        if len(opens) < config.CALIBRATE_FRAMES or len(closes) < config.CALIBRATE_FRAMES:
            return None
        threshold = (sum(opens) / len(opens) + sum(closes) / len(closes)) / 2.0
        self.threshold_ear = threshold
        self._ear_history.clear()
        return threshold

    @staticmethod
    def _to_image(frame):
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        return mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)

    def process(self, frame):
        """处理单帧，返回结果字典。

        event 取值严格限定：blink / head_down / away / null。
        """
        h, w = frame.shape[:2]
        image = self._to_image(frame)

        result = {
            "event": None,
            "ear": None,
            "pitch": None,
            "away": False,
            "face_present": False,
        }

        face_res = self.face_det.detect(image)
        pose_res = self.pose_det.detect(image)
        face = face_res.face_landmarks
        body = pose_res.pose_landmarks

        # ---- 离座判定（主要扣分项）：姿态关键点缺失 = 人不在画面 ----
        if not body:
            self._away_frames += 1
        else:
            self._away_frames = 0
        away = self._away_frames >= config.AWAY_CONSEC_FRAMES
        result["away"] = away
        if away:
            result["event"] = "away"
            # 离座时清空其他计数，避免回来后误触发
            self._eye_closed_frames = 0
            self._head_down_frames = 0
            return result

        # ---- 眨眼判定（连续帧防抖）----
        if face:
            result["face_present"] = True
            lm = face[0]
            ear = (self._ear(lm, LEFT_EYE) + self._ear(lm, RIGHT_EYE)) / 2.0
            result["ear"] = ear
            if ear < self.threshold_ear:
                self._eye_closed_frames += 1
            else:
                if self._eye_closed_frames >= config.EAR_CONSEC_FRAMES:
                    result["event"] = "blink"
                self._eye_closed_frames = 0

            # ---- 低头判定（阅读模式下关闭）----
            if not self.reading_mode:
                pitch = _head_pitch(lm, w, h)
                result["pitch"] = pitch
                if pitch is not None and pitch > config.PITCH_THRESHOLD_DEG:
                    self._head_down_frames += 1
                    if self._head_down_frames >= int(config.HEAD_DOWN_SEC * 10):
                        if result["event"] is None:
                            result["event"] = "head_down"
                else:
                    self._head_down_frames = 0
        else:
            self._eye_closed_frames = 0
            self._head_down_frames = 0

        return result


def draw_overlay(frame, result, landmarks=None):
    """在画面上叠加状态文字（前端 MJPEG 流直接显示）。"""
    event = result.get("event")
    label = {
        "blink": "眨眼",
        "head_down": "低头",
        "away": "离座",
        None: "正常",
    }[event]
    color = (0, 255, 0) if event is None else (0, 165, 255)
    if result.get("away"):
        color = (0, 0, 255)
    cv2.putText(frame, f"状态: {label}", (20, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.9, color, 2)
    if result.get("ear") is not None:
        cv2.putText(frame, f"EAR: {result['ear']:.3f}", (20, 70),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
    return frame
