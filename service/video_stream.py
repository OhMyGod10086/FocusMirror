"""后台视频采集、算法推理、MJPEG 推流与个体 EAR 校准服务。

与仓库 A/C 线联调要点：
1. 采集和推理单独开一个后台线程跑，不看视频画面时 SSE 也能照常推；
2. 连续读取失败达到阈值（默认 30 帧）自动 release 并重开摄像头，无摄像头/无 OpenCV 自动降级占位图；
3. 暂时记一下刚发生的眨眼/低头，下一次推 SSE 时只发一次，
   持续离座（away）每秒持续推送，对齐 C 线 `static/FRONTEND.md`；
4. 真实摄像头帧上叠加清晰英文 ASCII 状态与 EAR（避免 OpenCV putText 中文乱码），不改动 A 线源码。
"""

from __future__ import annotations

import io
import logging
import threading
import time
from typing import Any, Iterator

from config import VALID_CALIBRATION_PHASES, Config
from service.algorithm_adapter import AlgorithmAdapter, load_analyzer
from service.db import Database
from service.session import SessionService
from service.state import AppState, now_iso

logger = logging.getLogger(__name__)

try:
    import cv2  # type: ignore
except ImportError:
    cv2 = None

try:
    from PIL import Image, ImageDraw  # type: ignore
except ImportError:
    Image = None
    ImageDraw = None


class VideoStreamService:
    """后台视频采集与状态驱动引擎。"""

    def __init__(
        self,
        config: Config,
        state: AppState,
        db: Database,
        session_service: SessionService,
        analyzer: AlgorithmAdapter | None = None,
    ) -> None:
        self._config = config
        self._state = state
        self._db = db
        self._session_service = session_service
        self._analyzer = analyzer

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()

        self._frame_cond = threading.Condition()
        self._latest_jpeg: bytes = b""
        self._frame_seq: int = 0
        self._mjpeg_viewers: int = 0
        self._actual_fps: float = 0.0
        self._last_loop_mono: float | None = None

        # 暂时记一下刚发生的眨眼/低头，以及上一次的会话 ID（换新会话时清空评分记录）
        self._latch_lock = threading.Lock()
        self._latched_event: str | None = None
        self._last_sse_continuous_state: str | None = None
        self._last_seen_session_id: int | None = None

        self._cap: Any = None
        self._consecutive_failures: int = 0
        self._next_reopen_mono: float = 0.0

    # ------------------------------------------------------------------
    # 启动与停止
    # ------------------------------------------------------------------
    def start(self) -> None:
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._analyzer is None:
                self._analyzer = load_analyzer(force_mock=self._config.force_mock)
            self._state.set_algorithm_info(self._analyzer.name, self._analyzer.is_mock)
            self._publish_jpeg(self._render_placeholder_jpeg("FocusMirror initializing..."))

            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="FocusMirror-CaptureWorker",
                daemon=True,
            )
            self._thread.start()
            logger.info("后台采集线程已启动 (fps=%d, mock=%s)", self._config.target_fps, self._analyzer.is_mock)

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._state.cancel_calibration()
        with self._frame_cond:
            self._frame_cond.notify_all()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._release_camera()
        if self._analyzer is not None:
            try:
                self._analyzer.close()
            except Exception as exc:
                logger.warning("关闭算法资源时忽略异常: %s", exc)
        self._session_service.flush_score_series()
        logger.info("后台采集线程已安全停止")

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------
    # 个体 EAR 中值校准
    # ------------------------------------------------------------------
    def calibrate(self, phase: str) -> dict[str, Any]:
        if phase not in VALID_CALIBRATION_PHASES:
            raise ValueError(f"phase 非法: {phase!r}，仅允许 'open' 或 'close'")
        done_event = self._state.start_calibration(phase, target_frames=self._config.calibration_frames)
        finished = done_event.wait(timeout=self._config.calibration_timeout_sec)
        result = self._state.finish_calibration_result()
        if not finished or not result["done"]:
            raise TimeoutError(
                f"校准超时：在 {self._config.calibration_timeout_sec:.0f}s 内仅采集到 "
                f"{result['collected']}/{result['target']} 帧有效 EAR 数据"
            )
        # 两阶段数值正常时保存到本地，下次启动自动沿用
        open_ear = result.get("open_ear")
        close_ear = result.get("close_ear")
        should_save = (
            (open_ear is not None and close_ear is not None and open_ear - close_ear >= 0.02)
            or (open_ear is None) != (close_ear is None)
        )
        if should_save:
            try:
                self._db.save_calibration(
                    open_ear=open_ear,
                    close_ear=close_ear,
                    threshold_ear=result["threshold_ear"],
                )
            except OSError as exc:
                logger.warning("保存校准记录失败: %s", exc)
        logger.info(
            "校准完成: phase=%s, median_ear=%s, threshold_ear=%s",
            phase,
            result["median_ear"],
            result["threshold_ear"],
        )
        return {"threshold_ear": result["threshold_ear"]}

    # ------------------------------------------------------------------
    # MJPEG 视频流
    # ------------------------------------------------------------------
    def get_latest_jpeg(self) -> bytes:
        with self._frame_cond:
            return self._latest_jpeg

    def mjpeg_viewer_count(self) -> int:
        with self._frame_cond:
            return self._mjpeg_viewers

    def mjpeg_generator(self) -> Iterator[bytes]:
        with self._frame_cond:
            self._mjpeg_viewers += 1
        last_seq = -1
        try:
            while not self._stop_event.is_set():
                with self._frame_cond:
                    if self._frame_seq == last_seq:
                        self._frame_cond.wait(timeout=1.0)
                    if self._stop_event.is_set():
                        break
                    if self._frame_seq == last_seq or not self._latest_jpeg:
                        continue
                    frame_bytes = self._latest_jpeg
                    last_seq = self._frame_seq
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(frame_bytes)}\r\n\r\n".encode("ascii")
                    + frame_bytes
                    + b"\r\n"
                )
        finally:
            with self._frame_cond:
                self._mjpeg_viewers = max(0, self._mjpeg_viewers - 1)

    def _publish_jpeg(self, jpeg_bytes: bytes) -> None:
        if not jpeg_bytes:
            return
        with self._frame_cond:
            self._latest_jpeg = jpeg_bytes
            self._frame_seq += 1
            self._frame_cond.notify_all()

    # ------------------------------------------------------------------
    # 摄像头打开与断线重连
    # ------------------------------------------------------------------
    def _open_camera(self) -> None:
        if self._config.disable_camera or cv2 is None:
            self._state.set_camera_status("mock" if self._config.disable_camera else "fallback")
            return
        try:
            cap = cv2.VideoCapture(self._config.camera_index)
            if not cap or not cap.isOpened():
                if cap:
                    cap.release()
                self._cap = None
                self._state.set_camera_status("fallback")
                self._next_reopen_mono = time.monotonic() + self._config.camera_reopen_interval_sec
                logger.warning(
                    "无法打开摄像头 #%d，已降级为占位画面，稍后自动重试"
                    "（macOS 若未弹权限框，可加 OPENCV_AVFOUNDATION_SKIP_AUTH=1 并在系统设置授予摄像头权限）",
                    self._config.camera_index,
                )
                return
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._config.frame_width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._config.frame_height)
            cap.set(cv2.CAP_PROP_FPS, self._config.target_fps)
            self._cap = cap
            self._consecutive_failures = 0
            self._state.set_camera_status("ok")
            logger.info("摄像头 #%d 已连接", self._config.camera_index)
        except Exception as exc:
            self._cap = None
            self._state.set_camera_status("fallback")
            self._next_reopen_mono = time.monotonic() + self._config.camera_reopen_interval_sec
            logger.warning("打开摄像头异常 (%s)，已降级为占位画面", exc)

    def _release_camera(self) -> None:
        cap = self._cap
        self._cap = None
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass

    def _read_frame(self) -> Any | None:
        if self._config.disable_camera or cv2 is None:
            return None
        now_mono = time.monotonic()
        if self._cap is None:
            if now_mono >= self._next_reopen_mono:
                self._open_camera()
            if self._cap is None:
                return None
        try:
            ok, frame = self._cap.read()
        except Exception as exc:
            logger.warning("读取摄像头帧异常: %s", exc)
            ok, frame = False, None

        if ok and frame is not None:
            self._consecutive_failures = 0
            self._state.set_camera_status("ok")
            return frame

        self._consecutive_failures += 1
        if self._consecutive_failures >= self._config.camera_fail_reopen_threshold:
            logger.warning("摄像头连续 %d 帧读取失败，正在释放并重开设备", self._consecutive_failures)
            self._release_camera()
            self._consecutive_failures = 0
            self._next_reopen_mono = now_mono + self._config.camera_reopen_interval_sec
            self._state.set_camera_status("fallback")
        return None

    # ------------------------------------------------------------------
    # 图像叠加、编码与占位帧
    # ------------------------------------------------------------------
    def _draw_safe_overlay(self, frame: Any) -> Any:
        """在真实画面上叠加 ASCII 状态文字，避免 OpenCV putText 中文问号。"""
        assert cv2 is not None
        snap = self._state.snapshot()
        label = snap.event or "normal"
        color = (34, 197, 94) if snap.event is None else (0, 165, 255)
        if snap.event == "away":
            color = (0, 0, 255)
        cv2.putText(frame, f"Status: {label}", (18, 34), cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2, cv2.LINE_AA)
        ear_txt = f"{snap.ear:.3f}" if snap.ear is not None else "--"
        fps_txt = f"{self._actual_fps:.1f}" if self._actual_fps > 0 else "--"
        cv2.putText(
            frame,
            f"EAR: {ear_txt} | TH: {snap.threshold_ear:.3f} | Score: {snap.focus_score} | {fps_txt} fps",
            (18, 66),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.56,
            (255, 255, 255),
            2,
            cv2.LINE_AA,
        )
        cal = self._state.get_calibration_progress()
        if cal is not None:
            cv2.putText(
                frame,
                f"Calibrating {cal['phase']}: {cal['collected']}/{cal['target']}",
                (18, 98),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                (0, 215, 255),
                2,
                cv2.LINE_AA,
            )
        return frame

    def _encode_cv_frame(self, frame: Any) -> bytes:
        assert cv2 is not None
        ok, buf = cv2.imencode(
            ".jpg",
            frame,
            [int(cv2.IMWRITE_JPEG_QUALITY), int(self._config.jpeg_quality)],
        )
        return buf.tobytes() if ok else b""

    def _render_placeholder_jpeg(self, subtitle: str | None = None) -> bytes:
        snap = self._state.snapshot()
        w, h = self._config.frame_width, self._config.frame_height
        mode_tag = "READING" if snap.mode == "reading" else "NORMAL"
        status_line = subtitle or (
            "MOCK CAMERA PREVIEW" if snap.camera_status == "mock" else "CAMERA STANDBY / FALLBACK"
        )
        score_line = f"Score {snap.focus_score}  |  Mode {mode_tag}  |  {now_iso()}"

        if cv2 is not None:
            import numpy as np  # type: ignore

            img = np.full((h, w, 3), (244, 246, 248), dtype=np.uint8)
            cv2.rectangle(img, (0, 0), (w, 56), (25, 36, 48), thickness=-1)
            cv2.circle(img, (32, 28), 8, (150, 184, 20), thickness=-1)
            cv2.putText(img, "FocusMirror Preview", (52, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (255, 255, 255), 2, cv2.LINE_AA)
            cv2.rectangle(img, (48, h // 2 - 58), (w - 48, h // 2 + 58), (225, 232, 238), thickness=2)
            cv2.putText(img, status_line, (76, h // 2 - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (45, 58, 72), 2, cv2.LINE_AA)
            cv2.putText(img, score_line, (76, h // 2 + 28), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (100, 116, 130), 1, cv2.LINE_AA)
            return self._encode_cv_frame(img)

        if Image is not None and ImageDraw is not None:
            img = Image.new("RGB", (w, h), (244, 246, 249))
            draw = ImageDraw.Draw(img)
            draw.rectangle([0, 0, w, 56], fill=(15, 23, 42))
            draw.ellipse([24, 20, 40, 36], fill=(20, 184, 166))
            draw.text((52, 22), "FocusMirror Live Preview", fill=(255, 255, 255))
            cx, cy = w // 2, h // 2
            radius = 58 + (4 if (int(time.monotonic() * 2) % 2 == 0) else 0)
            draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], outline=(20, 184, 166), width=3)
            draw.ellipse([cx - 34, cy - 34, cx + 34, cy + 34], fill=(204, 251, 241), outline=(13, 148, 136), width=2)
            draw.text((48, h - 106), status_line, fill=(30, 41, 59))
            draw.text((48, h - 78), score_line, fill=(100, 116, 139))
            draw.text((48, h - 50), f"Algorithm: {'MOCK' if snap.is_mock else snap.algorithm_name}", fill=(100, 116, 139))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=self._config.jpeg_quality)
            return buf.getvalue()

        return (
            b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00"
            b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t"
            b"\x08\n\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a"
            b"\x1f\x1e\x1d\x1a\x1c\x1c $.' \",#\x1c\x1c(7),01444\x1f'9=82<.342"
            b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
            b"\xff\xc4\x00\x14\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00"
            b"\x00\x00\x00\x00\x00\x00\x08\xff\xc4\x00\x14\x10\x01\x00\x00"
            b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
            b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xd2\xcf \xff\xd9"
        )

    # ------------------------------------------------------------------
    # 事件去重与主循环
    # ------------------------------------------------------------------
    def _record_sse_edge(self, event: str | None) -> None:
        """blink 和 head_down 只记刚开始那一次，免得 C 线按秒重复计数。"""
        with self._latch_lock:
            if event == "blink":
                self._latched_event = "blink"
                self._last_sse_continuous_state = None
            elif event == "head_down":
                if self._last_sse_continuous_state != "head_down":
                    self._last_sse_continuous_state = "head_down"
                    if self._latched_event is None:
                        self._latched_event = "head_down"
            elif event == "away":
                self._last_sse_continuous_state = "away"
                self._latched_event = None
            else:
                self._last_sse_continuous_state = None

    def _consume_latched_event(self) -> str | None:
        with self._latch_lock:
            val = self._latched_event
            self._latched_event = None
            return val

    def _run_loop(self) -> None:
        frame_interval = 1.0 / float(self._config.target_fps)
        next_sse_mono = time.monotonic()
        next_flush_mono = time.monotonic() + self._config.score_series_flush_interval_sec

        self._open_camera()

        while not self._stop_event.is_set():
            loop_start = time.monotonic()
            if self._last_loop_mono is not None:
                dt = loop_start - self._last_loop_mono
                if dt > 0:
                    inst_fps = 1.0 / dt
                    self._actual_fps = inst_fps if self._actual_fps == 0 else (self._actual_fps * 0.8 + inst_fps * 0.2)
            self._last_loop_mono = loop_start
            frame = self._read_frame()

            try:
                assert self._analyzer is not None
                cur_sid = self._state.snapshot().session_id
                if cur_sid is not None and cur_sid != self._last_seen_session_id:
                    self._analyzer.reset()
                    with self._latch_lock:
                        self._latched_event = None
                        self._last_sse_continuous_state = None
                self._last_seen_session_id = cur_sid

                ctx = self._state.get_algorithm_context()
                result = self._analyzer.analyze(frame, ctx)
                self._record_sse_edge(result.event)
                db_event = self._state.apply_analysis_result(
                    focus_score=result.focus_score,
                    event=result.event,
                    ear=result.ear,
                    value=result.value,
                    ts=now_iso(),
                )
                if db_event is not None:
                    self._db.record_event(
                        session_id=db_event["session_id"],
                        event_type=db_event["type"],
                        ts=db_event["ts"],
                        value=db_event["value"],
                    )
            except Exception as exc:
                logger.exception("单帧算法分析异常，已跳过本帧: %s", exc)

            # 没人看视频画面时跳过 JPEG 编码，省点 CPU
            if self.mjpeg_viewer_count() > 0:
                try:
                    if frame is not None and cv2 is not None:
                        jpeg_bytes = self._encode_cv_frame(self._draw_safe_overlay(frame.copy()))
                    else:
                        jpeg_bytes = self._render_placeholder_jpeg()
                    self._publish_jpeg(jpeg_bytes)
                except Exception as exc:
                    logger.warning("生成 JPEG 帧异常: %s", exc)

            now_mono = time.monotonic()
            if now_mono >= next_sse_mono:
                latched = self._consume_latched_event()
                self._session_service.publish_sse_tick(latched_event=latched)
                next_sse_mono += self._config.sse_interval_sec
                if next_sse_mono < now_mono:
                    next_sse_mono = now_mono + self._config.sse_interval_sec

            if now_mono >= next_flush_mono:
                try:
                    self._session_service.flush_score_series()
                except Exception as exc:
                    logger.warning("定期保存评分曲线失败: %s", exc)
                next_flush_mono = now_mono + self._config.score_series_flush_interval_sec

            elapsed = time.monotonic() - loop_start
            sleep_sec = frame_interval - elapsed
            if sleep_sec > 0:
                self._stop_event.wait(timeout=sleep_sec)
