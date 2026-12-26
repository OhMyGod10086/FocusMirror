"""FocusMirror B 线后端自测脚本。

用法：
    python -m service.selftest
    python -m service.selftest --url http://127.0.0.1:5000
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
from typing import Any, Callable

from algorithm.focus_score import FocusScorer
from config import MAX_DURATION_MIN, load_config
from service.algorithm_adapter import (
    AlgorithmAdapter,
    FrameDetectorBridge,
    NormalizedResult,
    build_adapter_from_module,
    normalize_result,
)
from service.db import Database
from service.event_bus import SSE_REQUIRED_KEYS, EventBus, format_sse_message, validate_sse_payload
from service.session import NoActiveSessionError, SessionService
from service.state import AppState
from service.video_stream import VideoStreamService


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _run_case(name: str, fn: Callable[[], None], results: list[tuple[str, bool, str]]) -> None:
    try:
        fn()
        results.append((name, True, "PASS"))
        print(f"  [PASS] {name}")
    except Exception as exc:
        results.append((name, False, str(exc)))
        print(f"  [FAIL] {name}: {exc}")


# ======================================================================
# 1. 核心服务层 + A 线桥接 + C 线 SSE 语义测试
# ======================================================================
def run_core_tests() -> list[tuple[str, bool, str]]:
    print("=== 核心服务层与 A/C 线对接单元测试 ===")
    results: list[tuple[str, bool, str]] = []

    def test_db_schema_and_zombie_cleanup() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config({"data_dir": tmp, "db_path": f"{tmp}/fm.db", "score_series_dir": f"{tmp}/scores"})
            db = Database(cfg)
            db.init_db()
            conn = sqlite3.connect(str(cfg.db_path))
            try:
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                }
            finally:
                conn.close()
            assert tables == {"sessions", "events"}, f"意外表集合: {tables}"

            sid = db.create_session("2026-12-21T09:00:00", 25)
            db.save_score_series(sid, [{"t": 0, "score": 90}, {"t": 10, "score": 80}])
            assert db.init_db() == 1
            report = db.get_report(sid)
            assert report is not None and report["avg_score"] == 85.0
            assert len(report["score_series"]) == 2

    def test_away_pause_resume_and_duration_limit() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = _FakeClock()
            cfg = load_config({"data_dir": tmp, "db_path": f"{tmp}/fm.db", "score_series_dir": f"{tmp}/scores"})
            assert cfg.max_duration_min == MAX_DURATION_MIN == 180
            db = Database(cfg)
            db.init_db()
            state = AppState(cfg, clock=clock)
            bus = EventBus()
            svc = SessionService(cfg, state, db, bus)

            try:
                svc.start_session(181)
                raise AssertionError("超过 180 分钟必须抛出 ValueError")
            except ValueError:
                pass

            start = svc.start_session(1)
            sid = start["session_id"]
            clock.advance(10.0)
            assert state.snapshot().remaining_sec == 50

            db_events = []
            for idx in range(10):
                if idx > 0:
                    clock.advance(1.0)
                ev = state.apply_analysis_result(focus_score=70, event="away", ear=None, value=1.0)
                if ev:
                    db_events.append(ev)
                    db.record_event(ev["session_id"], ev["type"], ev["ts"], ev["value"])
            assert len(db_events) == 1 and db_events[0]["type"] == "away"
            assert state.snapshot().paused is True
            assert state.snapshot().remaining_sec == 50

            state.apply_analysis_result(focus_score=88, event=None, ear=0.31, value=0.31)
            assert state.snapshot().paused is False
            clock.advance(5.0)
            assert state.snapshot().remaining_sec == 45

            hd_count = 0
            for _ in range(5):
                ev = state.apply_analysis_result(focus_score=82, event="head_down", ear=0.29, value=24.5)
                if ev:
                    hd_count += 1
                    db.record_event(ev["session_id"], ev["type"], ev["ts"], ev["value"])
            assert hd_count == 1

            blink_events = []
            for step in (0.0, 0.1, 0.2, 0.4):
                clock.advance(step)
                ev = state.apply_analysis_result(focus_score=86, event="blink", ear=0.14, value=0.14)
                if ev:
                    blink_events.append(ev)
                    db.record_event(ev["session_id"], ev["type"], ev["ts"], ev["value"])
            assert len(blink_events) == 2

            stopped = svc.stop_session()
            assert stopped["summary"]["away_count"] == 1
            assert stopped["summary"]["head_down_count"] == 1
            assert stopped["summary"]["blink_count"] == 2
            report = db.get_report(sid)
            assert report is not None and len(report["events"]) == 4

    def test_a_line_bridge_with_real_focus_scorer() -> None:
        """验证 FrameDetectorBridge 和 FocusScorer 配合：避免持续离座/低头重复扣分、新会话清空记录、退出关闭检测器。"""

        class CloseableDetector:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class StubFrameDetector:
            def __init__(self) -> None:
                self.reading_mode = False
                self.threshold_ear = 0.25
                self.face_det = CloseableDetector()
                self.pose_det = CloseableDetector()
                self.next_result: dict[str, Any] = {"event": None, "ear": 0.30, "pitch": 5.0, "away": False}

            def set_reading_mode(self, enabled: bool) -> None:
                self.reading_mode = enabled

            def set_threshold(self, value: float) -> None:
                self.threshold_ear = value

            def process(self, _frame: Any) -> dict[str, Any]:
                return dict(self.next_result)

        fake_clock = _FakeClock()
        det = StubFrameDetector()
        bridge = FrameDetectorBridge(det, FocusScorer(), blink_cooldown_sec=0.35, clock=fake_clock)

        # 无帧降级不会调用 process()，分数保持 100
        r_none = bridge.analyze(None, {"mode": "normal", "threshold_ear": 0.21})
        assert r_none.focus_score == 100 and r_none.event is None
        assert det.threshold_ear == 0.21 and det.reading_mode is False

        # 连续 15 帧离座：只能计入 1 次扣分（100 - 15 = 85），绝不能跌到 0！
        det.next_result = {"event": "away", "ear": None, "pitch": None, "away": True}
        last_away = None
        for _ in range(15):
            last_away = bridge.analyze(object(), {"mode": "normal", "threshold_ear": 0.21})
        assert last_away is not None and last_away.event == "away" and last_away.focus_score == 85, (
            f"持续离座不应重复扣分，期望 85，实际 {last_away}"
        )

        # 连续 15 帧低头（阅读模式）：不扣分（仍为 85），切回常规模式也只扣一次（82）
        det.next_result = {"event": "head_down", "ear": 0.29, "pitch": 26.5, "away": False}
        last_hd_read = None
        for _ in range(15):
            last_hd_read = bridge.analyze(object(), {"mode": "reading", "threshold_ear": 0.21})
        assert det.reading_mode is True and last_hd_read is not None and last_hd_read.value == 26.5
        assert last_hd_read.focus_score == 85

        det.next_result = {"event": None, "ear": 0.30, "pitch": 4.0, "away": False}
        r_norm = bridge.analyze(object(), {"mode": "normal", "threshold_ear": 0.21})
        assert r_norm.focus_score == 82, f"期望仅扣一次低头（82），实际 {r_norm.focus_score}"

        # 新会话重置评分窗口 -> 分数立刻回到 100
        bridge.reset()
        r_after_reset = bridge.analyze(None, {"mode": "normal", "threshold_ear": 0.21})
        assert r_after_reset.focus_score == 100

        # 退出时关闭 face_det / pose_det
        bridge.close()
        assert det.face_det.closed is True and det.pose_det.closed is True

    def test_c_line_sse_edge_semantics() -> None:
        """验证 SSE 推送规则：away 持续每秒推送，head_down/blink 只推一次。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config({"data_dir": tmp, "db_path": f"{tmp}/fm.db", "score_series_dir": f"{tmp}/scores"})
            db = Database(cfg)
            db.init_db()
            state = AppState(cfg)
            bus = EventBus()
            svc = SessionService(cfg, state, db, bus)
            stream = VideoStreamService(cfg, state, db, svc)

            with bus.subscribe() as sub:
                # 连续 3 帧 head_down 只应在第一拍发 head_down
                stream._record_sse_edge("head_down")
                stream._record_sse_edge("head_down")
                stream._record_sse_edge("head_down")
                svc.publish_sse_tick(latched_event=stream._consume_latched_event())
                svc.publish_sse_tick(latched_event=stream._consume_latched_event())
                assert sub.get_nowait()["event"] == "head_down"
                assert sub.get_nowait()["event"] is None

                # 离座期间每秒持续发 away
                state.apply_analysis_result(focus_score=70, event="away", ear=None, value=1.0)
                stream._record_sse_edge("away")
                svc.publish_sse_tick(latched_event=stream._consume_latched_event())
                svc.publish_sse_tick(latched_event=stream._consume_latched_event())
                assert sub.get_nowait()["event"] == "away"
                assert sub.get_nowait()["event"] == "away"

    def test_ear_median_calibration_and_lockout() -> None:
        cfg = load_config({"calibration_frames": 5})
        state = AppState(cfg)

        ev_open = state.start_calibration("open", target_frames=5)
        for bad in (None, math.nan, math.inf, -0.2, 1.5, 0.0):
            assert state.feed_calibration_sample(bad) is False
        for val in (0.32, 0.32, 0.32, 0.31, 0.10):
            state.feed_calibration_sample(val)
        assert ev_open.is_set()
        assert state.feed_calibration_sample(0.95) is False
        assert state.finish_calibration_result()["median_ear"] == 0.32

        ev_close = state.start_calibration("close", target_frames=5)
        for val in (0.08, 0.08, 0.09, 0.07, 0.08):
            state.feed_calibration_sample(val)
        assert ev_close.is_set()
        assert state.feed_calibration_sample(0.50) is False
        res_close = state.finish_calibration_result()
        assert res_close["median_ear"] == 0.08 and res_close["threshold_ear"] == 0.2

    def test_algorithm_adapter_compatibility() -> None:
        m1 = types.SimpleNamespace(
            analyze=lambda frame, st: {"focus_score": 120, "event": "blink", "ear": 0.15, "value": 0.15}
        )
        r1 = build_adapter_from_module(m1, "m1").analyze(None, {})
        assert r1.focus_score == 100 and r1.event == "blink"

        m2 = types.SimpleNamespace(
            detect=lambda frame: {"focus_score": -5, "events": ["blink", "away"], "ear": math.nan}
        )
        r2 = build_adapter_from_module(m2, "m2").analyze(None, {})
        assert r2.focus_score == 0 and r2.event == "away" and r2.ear is None

        r3 = normalize_result({"focus_score": 77, "event": "sleepy", "ear": 0.22})
        assert r3.event is None and r3.focus_score == 77

        # 回归：底层已返回 NormalizedResult 时，AlgorithmAdapter 不得二次包装，
        # 否则 ear/event/score 会被 normalize_result 当成非法输入全部回退成默认值。
        def returning_normalized(frame, state=None):
            return NormalizedResult(focus_score=88, event="blink", ear=0.33, value=0.33)

        a = AlgorithmAdapter(returning_normalized, name="normalized", is_mock=False)
        r4 = a.analyze(None, {})
        assert r4.focus_score == 88 and r4.event == "blink" and abs(r4.ear - 0.33) < 1e-6, (
            "AlgorithmAdapter 不应二次包装 NormalizedResult，实际: %r" % (r4,)
        )

    def test_calibration_persistence_and_guard() -> None:
        """验证校准结果可保存/恢复，以及睁闭眼太接近时不会把阈值改歪。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                {
                    "data_dir": tmp,
                    "db_path": f"{tmp}/fm.db",
                    "score_series_dir": f"{tmp}/scores",
                    "calibration_frames": 5,
                }
            )
            db = Database(cfg)
            db.init_db()
            state = AppState(cfg)

            # 正常校准：睁眼 0.34 / 闭眼 0.14 -> 阈值 0.24
            state.start_calibration("open", target_frames=5)
            for _ in range(5):
                state.feed_calibration_sample(0.34)
            state.start_calibration("close", target_frames=5)
            for _ in range(5):
                state.feed_calibration_sample(0.14)
            res = state.finish_calibration_result()
            assert res["threshold_ear"] == 0.24
            db.save_calibration(
                open_ear=res["open_ear"],
                close_ear=res["close_ear"],
                threshold_ear=res["threshold_ear"],
            )

            # 新实例启动后能自动恢复
            loaded = db.load_calibration()
            assert loaded is not None and loaded["threshold_ear"] == 0.24
            state2 = AppState(cfg)
            assert state2.restore_calibration(
                open_ear=loaded["open_ear"],
                close_ear=loaded["close_ear"],
                threshold_ear=loaded["threshold_ear"],
            )
            assert state2.get_threshold_ear() == 0.24

            # 防呆：闭眼时忘了闭眼（0.33 与 0.34 太接近），应保留原阈值 0.24
            state2.start_calibration("close", target_frames=5)
            for _ in range(5):
                state2.feed_calibration_sample(0.33)
            assert state2.get_threshold_ear() == 0.24

    def test_event_bus_and_worker_mock() -> None:
        bus = EventBus(max_queue_size=2)
        p1 = {"focus_score": 90, "event": None, "remaining_sec": 100, "mode": "normal", "ts": "2026-12-21T12:00:00"}
        p2 = {"focus_score": 88, "event": "blink", "remaining_sec": 99, "mode": "normal", "ts": "2026-12-21T12:00:01"}
        p3 = {"focus_score": 86, "event": None, "remaining_sec": 98, "mode": "reading", "ts": "2026-12-21T12:00:02"}
        validate_sse_payload(p1)
        assert format_sse_message(p1).endswith("\n\n")
        with bus.subscribe() as q1, bus.subscribe() as q2:
            bus.publish(p1)
            bus.publish(p2)
            bus.publish(p3)
            assert q1.get_nowait()["ts"] == p2["ts"]
            assert q2.get_nowait()["ts"] == p2["ts"]

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                {
                    "data_dir": tmp,
                    "db_path": f"{tmp}/fm.db",
                    "score_series_dir": f"{tmp}/scores",
                    "force_mock": True,
                    "disable_camera": True,
                    "target_fps": 20,
                    "sse_interval_sec": 0.25,
                    "calibration_frames": 5,
                    "calibration_timeout_sec": 4.0,
                }
            )
            db = Database(cfg)
            db.init_db()
            state = AppState(cfg)
            svc = SessionService(cfg, state, db, bus)
            stream = VideoStreamService(cfg, state, db, svc)
            try:
                with bus.subscribe() as sub:
                    stream.start()
                    msg = sub.get(timeout=2.0)
                    assert set(msg.keys()) == SSE_REQUIRED_KEYS
                    assert stream.get_latest_jpeg().startswith(b"\xff\xd8")
                    cal = stream.calibrate("open")
                    assert 0.1 < cal["threshold_ear"] < 0.4
                    try:
                        svc.stop_session()
                        raise AssertionError("无活跃会话时 stop 应抛出 NoActiveSessionError")
                    except NoActiveSessionError:
                        pass
            finally:
                stream.stop()

    _run_case("SQLite 两表结构校验与清理未正常结束的会话", test_db_schema_and_zombie_cleanup, results)
    _run_case("离座暂停/恢复、事件去重与 180 分钟上限", test_away_pause_resume_and_duration_limit, results)
    _run_case("A 线真实 FocusScorer 与 FrameDetectorBridge 联动", test_a_line_bridge_with_real_focus_scorer, results)
    _run_case("C 线 SSE 规则（away 持续、head_down 只推一次）", test_c_line_sse_edge_semantics, results)
    _run_case("EAR 中值校准、异常帧过滤与完成锁定", test_ear_median_calibration_and_lockout, results)
    _run_case("EAR 校准结果保存恢复与防呆检查", test_calibration_persistence_and_guard, results)
    _run_case("通用算法签名与返回格式兼容", test_algorithm_adapter_compatibility, results)
    _run_case("EventBus 队列满时丢旧消息与后台 Mock 线程", test_event_bus_and_worker_mock, results)
    return results


# ======================================================================
# 2. HTTP 接口测试
# ======================================================================
def _http_json(url: str, method: str = "GET", body: dict[str, Any] | None = None) -> tuple[int, Any]:
    data = None
    headers: dict[str, str] = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def run_http_tests(base_url: str) -> list[tuple[str, bool, str]]:
    print(f"=== HTTP 接口测试 ({base_url}) ===")
    results: list[tuple[str, bool, str]] = []
    base = base_url.rstrip("/")

    def test_frontend_and_demo() -> None:
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200 and "focus-score" in html and "FocusMirror" in html
        for path in ("/demo", "/demo/style.css", "/demo/app.js"):
            with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                assert resp.status == 200 and len(resp.read()) > 100

    def test_invalid_params_400_and_404() -> None:
        for bad in ({"duration_min": -3}, {"duration_min": 181}):
            code, _ = _http_json(f"{base}/api/session/start", "POST", bad)
            assert code == 400
        code, _ = _http_json(f"{base}/api/mode", "POST", {"mode": "sleep"})
        assert code == 400
        code, _ = _http_json(f"{base}/api/calibrate", "POST", {"phase": "half"})
        assert code == 400
        code, _ = _http_json(f"{base}/api/report/999999", "GET")
        assert code == 404

    def test_full_session_flow() -> None:
        code, mode_res = _http_json(f"{base}/api/mode", "POST", {"mode": "reading"})
        assert code == 200 and mode_res == {"mode": "reading", "ok": True}

        code, start_res = _http_json(f"{base}/api/session/start", "POST", {"duration_min": 5})
        assert code == 200 and isinstance(start_res["session_id"], int)
        sid = start_res["session_id"]

        time.sleep(1.0)
        code, stop_res = _http_json(f"{base}/api/session/stop", "POST")
        assert code == 200 and "ended_at" in stop_res and "avg_score" in stop_res

        code, report = _http_json(f"{base}/api/report/{sid}", "GET")
        assert code == 200 and report["session_id"] == sid

        code, hist = _http_json(f"{base}/api/history", "GET")
        assert code == 200 and any(h["id"] == sid for h in hist)

        _http_json(f"{base}/api/mode", "POST", {"mode": "normal"})

    def test_mjpeg_and_dual_sse() -> None:
        with urllib.request.urlopen(f"{base}/api/stream", timeout=5) as resp:
            assert "multipart/x-mixed-replace" in resp.headers.get("Content-Type", "")
            chunk = resp.read(2048)
            assert b"--frame" in chunk and b"\xff\xd8" in chunk

        got: list[dict[str, Any]] = []
        errors: list[Exception] = []

        def reader() -> None:
            try:
                with urllib.request.urlopen(f"{base}/api/events", timeout=5) as resp:
                    for _ in range(10):
                        line = resp.readline().decode("utf-8").strip()
                        if line.startswith("data: "):
                            payload = json.loads(line[6:])
                            validate_sse_payload(payload)
                            got.append(payload)
                            return
            except Exception as exc:
                errors.append(exc)

        t1, t2 = threading.Thread(target=reader), threading.Thread(target=reader)
        t1.start(); t2.start(); t1.join(timeout=6); t2.join(timeout=6)
        assert not errors and len(got) == 2

    def test_calibrate_both_phases() -> None:
        for phase in ("open", "close"):
            code, res = _http_json(f"{base}/api/calibrate", "POST", {"phase": phase})
            assert code == 200 and isinstance(res.get("threshold_ear"), (int, float)) and res["threshold_ear"] > 0

    _run_case("GET / 返回 C 线前端及 /demo 资源可访问", test_frontend_and_demo, results)
    _run_case("非法参数 400 与缺失报告 404（含 181 分钟）", test_invalid_params_400_and_404, results)
    _run_case("会话/模式/报告/历史全链路", test_full_session_flow, results)
    _run_case("MJPEG 流与 SSE 双客户端五字段格式", test_mjpeg_and_dual_sse, results)
    _run_case("/api/calibrate 睁眼与闭眼双阶段", test_calibrate_both_phases, results)
    return results


def _run_embedded_flask_tests() -> list[tuple[str, bool, str]]:
    try:
        from app import create_app
        from werkzeug.serving import make_server
    except ModuleNotFoundError as exc:
        print(f"=== HTTP 端到端测试已跳过（当前环境未安装依赖: {exc.name}）===")
        return []

    with tempfile.TemporaryDirectory() as tmp:
        cfg = load_config(
            {
                "data_dir": tmp,
                "db_path": f"{tmp}/fm.db",
                "score_series_dir": f"{tmp}/scores",
                "force_mock": True,
                "disable_camera": True,
                "target_fps": 20,
                "sse_interval_sec": 0.4,
                "calibration_frames": 5,
                "calibration_timeout_sec": 5.0,
            }
        )
        app = create_app(cfg, start_worker=True)
        server = make_server("127.0.0.1", 0, app, threaded=True)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            return run_http_tests(f"http://127.0.0.1:{port}")
        finally:
            server.shutdown()
            app.extensions["focusmirror"]["shutdown"]()


def main() -> int:
    parser = argparse.ArgumentParser(description="FocusMirror B 线自动化自测")
    parser.add_argument("--url", help="对已运行的服务地址执行 HTTP 端到端测试")
    args = parser.parse_args()

    all_results: list[tuple[str, bool, str]] = []
    if args.url:
        all_results.extend(run_http_tests(args.url))
    else:
        all_results.extend(run_core_tests())
        all_results.extend(_run_embedded_flask_tests())

    passed = sum(1 for _, ok, _ in all_results if ok)
    failed = len(all_results) - passed
    print(f"\n汇总：{passed} PASS / {failed} FAIL")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
