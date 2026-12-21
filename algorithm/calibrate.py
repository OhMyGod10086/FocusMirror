"""A 线：阈值校准会话封装。

前端调用 /api/calibrate：
1. phase=open 时用户睁眼对着摄像头，采集若干帧
2. phase=close 时闭眼，采集若干帧
3. finish() 取睁眼低分位 / 闭眼高分位的中点，返回建议阈值并写回 detector

校准是 P0 功能，对准确率帮助大；报告中如实写这是经验方法。
"""

from algorithm.detector import calibrate_threshold_from_samples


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
        """样本足够则算建议阈值并写回 detector，否则返回 None。

        P2-6：用睁眼下四分位 / 闭眼上四分位的中点，不再用均值中点，
        中途眨眼或没闭紧的极端帧不会把阈值拉偏。
        """
        opens, closes = self._samples["open"], self._samples["close"]
        threshold = calibrate_threshold_from_samples(opens, closes)
        if threshold is None:
            return None
        self.detector.set_threshold(threshold)
        return round(threshold, 4)
