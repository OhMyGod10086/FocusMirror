"""A 线：阈值校准会话封装。

前端调用 /api/calibrate：
1. phase=open 时用户睁眼对着摄像头，采集若干帧
2. phase=close 时闭眼，采集若干帧
3. finish() 取两组 EAR 均值，返回建议阈值并写回 detector

校准是 P0 功能，对准确率帮助大；报告中如实写这是经验方法。
"""

import config


class CalibrationSession:
    """一次校准会话：累计 open/close 两阶段的 EAR 样本。"""

    def __init__(self, detector):
        self.detector = detector
        self._samples = {"open": [], "close": []}

    def collect(self, phase, frame):
        """采一帧。phase 必须是 open 或 close。"""
        if phase not in self._samples:
            raise ValueError(f"未知校准阶段: {phase}")
        ear = self.detector.calibrate_ear(phase, frame)
        if ear is not None:
            self._samples[phase].append(ear)
        return len(self._samples[phase])

    def progress(self):
        return {p: len(v) for p, v in self._samples.items()}

    def finish(self):
        """样本足够则算建议阈值并写回 detector，否则返回 None。"""
        need = config.CALIBRATE_FRAMES
        opens, closes = self._samples["open"], self._samples["close"]
        if len(opens) < need or len(closes) < need:
            return None
        threshold = (sum(opens) / len(opens) + sum(closes) / len(closes)) / 2.0
        self.detector.set_threshold(threshold)
        return round(threshold, 4)
