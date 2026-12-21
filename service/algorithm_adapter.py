"""A 线算法加载与兼容适配层。

加载优先级：
1. 仓库真实 A 线组合：`algorithm.detector.build_detectors` + `FrameDetector` + `algorithm.focus_score.FocusScorer`
   （仅在 models/*.task 存在且 mediapipe / opencv 可用时启用；自动同步 reading_mode 与 threshold_ear）
2. 通用兼容入口：模块级 `analyze(frame, state)` / `detect(frame)` / `Detector` 类
3. `MockAnalyzer` 模拟算法（没模型、没装依赖或设置了 `FOCUSMIRROR_USE_MOCK=1` 时先顶上）
"""

from __future__ import annotations

import importlib
import inspect
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Callable

import config as repo_config
from config import VALID_EVENTS
from service.mock_algorithm import MockAnalyzer

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NormalizedResult:
    """规范化后的单帧检测结果。"""

    focus_score: int
    event: str | None
    ear: float | None
    value: float


class AlgorithmAdapter:
    """统一封装不同形态的算法实现，顺便处理会话重置和退出关闭。"""

    def __init__(
        self,
        callable_fn: Callable[..., Any],
        *,
        name: str,
        is_mock: bool,
        reset_fn: Callable[[], None] | None = None,
        close_fn: Callable[[], None] | None = None,
    ) -> None:
        self._fn = callable_fn
        self._reset_fn = reset_fn
        self._close_fn = close_fn
        self.name = name
        self.is_mock = is_mock
        self._accepts_state = self._detect_accepts_state(callable_fn)

    @staticmethod
    def _detect_accepts_state(fn: Callable[..., Any]) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return True
        params = list(sig.parameters.values())
        if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
            return True
        positional = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        return len(positional) >= 2

    def analyze(self, frame: Any, state: dict[str, Any] | None = None) -> NormalizedResult:
        if self._accepts_state:
            raw = self._fn(frame, state or {})
        else:
            raw = self._fn(frame)
        # 底层（如 FrameDetectorBridge）可能已返回规范化结果，直接透传，
        # 避免二次 normalize_result 把 ear/event/score 全部回退成默认值。
        if isinstance(raw, NormalizedResult):
            return raw
        return normalize_result(raw, fallback_score=int((state or {}).get("focus_score", 100)))

    def reset(self) -> None:
        if self._reset_fn is not None:
            self._reset_fn()

    def close(self) -> None:
        if self._close_fn is not None:
            self._close_fn()


class FrameDetectorBridge:
    """把 A 线实际的 FrameDetector + FocusScorer 桥接为统一的 analyze(frame, state) 接口。

    避免持续低头/离座重复扣分：
    - A 线 FrameDetector.process() 在持续离座/低头期间会**每帧**返回 away/head_down；
      如果每帧都往 FocusScorer 里加事件，15fps 下不到 1 秒分数就会扣到 0。
    - 这里改为只在刚开始离座/低头时记一次，眨眼间隔超过 0.35s 才再记；
      新会话开始时清空上一场的扣分记录，程序退出时顺便 close() 关掉检测器。
    """

    def __init__(
        self,
        detector: Any,
        scorer: Any,
        *,
        blink_cooldown_sec: float = 0.35,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._detector = detector
        self._scorer = scorer
        self._scorer_cls = type(scorer)
        self._scorer_window = getattr(scorer, "window", None)
        self._blink_cooldown_sec = max(0.0, float(blink_cooldown_sec))
        self._clock = clock
        self._last_continuous_state: str | None = None
        self._last_blink_mono: float = -1e9

    def reset(self) -> None:
        """开始新会话时清空上一场的扣分记录。"""
        if hasattr(self._scorer, "_events") and hasattr(self._scorer._events, "clear"):
            self._scorer._events.clear()
        else:
            self._scorer = self._scorer_cls(window_sec=self._scorer_window)
        self._last_continuous_state = None
        self._last_blink_mono = -1e9

    def close(self) -> None:
        """关闭 MediaPipe 检测器。"""
        for attr in ("face_det", "pose_det"):
            obj = getattr(self._detector, attr, None)
            if obj is not None and hasattr(obj, "close") and callable(obj.close):
                try:
                    obj.close()
                except Exception as exc:
                    logger.warning("释放 %s 资源时忽略异常: %s", attr, exc)

    def _should_score_event(self, event: str | None) -> bool:
        if event is None:
            self._last_continuous_state = None
            return False
        if event == "blink":
            self._last_continuous_state = None
            now_mono = self._clock()
            if now_mono - self._last_blink_mono >= self._blink_cooldown_sec:
                self._last_blink_mono = now_mono
                return True
            return False
        if event in ("away", "head_down"):
            if self._last_continuous_state != event:
                self._last_continuous_state = event
                return True
            return False
        return False

    def analyze(self, frame: Any, state: dict[str, Any] | None = None) -> NormalizedResult:
        ctx = state or {}
        reading_mode = ctx.get("mode") == "reading"
        threshold_ear = ctx.get("threshold_ear")

        # 实时同步模式与校准阈值到 A 线检测器
        if hasattr(self._detector, "set_reading_mode"):
            self._detector.set_reading_mode(reading_mode)
        if isinstance(threshold_ear, (int, float)) and math.isfinite(threshold_ear) and threshold_ear > 0:
            if hasattr(self._detector, "set_threshold"):
                self._detector.set_threshold(float(threshold_ear))

        # 无摄像头降级帧时跳过 MediaPipe 推理，保留当前滑动窗口评分
        if frame is None:
            scored = self._scorer.score(reading_mode=reading_mode)
            return NormalizedResult(
                focus_score=max(0, min(100, int(round(scored.get("focus_score", 100))))),
                event=None,
                ear=None,
                value=0.0,
            )

        raw = self._detector.process(frame)
        event = raw.get("event") if isinstance(raw, dict) else None
        if event is not None and event not in VALID_EVENTS:
            event = None

        # 去重后再记分，防止一直低头/离座把分扣光
        if self._should_score_event(event):
            self._scorer.add_event(event)
        scored = self._scorer.score(reading_mode=reading_mode)

        ear = _safe_finite_float(raw.get("ear")) if isinstance(raw, dict) else None
        pitch = _safe_finite_float(raw.get("pitch")) if isinstance(raw, dict) else None
        if event == "blink" and ear is not None:
            value = ear
        elif event == "head_down" and pitch is not None:
            value = pitch
        elif ear is not None:
            value = ear
        elif pitch is not None:
            value = pitch
        else:
            value = 0.0

        return normalize_result(
            {
                "focus_score": scored.get("focus_score", 100),
                "event": event,
                "ear": ear,
                "value": value,
            },
            fallback_score=int(ctx.get("focus_score", 100)),
        )


def _safe_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def normalize_result(raw: Any, fallback_score: int = 100) -> NormalizedResult:
    """把算法返回的数据整理成统一格式。"""
    if not isinstance(raw, dict):
        return NormalizedResult(focus_score=max(0, min(100, fallback_score)), event=None, ear=None, value=0.0)

    raw_score = _safe_finite_float(raw.get("focus_score"))
    focus_score = int(round(raw_score)) if raw_score is not None else fallback_score
    focus_score = max(0, min(100, focus_score))

    event: str | None = None
    raw_event = raw.get("event")
    if isinstance(raw_event, str) and raw_event in VALID_EVENTS:
        event = raw_event
    elif raw_event is None and isinstance(raw.get("events"), (list, tuple, set)):
        valid_list = [e for e in raw["events"] if isinstance(e, str) and e in VALID_EVENTS]
        for priority in ("away", "head_down", "blink"):
            if priority in valid_list:
                event = priority
                break

    ear = _safe_finite_float(raw.get("ear"))
    val = _safe_finite_float(raw.get("value"))
    if val is None:
        val = ear if ear is not None else 0.0

    return NormalizedResult(focus_score=focus_score, event=event, ear=ear, value=round(val, 4))


def build_adapter_from_module(module: Any, module_name: str = "algorithm.detector") -> AlgorithmAdapter:
    """从给定模块对象探测兼容的 analyze / detect / Detector 入口。"""
    if hasattr(module, "analyze") and callable(module.analyze):
        return AlgorithmAdapter(module.analyze, name=f"{module_name}.analyze", is_mock=False)
    if hasattr(module, "detect") and callable(module.detect):
        return AlgorithmAdapter(module.detect, name=f"{module_name}.detect", is_mock=False)
    detector_cls = getattr(module, "Detector", None)
    if detector_cls is not None and inspect.isclass(detector_cls):
        instance = detector_cls()
        if hasattr(instance, "analyze") and callable(instance.analyze):
            return AlgorithmAdapter(instance.analyze, name=f"{module_name}.Detector.analyze", is_mock=False)
        if hasattr(instance, "detect") and callable(instance.detect):
            return AlgorithmAdapter(instance.detect, name=f"{module_name}.Detector.detect", is_mock=False)
    raise AttributeError(
        f"模块 {module_name} 未找到受支持的入口（build_detectors+FrameDetector / analyze / detect / Detector）"
    )


def _try_load_repo_a_line() -> AlgorithmAdapter | None:
    """优先加载本仓库真实的 algorithm.detector.FrameDetector + algorithm.focus_score.FocusScorer。"""
    if not (repo_config.FACE_MODEL.is_file() and repo_config.POSE_MODEL.is_file()):
        logger.warning(
            "【MOCK 模式】未在 %s 找到 face_landmarker.task / pose_landmarker.task 模型文件，已降级为 MockAnalyzer。",
            repo_config.MODEL_DIR,
        )
        return None

    det_mod = importlib.import_module("algorithm.detector")
    score_mod = importlib.import_module("algorithm.focus_score")
    if hasattr(det_mod, "build_detectors") and hasattr(det_mod, "FrameDetector") and hasattr(score_mod, "FocusScorer"):
        face_det, pose_det = det_mod.build_detectors()
        frame_detector = det_mod.FrameDetector(
            face_det,
            pose_det,
            reading_mode=False,
            threshold_ear=repo_config.EAR_THRESHOLD,
        )
        scorer = score_mod.FocusScorer()
        bridge = FrameDetectorBridge(frame_detector, scorer)
        logger.info("已加载 A 线真实算法: FrameDetector + FocusScorer")
        return AlgorithmAdapter(
            bridge.analyze,
            name="algorithm.detector.FrameDetector+FocusScorer",
            is_mock=False,
            reset_fn=bridge.reset,
            close_fn=bridge.close,
        )

    return build_adapter_from_module(det_mod, "algorithm.detector")


def load_analyzer(*, force_mock: bool = False) -> AlgorithmAdapter:
    """按优先级加载算法：A 线真实检测器 > 通用兼容入口 > MockAnalyzer。"""
    if not force_mock:
        try:
            adapter = _try_load_repo_a_line()
            if adapter is not None:
                return adapter
        except ModuleNotFoundError as exc:
            logger.warning(
                "【MOCK 模式】加载 A 线 algorithm.detector 时缺少依赖 %r，已降级为 MockAnalyzer。",
                exc.name,
            )
        except Exception as exc:
            logger.exception("【MOCK 模式】加载 A 线 algorithm.detector 失败（%s），已降级为 MockAnalyzer。", exc)
    else:
        logger.warning("【MOCK 模式】已通过配置强制启用 MockAnalyzer 假数据。")

    mock = MockAnalyzer()
    return AlgorithmAdapter(mock.analyze, name=mock.name, is_mock=True)
