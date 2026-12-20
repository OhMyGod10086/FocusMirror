"""全局配置：阈值、时长、路径集中管理，不把常量散落在代码里。

联调后把实测阈值回填到这里，实验报告里的数字也以这里为准。
"""

from pathlib import Path

# ---- 路径 ----
BASE_DIR = Path(__file__).resolve().parent
MODEL_DIR = BASE_DIR / "models"
FACE_MODEL = MODEL_DIR / "face_landmarker.task"
POSE_MODEL = MODEL_DIR / "pose_landmarker.task"
DB_PATH = BASE_DIR / "data" / "focusmirror.db"

# ---- 检测阈值（经验参考值，联调后实测回填）----
EAR_THRESHOLD = 0.25          # EAR 低于此值视为闭眼
EAR_CONSEC_FRAMES = 3         # 连续 N 帧闭眼记一次眨眼
PITCH_THRESHOLD_DEG = 20.0    # 头部 pitch 超过此角度视为低头
HEAD_DOWN_SEC = 2.0           # 低头持续 N 秒才算一次事件
AWAY_CONFIDENCE = 0.5         # 姿态关键点置信度低于此值视为离座
AWAY_CONSEC_FRAMES = 15       # 连续 N 帧低置信度才判定离座（防抖）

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
