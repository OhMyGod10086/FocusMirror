"""A 线核心：MediaPipe 新版 Tasks API 关键点提取与姿态判定。

职责：
1. build_detectors() 初始化两个 landmarker（模型只加载一次，全程复用）
2. FrameDetector.process(frame) 对单帧返回判定结果字典
3. EAR 眨眼（连续帧防抖）、低头（pitch 角）、离座（置信度）三类判定
4. 阅读模式开关：开启后不再判低头

关键点编号与老接口一致，EAR 公式不变，只是取结果的方式换成新版字段。
"""

import math
import time
from collections import deque

import cv2
import mediapipe as mp
import numpy as np
from mediapipe.tasks import python as mp_tasks
from mediapipe.tasks.python import vision

import config

# MediaPipe Face Mesh 眼部关键点索引（6 点 EAR）
LEFT_EYE = [33, 160, 158, 133, 153, 144]
RIGHT_EYE = [362, 385, 387, 263, 373, 380]

# 头部姿态估计用的 3D 参考点（人脸模型坐标，单位与归一化比例经验值）
# 索引对应 Face Mesh：鼻尖 1、下巴 152、左眼外角 33、右眼外角 263、左脸颊 234、右脸颊 454
# 修复：y 必须与图像坐标系同向（向下为正）。原版下巴 y=-63.6 是反的，导致
# solvePnP 解出翻面姿态（rvec≈211°），pitch 恒为 -149°，低头事件永远不触发。
# 合成数据验证：翻转后输入 20° 低头解出正好 20°，公式完全线性。
FACE_3D_POINTS = [
    (1, 0.0, 0.0, 0.0),
    (152, 0.0, 63.6, -12.5),
    (33, -28.9, -41.0, -5.0),
    (263, 28.9, -41.0, -5.0),
    (234, -58.0, -5.0, -20.0),
    (454, 58.0, -5.0, -20.0),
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
    """算单眼 EAR = (|p2-p6| + |p3-p5|) / (2*|p1-p4|)。

    P1-4：默认用 3D 欧氏距离（含 z 深度），歪头时 2D 投影失真会小很多。
    没有 z 字段的旧版 landmarker 自动降级为 2D，测试用的 FakeLM 也能跑。
    """
    pts = [landmarks[i] for i in indices]
    p1, p2, p3, p4, p5, p6 = pts

    def dist(a, b):
        if config.EAR_USE_3D:
            az = getattr(a, "z", 0.0) or 0.0
            bz = getattr(b, "z", 0.0) or 0.0
            return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (az - bz) ** 2)
        return math.hypot(a.x - b.x, a.y - b.y)

    denom = 2.0 * dist(p1, p4)
    if denom == 0:
        return 0.0
    return (dist(p2, p6) + dist(p3, p5)) / denom


def build_camera_matrix(image_w, image_h):
    """P2-5：相机矩阵只跟分辨率有关，构造一次后全程复用。"""
    focal = float(image_w)
    camera_matrix = np.array(
        [[focal, 0, image_w / 2], [0, focal, image_h / 2], [0, 0, 1]],
        dtype=np.float64,
    )
    dist_coeff = np.zeros((4, 1), dtype=np.float64)
    return camera_matrix, dist_coeff


def _head_pitch(face_landmarks, image_w, image_h, camera_matrix=None, dist_coeff=None):
    """用 solvePnP 求头部 pitch 角（度）。无法求解时返回 None。

    P2-5：numpy 改为模块级 import，相机矩阵/畸变系数由 FrameDetector 缓存后传入；
    单独调用本函数时仍可只传宽高，会临时构造一份（保持旧接口可用）。
    """
    try:
        if camera_matrix is None or dist_coeff is None:
            camera_matrix, dist_coeff = build_camera_matrix(image_w, image_h)
        face_3d, face_2d = [], []
        for idx, x3, y3, z3 in FACE_3D_POINTS:
            lm = face_landmarks[idx]
            face_3d.append((x3, y3, z3))
            face_2d.append((lm.x * image_w, lm.y * image_h))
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


# 姿态关键点索引（MediaPipe Pose：0 鼻、7 左耳、8 右耳）。
# 低头时脸朝下，FaceLandmarker 常跟丢，但姿态点仍稳定可见——用它们做低头降级通道。
POSE_NOSE, POSE_EAR_L, POSE_EAR_R = 0, 7, 8


def _unwrap_pose(body):
    """兼容两种姿态结构：新版 MediaPipe 返回 [[lm,...]]（按人分组），
    单测的 FakeLandmarker 直接返回 [lm,...]。统一摊平成单个人的关键点列表。"""
    if not body:
        return None
    first = body[0]
    # 双层：body[0] 仍是一个 list（含多个 landmark）
    if isinstance(first, (list, tuple)):
        return first
    return body


def _pose_head_drop_ratio(body):
    """旧低头几何量：(鼻尖y - 双耳中点y) / 耳距。**已降级为诊断/兼容函数**。

    12/28 标定显示它虽 AUC=1.000，但正常/低头两类的分位间隙只有 0.08
    （正常 q95 0.372 / 低头 q05 0.425），且耳距做分母会被转头/侧身放大
    （实测正常坐姿冲到 0.996）。触发判定已改用下面的
    `_pose_nose_shoulder_ratio`（肩宽归一化，效应量 8.51、间隙 0.236）。
    保留本函数供实验报告对比与既有测试使用。
    """
    body = _unwrap_pose(body)
    if not body or len(body) <= max(POSE_NOSE, POSE_EAR_L, POSE_EAR_R):
        return None
    nose, ear_l, ear_r = body[POSE_NOSE], body[POSE_EAR_L], body[POSE_EAR_R]
    ear_span = abs(getattr(ear_l, "x", 0.0) - getattr(ear_r, "x", 0.0))
    if ear_span < config.HEAD_DROP_EAR_SPAN_MIN:
        return None
    ear_mid_y = (getattr(ear_l, "y", 0.0) + getattr(ear_r, "y", 0.0)) / 2.0
    return (getattr(nose, "y", 0.0) - ear_mid_y) / ear_span


# 肩部关键点：11 左肩 / 12 右肩；与 TORSO_INDICES 一致。
POSE_SHOULDER_L, POSE_SHOULDER_R = 11, 12


def _pose_nose_shoulder_ratio(body):
    """低头主判据：肩宽归一化的鼻尖相对肩高度。

    nssh = (nose.y - 肩中点y) / 肩宽，越大代表头越低（数值越接近 0）。
    用肩宽这个躯干大尺度量做分母，不受头部内部关键点（nose/ear）相对错位、
    转头 yaw、以及人与摄像头距离的影响；标定 AUC=1.000、效应量 8.51。
    关键点不足或肩宽过小返回 None，该帧不参与低头判定。
    """
    body = _unwrap_pose(body)
    needed = max(POSE_NOSE, POSE_SHOULDER_L, POSE_SHOULDER_R)
    if not body or len(body) <= needed:
        return None
    nose = body[POSE_NOSE]
    sh_l, sh_r = body[POSE_SHOULDER_L], body[POSE_SHOULDER_R]
    sh_span = abs(getattr(sh_l, "x", 0.0) - getattr(sh_r, "x", 0.0))
    if sh_span < config.HEAD_DROP_SHOULDER_SPAN_MIN:
        return None
    sh_mid_y = (getattr(sh_l, "y", 0.0) + getattr(sh_r, "y", 0.0)) / 2.0
    return (getattr(nose, "y", 0.0) - sh_mid_y) / sh_span


# 躯干关键点：11/12 肩、23/24 髋。只取身体主体判断可见度，
# 手脚被桌子挡住是正常现象，不该当成离座。
TORSO_INDICES = (11, 12, 23, 24)


def _pose_visibility(body):
    """P0-2：把姿态关键点的可见度折成一个 0~1 的数。

    没有 visibility 字段的 landmarker（如单测里的 FakeLandmarker）降级为 1.0，
    维持旧行为"有点即算在座"，不让测试环境误判离座。
    """
    body = _unwrap_pose(body)
    if not body:
        return 0.0
    candidates = [body[i] for i in TORSO_INDICES if i < len(body)]
    if not candidates:
        candidates = list(body)
    values = []
    for lm in candidates:
        v = getattr(lm, "visibility", None)
        if v is None:
            continue
        try:
            values.append(float(v))
        except (TypeError, ValueError):
            continue
    if not values:
        return 1.0
    return sum(values) / len(values)


def _quantile(values, q):
    """取分位数：先排序，按下标 floor(n*q) 取，夹在合法范围内。"""
    ordered = sorted(values)
    if not ordered:
        return None
    idx = max(0, min(len(ordered) - 1, int(math.floor(len(ordered) * q))))
    return ordered[idx]


def calibrate_threshold_from_samples(opens, closes):
    """P2-6：睁眼取下四分位、闭眼取上四分位，再取中点。

    均值怕离群帧：睁眼样本混入眨眼、闭眼样本混入"没闭紧"都会把阈值拉偏；
    四分位把这两头极端帧挡在外面，阈值更贴近真实分界。
    """
    if len(opens) < config.CALIBRATE_FRAMES or len(closes) < config.CALIBRATE_FRAMES:
        return None
    open_ref = _quantile(opens, config.CALIBRATE_QUANTILE_LOW)
    close_ref = _quantile(closes, config.CALIBRATE_QUANTILE_HIGH)
    if open_ref is None or close_ref is None:
        return None
    return (open_ref + close_ref) / 2.0


class FrameDetector:
    """逐帧检测器，内部维护连续帧计数用于防抖。"""

    def __init__(self, face_det, pose_det, reading_mode=False, threshold_ear=None, clock=None):
        self.face_det = face_det
        self.pose_det = pose_det
        self.reading_mode = reading_mode
        self.threshold_ear = threshold_ear or config.EAR_THRESHOLD
        # 时间判定统一走可注入的时钟：线上用单调时钟，单测可注入假时钟精确验证秒数，
        # service 层不传参就走默认，完全不用改 B 线代码。
        self._clock = clock if clock is not None else time.monotonic
        self._eye_closed_frames = 0
        self._head_down_since = None
        self._away_since = None
        self._away_latched = False   # 当前是否处于"已确认离座"状态，一次离座只上报一次
        self._last_blink_mono = -1e9
        self._ear_window = deque(maxlen=3)   # P1-3：3 帧中值，平滑显示值、挡单帧尖峰
        self._pitch_window = deque(maxlen=3) # 低头也用中值，避免单帧 pitch 抖动
        self._ear_history = deque(maxlen=config.CALIBRATE_FRAMES * 2 + 10)
        self._cached_size = None             # P2-5：相机矩阵按分辨率缓存
        self._camera_matrix = None
        self._dist_coeff = None
        # 低头基线：摄像头装得高时正常坐姿是仰视（pitch 可能是 -31°），
        # 用绝对阈值永远达不到。取个人正常坐姿作基线，判定"相对基线下降"。
        # 关键：基线必须滚动自适应，不能采一次就锁死——否则换坐姿/换时间点后
        # 基线失配，正常坐姿会被持续误判为低头（实测曾一会话误记 43 次）。
        self._pitch_baseline = None
        self._pitch_baseline_samples = deque(maxlen=config.PITCH_BASELINE_FRAMES * 3)
        # 低头基线（nssh：肩宽归一化的鼻尖相对肩高度）：
        # 滚动时间窗中位数，只采"明显不是低头"的帧，防基线被低头污染或越坐越低。
        self._head_drop_baseline = None
        self._head_drop_samples = deque(maxlen=int(config.HEAD_DROP_BASELINE_WINDOW_SEC * 15))
        # nssh 时间窗中值平滑：存 (t, value)，按 HEAD_DROP_SMOOTH_SEC 剪枝，
        # 与标定的 7 中值（6fps≈1.17s）按真实时间对齐，不写死帧数。
        self._nose_sh_samples = deque()
        # 低头状态锁存：一次低头只上报一次 event。
        # 用户实测低头一次却记 3 次（间隔 4~6 秒）——姿态 ratio 在阈值附近抖动，
        # event 在 head_down/None 间跳变，下游去重状态被 None 重置后重复计数。
        self._head_down_latched = False   # 当前是否处于"已确认低头"状态（带滞后）
        self._head_down_reported = False  # 本次低头是否已上报过（抬头后才解锁）
        self._head_drop_enter_since = None  # 连续超门槛的起始时刻（短时尖峰不计）

    def set_reading_mode(self, enabled):
        self.reading_mode = enabled

    def set_threshold(self, value):
        self.threshold_ear = value

    def reset_pitch_baseline(self):
        """新会话开始时清空基线，重新采前 N 帧。"""
        self._pitch_baseline = None
        self._pitch_baseline_samples = []
        self._head_drop_baseline = None
        self._head_drop_samples.clear()
        self._nose_sh_samples.clear()
        self._head_down_latched = False
        self._head_down_reported = False
        self._head_drop_enter_since = None
        self._away_since = None
        self._away_latched = False

    def _smooth_nose_shoulder(self, value, now):
        """nssh 的时间窗中值平滑，对齐标定用的 7 帧中值（按秒而非按帧）。

        标定数据 6fps 下 7 帧≈1.17s；线上 15fps 若也用 7 帧只有 0.47s，
        抗尖峰能力会差一倍，所以这里用 HEAD_DROP_SMOOTH_SEC 的真实时间窗。
        关键点缺失帧不写入窗口（旧样本最多再保留 1 秒），不打断连续姿态。
        """
        if value is None:
            return None
        self._nose_sh_samples.append((now, value))
        while (self._nose_sh_samples
               and now - self._nose_sh_samples[0][0] > config.HEAD_DROP_SMOOTH_SEC):
            self._nose_sh_samples.popleft()
        vals = [v for _, v in self._nose_sh_samples]
        return _quantile(vals, 0.5) if vals else None

    def _update_head_drop_baseline(self, value):
        """nssh 个人基线：滚动时间窗中位数（标定 normal1 平滑中位 −0.503）。

        只纳入「明显不是低头」的帧（value < 当前门槛），避免低头把基线拉高；
        用中位数而非下四分位、窗口 30 秒，防止基线越坐越低把门槛一起拖下来
        （旧 ratio_ear 基线曾从 0.481 滚到 0.267，门槛随之降到 0.487 而误报）。
        样本未满 PITCH_BASELINE_FRAMES 返回 None，此时不做低头判定。
        """
        if value is None:
            return self._head_drop_baseline
        floor = (self._head_drop_baseline + config.HEAD_DROP_BASELINE_OFFSET
                 if self._head_drop_baseline is not None else config.HEAD_DROP_BOOTSTRAP_FLOOR)
        if value < floor:
            self._head_drop_samples.append(value)
        if len(self._head_drop_samples) >= config.PITCH_BASELINE_FRAMES:
            self._head_drop_baseline = _quantile(self._head_drop_samples,
                                                 config.HEAD_DROP_BASELINE_QUANTILE)
        return self._head_drop_baseline

    def _update_pitch_baseline(self, pitch):
        """滚动自适应的"正常坐姿"pitch 基线，取上四分位（偏抬头方向）。

        关键：基线必须持续跟随正常坐姿，不能采一次锁死——否则换坐姿后
        基线失配、正常坐姿被长期误判低头（实测曾一会话误记 43 次）。
        只用未低头帧更新（pitch 未明显低于当前基线），避免低头污染基线。
        """
        if pitch is None:
            return self._pitch_baseline
        # 已有基线时，只纳入"未明显低头"的帧；开局基线未建立时先正常采样
        if (self._pitch_baseline is None
                or (self._pitch_baseline - pitch) <= config.PITCH_THRESHOLD_DEG):
            self._pitch_baseline_samples.append(pitch)
        if len(self._pitch_baseline_samples) >= config.PITCH_BASELINE_FRAMES:
            self._pitch_baseline = _quantile(self._pitch_baseline_samples, config.PITCH_BASELINE_QUANTILE)
        return self._pitch_baseline

    def calibrate_ear(self, phase, frame):
        """校准：单帧贡献一个 EAR 样本。phase='open'/'close'。"""
        face = self.face_det.detect(self._to_image(frame)).face_landmarks
        if not face:
            return None
        lm = face[0]
        ear = (_ear(lm, LEFT_EYE) + _ear(lm, RIGHT_EYE)) / 2.0
        self._ear_history.append((phase, ear))
        return ear

    def finish_calibration(self):
        """取睁眼/闭眼各的一组样本，返回建议阈值（P2-6：分位数中点）。"""
        opens = [e for p, e in self._ear_history if p == "open"]
        closes = [e for p, e in self._ear_history if p == "close"]
        threshold = calibrate_threshold_from_samples(opens, closes)
        if threshold is None:
            return None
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
        所有"持续多久"的判定都基于注入的时钟（秒），不再假设 10fps。
        """
        h, w = frame.shape[:2]
        now = self._clock()
        # P2-5：分辨率不变时相机矩阵只算一次
        if self._cached_size != (w, h):
            self._camera_matrix, self._dist_coeff = build_camera_matrix(w, h)
            self._cached_size = (w, h)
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

        # ---- 离座判定（主要扣分项）----
        # 脸可见 = 人在座的最强证据：能稳定检出人脸关键点并算 EAR 眨眼，人不可能离座。
        # 旧版只看姿态躯干可见度 < 0.5，真实场景身体前倾/手挡/低头时 visibility
        # 会掉到阈值下抖动，导致 away 反复进出、下游去重被 None 重置重复计数
        # （实测 1 分半钟记 7 次，其间 blink 一直在正常记录）。
        # 进一步：手遮眼睛/低头会让脸跟丢，同时躯干可见度降到 0.2~0.5，旧阈值
        # 会把"遮挡"当成"离座"（实测遮眼一次记 2 次 away）。因此收紧到"躯干真的
        # 消失或几乎看不见"(<0.20) 且持续 3 秒；脸在时姿态可见度再低也忽略。
        face_present = bool(face)
        visibility = _pose_visibility(body)
        suspicious = (not face_present) and ((not body) or visibility < config.AWAY_CONFIDENCE)
        if self._away_latched:
            # 已确认离座：脸重新可见，或躯干可见度回到退出阈值以上，才算回座。
            # 中间滞后带（0.5~0.65）保持离座态，防阈值附近抖动反复进出。
            if face_present or visibility >= config.AWAY_EXIT_CONFIDENCE:
                self._away_latched = False
                self._away_since = None
        elif suspicious:
            if self._away_since is None:
                self._away_since = now
            elif now - self._away_since >= config.AWAY_CONSEC_SEC:
                self._away_latched = True
        else:
            self._away_since = None
        away = self._away_latched
        result["away"] = away
        if away:
            result["event"] = "away"
            self._reset_temporal_state()
            return result

        # ---- 眨眼判定（依赖人脸）----
        if face:
            result["face_present"] = True
            lm = face[0]
            ear = (_ear(lm, LEFT_EYE) + _ear(lm, RIGHT_EYE)) / 2.0
            # P1-3：显示/上报用 3 帧中值，尖峰噪声被抹掉；
            # 触发仍看原始值——若用中值触发，1~2 帧的快速眨眼会被整段抹平（正是上次修过的漏检坑）。
            self._ear_window.append(ear)
            result["ear"] = _quantile(self._ear_window, 0.5)
            if ear < self.threshold_ear:
                self._eye_closed_frames += 1
            else:
                if self._eye_closed_frames >= config.EAR_CONSEC_FRAMES:
                    # 冷却：抖动造成的"闭-睁-闭-睁"只记第一次，真实眨眼间隔一般 >0.35s
                    if now - self._last_blink_mono >= config.EAR_BLINK_COOLDOWN_SEC:
                        self._last_blink_mono = now
                        result["event"] = "blink"
                self._eye_closed_frames = 0
        else:
            # 脸丢了只清眨眼短时状态，别动低头计时——低头判定改由姿态通道接管。
            self._eye_closed_frames = 0
            self._ear_window.clear()

        # ---- 低头判定（唯一判据：nssh 肩宽归一化鼻尖高度；pitch 仅显示）----
        # 12/28 标定（831 帧带标签）选出的主判据：nssh AUC 1.000、效应量 8.51，
        # 正常 q95 −0.446 / 低头 q05 −0.210，间隙 0.236；旧 ratio_ear 间隙仅 0.08
        # 且以耳距为分母会被转头放大（正常坐姿实测冲到 0.996），故降级为诊断。
        # pitch 的 AUC 只有 0.764、正常段 abs_yaw 中位 174°（solvePnP 翻面异常），
        # 继续只算不触发；脸跟丢时姿态点仍可见，天然覆盖原 pitch 兜底场景。
        if not self.reading_mode:
            head_down = False

            # 通道 A：人脸 pitch —— 只计算并显示，不参与低头触发
            if face:
                pitch = _head_pitch(lm, w, h, self._camera_matrix, self._dist_coeff)
                result["pitch"] = pitch
                if pitch is not None:
                    self._pitch_window.append(pitch)
                    self._update_pitch_baseline(pitch)  # 保留基线供实验报告/调试观察

            # 通道 B：nssh —— 唯一低头判据，时间窗中值平滑 + 自适应基线 + 滞后锁存
            # 标定参数扫描（21 组）选出的组合：门槛 基线+0.22、退出滞后 0.06、
            # 连续确认 1.0 秒、上报时长 2.0 秒；正常段 0 误报、低头段各记 1 次、
            # 60 秒自然帧（含短时浅低头）0 事件。短时浅低头会短暂越门槛，
            # 但撑不过「1 秒确认 + 2 秒上报」，这正是用户要的边界。
            # 不写死绝对下限，否则换人/换摄像头后真低头会全记 0。
            if body:
                nssh = self._smooth_nose_shoulder(_pose_nose_shoulder_ratio(body), now)
                drop_baseline = self._update_head_drop_baseline(nssh)
                if nssh is not None and drop_baseline is not None:
                    enter_floor = drop_baseline + config.HEAD_DROP_BASELINE_OFFSET
                    exit_floor = enter_floor - config.HEAD_DROP_EXIT_OFFSET
                    over_floor = (nssh > enter_floor
                                  and (nssh - drop_baseline) > config.HEAD_DROP_RATIO_THRESHOLD)
                    if over_floor:
                        if self._head_drop_enter_since is None:
                            self._head_drop_enter_since = now
                        if now - self._head_drop_enter_since >= config.HEAD_DROP_ENTER_CONFIRM_SEC:
                            self._head_down_latched = True
                    else:
                        self._head_drop_enter_since = None
                        if nssh < exit_floor:
                            self._head_down_latched = False  # 真正抬头才解锁
                else:
                    # nssh 不可靠（肩宽过小/关键点缺失）或基线未建立：不沿用旧低头态
                    self._head_drop_enter_since = None
                    self._head_down_latched = False
            else:
                # 姿态整段丢失（离座）时解锁，避免回来后沿用旧低头态
                self._head_drop_enter_since = None
                self._head_down_latched = False

            head_down = self._head_down_latched

            # 计时：确认低头满 HEAD_DOWN_SEC 秒才上报，且同一次低头只上报一次
            if head_down:
                if self._head_down_since is None:
                    # 从「开始连续超门槛」计时，确认期算在低头时长里，
                    # 保持「低头持续 HEAD_DOWN_SEC 秒才上报」的对外语义不变。
                    self._head_down_since = (self._head_drop_enter_since
                                             if self._head_drop_enter_since is not None else now)
                if (now - self._head_down_since >= config.HEAD_DOWN_SEC
                        and not self._head_down_reported):
                    if result["event"] is None:
                        result["event"] = "head_down"
                        self._head_down_reported = True
            else:
                self._head_down_since = None
                self._head_down_reported = False  # 抬头后允许下次低头重新上报
                self._pitch_window.clear()

        return result

    def _reset_temporal_state(self):
        """离座/无脸时清空短时状态，避免回来后误触发上一状态。"""
        self._eye_closed_frames = 0
        self._head_down_since = None
        self._ear_window.clear()
        self._pitch_window.clear()
        self._head_down_latched = False
        self._head_down_reported = False
        self._head_drop_enter_since = None
        self._nose_sh_samples.clear()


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
