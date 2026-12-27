"""全局配置：阈值、时长、路径集中管理，不把常量散落在代码里。

联调后把实测阈值回填到这里，实验报告里的数字也以这里为准。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# ---- 路径 ----
BASE_DIR = Path(__file__).resolve().parent
MODEL_DIR = BASE_DIR / "models"
FACE_MODEL = MODEL_DIR / "face_landmarker.task"
POSE_MODEL = MODEL_DIR / "pose_landmarker.task"
DB_PATH = BASE_DIR / "data" / "focusmirror.db"

# ---- 检测阈值（12/21 实测回填；判定一律按"秒"，不再按帧数写死）----
EAR_THRESHOLD = 0.25          # EAR 低于此值视为闭眼（实测睁眼≈0.36 / 闭眼≈0.22，实时≈0.47）
EAR_USE_3D = True             # 用 MediaPipe 的 z 坐标算 3D 距离，歪头时 EAR 更稳
EAR_CONSEC_FRAMES = 1         # 连续 N 帧闭眼进入"闭眼态"；自然眨眼仅 100-150ms，不能用 3
EAR_BLINK_COOLDOWN_SEC = 0.35 # 两次眨眼最小间隔，挡掉单帧抖动被数成两次（配合 3 帧中值）
PITCH_THRESHOLD_DEG = 20.0    # 相对"正常坐姿基线"低头超过此角度视为低头（不是绝对角度）
PITCH_BASELINE_FRAMES = 30    # 取前 N 帧 pitch 作为个人基线（约 2 秒，适配摄像头装高装低）
PITCH_BASELINE_QUANTILE = 0.75 # 基线上四分位（偏抬头），抗开局低头污染
# 姿态低头通道：低头时脸朝下，FaceLandmarker 常跟丢（pitch=None），但姿态关键点仍稳定可见。
# 用 (鼻尖y - 双耳中点y)/耳距 作低头指标；此值受摄像头高度/俯仰角影响，换人后绝对值会整体偏移，
# 因此门槛改为「个人基线 + 自适应偏移」，不再写死绝对下限（旧 0.58 按单人标定，换人后低头记 0 次）。
HEAD_DROP_BASELINE_OFFSET = 0.20  # 进入低头门槛 = 个人基线 + 此值（正常坐姿波动约 0.06，不会误触）
HEAD_DROP_EXIT_OFFSET = 0.06      # 退出滞后 = 进入门槛 - 此值（中间滞后带防抖动重复上报）
HEAD_DROP_ABS_MIN = 0.58          # 仅用于开局基线采样过滤：基线未建立时 ratio>=此值不计入基线样本
HEAD_DROP_EXIT_MIN = 0.52         # 兼容旧常量保留，实际判定已改用相对基线的退出门槛
HEAD_DROP_RATIO_THRESHOLD = 0.15  # 相对基线增大超过此值（被 +0.20 覆盖，保留语义便于调参）
HEAD_DROP_BASELINE_QUANTILE = 0.25 # 基线下四分位（偏抬头），抗开局低头污染
HEAD_DOWN_SEC = 2.0           # 低头持续秒数（基于真实时间，15fps 下等价于 30 帧而非旧的 20 帧）
AWAY_CONFIDENCE = 0.5         # 姿态躯干可见度低于此值=疑似离座（仅在人脸跟丢时才用，脸可见一律算在座）
AWAY_EXIT_CONFIDENCE = 0.65   # 退出滞后：离座后须脸重现或躯干可见度回到此值以上才算回座（防阈值抖动反复进出）
AWAY_CONSEC_SEC = 1.5         # 连续低置信度持续秒数（防抖，替代旧 AWAY_CONSEC_FRAMES=15@10fps）
# 兼容旧配置：下面两个常量只做保留，判定已改用上面的秒数版本
AWAY_CONSEC_FRAMES = 15
CALIBRATE_QUANTILE_LOW = 0.25  # 睁眼样本取下四分位：排除中途眨眼混进来的极低帧
CALIBRATE_QUANTILE_HIGH = 0.75 # 闭眼样本取上四分位：排除没闭紧混进来的极高帧

# ---- 评分权重 ----
SCORE_BASE = 100.0
PENALTY_AWAY = 15.0           # 离座扣分（主要扣分项）
PENALTY_HEAD_DOWN = 3.0       # 低头轻扣
PENALTY_BLINK_ABNORMAL = 2.0  # 眨眼频率异常轻扣
SCORE_WINDOW_SEC = 10         # 滑动窗口秒数

# ---- 会话 ----
DEFAULT_DURATION_MIN = 25
MIN_DURATION_MIN = 1
MAX_DURATION_MIN = 180

# ---- 校准 ----
CALIBRATE_FRAMES = 30         # 睁眼/闭眼各采 N 帧


# ======================================================================
# B 线后端运行时配置（追加，不修改上方 A 线常量）
# ======================================================================
VALID_EVENTS = frozenset({"blink", "head_down", "away"})
VALID_MODES = frozenset({"normal", "reading"})
VALID_CALIBRATION_PHASES = frozenset({"open", "close"})


def _env_int(name: str, default: int, min_value: int | None = None, max_value: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是整数，当前值: {raw!r}") from exc
    if min_value is not None and value < min_value:
        raise ValueError(f"环境变量 {name} 不能小于 {min_value}，当前值: {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"环境变量 {name} 不能大于 {max_value}，当前值: {value}")
    return value


def _env_float(name: str, default: float, min_value: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是浮点数，当前值: {raw!r}") from exc
    if min_value is not None and value < min_value:
        raise ValueError(f"环境变量 {name} 不能小于 {min_value}，当前值: {value}")
    return value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    """后端运行配置（默认值尽量复用上面的 A 线常量，也支持用环境变量改）。"""

    # 服务监听（与 README / static/FRONTEND.md 对齐；macOS 若 5000 被 AirPlay 占用可设 FOCUSMIRROR_PORT=5050）
    host: str = "127.0.0.1"
    port: int = 5000
    debug: bool = False

    # 路径配置
    base_dir: Path = BASE_DIR
    data_dir: Path = BASE_DIR / "data"
    db_path: Path = DB_PATH
    score_series_dir: Path = BASE_DIR / "data" / "score_series"
    static_dir: Path = BASE_DIR / "static"
    demo_dir: Path = BASE_DIR / "demo"

    # 摄像头与视频流参数
    camera_index: int = 0
    frame_width: int = 640
    frame_height: int = 480
    target_fps: int = 15
    jpeg_quality: int = 78
    camera_fail_reopen_threshold: int = 30
    camera_reopen_interval_sec: float = 2.0
    force_mock: bool = False
    disable_camera: bool = False

    # 会话与模式默认参数（严格对齐 A 线与 C 线：1–180 分钟）
    default_duration_min: int = DEFAULT_DURATION_MIN
    min_duration_min: int = MIN_DURATION_MIN
    max_duration_min: int = MAX_DURATION_MIN
    default_mode: str = "normal"
    default_history_limit: int = 20
    max_history_limit: int = 100

    # 算法与校准参考参数
    default_threshold_ear: float = EAR_THRESHOLD
    default_open_ear: float = 0.30
    default_close_ear: float = 0.12
    calibration_frames: int = CALIBRATE_FRAMES
    calibration_timeout_sec: float = 12.0
    ear_min_valid: float = 0.0
    ear_max_valid: float = 1.0

    # 事件节流与 SSE 参数
    sse_interval_sec: float = 1.0
    sse_queue_size: int = 32
    sse_keepalive_sec: float = 15.0
    blink_cooldown_sec: float = 0.35
    score_series_flush_interval_sec: float = 10.0

    # 日志级别
    log_level: str = "INFO"


def load_config(overrides: dict | None = None) -> Config:
    """从环境变量与可选覆盖字典构建 Config。"""
    data_dir = Path(os.getenv("FOCUSMIRROR_DATA_DIR", str(BASE_DIR / "data"))).expanduser().resolve()
    db_path = Path(os.getenv("FOCUSMIRROR_DB_PATH", str(data_dir / "focusmirror.db"))).expanduser().resolve()
    score_dir = Path(os.getenv("FOCUSMIRROR_SCORE_DIR", str(data_dir / "score_series"))).expanduser().resolve()

    values = {
        "host": os.getenv("FOCUSMIRROR_HOST", "127.0.0.1"),
        "port": _env_int("FOCUSMIRROR_PORT", 5000, min_value=1, max_value=65535),
        "debug": _env_bool("FOCUSMIRROR_DEBUG", False),
        "data_dir": data_dir,
        "db_path": db_path,
        "score_series_dir": score_dir,
        "camera_index": _env_int("FOCUSMIRROR_CAMERA_INDEX", 0, min_value=0),
        "frame_width": _env_int("FOCUSMIRROR_FRAME_WIDTH", 640, min_value=160),
        "frame_height": _env_int("FOCUSMIRROR_FRAME_HEIGHT", 480, min_value=120),
        "target_fps": _env_int("FOCUSMIRROR_TARGET_FPS", 15, min_value=1, max_value=60),
        "jpeg_quality": _env_int("FOCUSMIRROR_JPEG_QUALITY", 78, min_value=30, max_value=95),
        "camera_fail_reopen_threshold": _env_int("FOCUSMIRROR_CAMERA_FAIL_THRESHOLD", 30, min_value=1),
        "camera_reopen_interval_sec": _env_float("FOCUSMIRROR_CAMERA_REOPEN_SEC", 2.0, min_value=0.2),
        "force_mock": _env_bool("FOCUSMIRROR_USE_MOCK", False),
        "disable_camera": _env_bool("FOCUSMIRROR_DISABLE_CAMERA", False),
        "calibration_frames": _env_int("FOCUSMIRROR_CALIBRATION_FRAMES", CALIBRATE_FRAMES, min_value=5, max_value=300),
        "calibration_timeout_sec": _env_float("FOCUSMIRROR_CALIBRATION_TIMEOUT_SEC", 12.0, min_value=1.0),
        "sse_interval_sec": _env_float("FOCUSMIRROR_SSE_INTERVAL_SEC", 1.0, min_value=0.1),
        "blink_cooldown_sec": _env_float("FOCUSMIRROR_BLINK_COOLDOWN_SEC", 0.35, min_value=0.0),
        "log_level": os.getenv("FOCUSMIRROR_LOG_LEVEL", "INFO").upper(),
    }
    if overrides:
        for key, val in overrides.items():
            if not hasattr(Config, key):
                raise KeyError(f"未知配置项: {key}")
            values[key] = Path(val).expanduser().resolve() if key.endswith("_dir") or key.endswith("_path") else val
    return Config(**values)
