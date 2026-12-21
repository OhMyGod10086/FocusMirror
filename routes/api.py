"""FocusMirror 后端 9 个接口和 /demo 测试页路由。

按 `docs/API.md` 实现：
- GET  /                    -> C 线 static/index.html（未就位时重定向至 /demo）
- GET  /api/stream          -> MJPEG 视频流
- GET  /api/events          -> SSE 事件流（严格五字段）
- POST /api/session/start   -> 开始专注会话
- POST /api/session/stop    -> 结束专注会话
- GET  /api/report/<id>     -> 单次会话报告
- POST /api/calibrate       -> 睁眼/闭眼 EAR 中值校准
- GET  /api/history         -> 最近 N 次会话摘要数组
- POST /api/mode            -> 切换 normal / reading 模式
- GET  /demo                -> B 线独立自测演示页（不占用 C 线 static/）
"""

from __future__ import annotations

import queue
from pathlib import Path
from typing import Any

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    redirect,
    request,
    send_from_directory,
    stream_with_context,
)

from config import Config
from service.event_bus import EventBus, format_sse_message
from service.session import NoActiveSessionError, SessionService
from service.video_stream import VideoStreamService

api_bp = Blueprint("api", __name__)


def _ctx() -> tuple[Config, SessionService, EventBus, VideoStreamService]:
    ext = current_app.extensions["focusmirror"]
    return ext["config"], ext["session_service"], ext["event_bus"], ext["video_stream"]


def _parse_json_object(*, allow_empty: bool = False) -> tuple[dict[str, Any] | None, Response | None]:
    """统一解析 JSON 对象请求体，返回 (data, error_response)。"""
    raw = request.get_data(cache=True)
    if not raw or not raw.strip():
        if allow_empty:
            return {}, None
        return None, (jsonify({"error": "请求体不能为空，需传入合法 JSON 对象"}), 400)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, (jsonify({"error": "请求体必须是合法 JSON 对象"}), 400)
    return data, None


# ----------------------------------------------------------------------
# 1. 页面入口（C 线 static/ 与 B 线独立 /demo）
# ----------------------------------------------------------------------
@api_bp.route("/", methods=["GET"])
def index():
    config, *_ = _ctx()
    index_file = Path(config.static_dir) / "index.html"
    if index_file.is_file():
        return send_from_directory(str(config.static_dir), "index.html")
    # C 线前端尚未合入时，自动跳转至 B 线独立自测演示页
    return redirect("/demo", code=302)


@api_bp.route("/demo", methods=["GET"])
@api_bp.route("/demo/", methods=["GET"])
def demo_index():
    config, *_ = _ctx()
    return send_from_directory(str(config.demo_dir), "index.html")


@api_bp.route("/demo/<path:filename>", methods=["GET"])
def demo_assets(filename: str):
    config, *_ = _ctx()
    return send_from_directory(str(config.demo_dir), filename)


# ----------------------------------------------------------------------
# 2. MJPEG 视频流
# ----------------------------------------------------------------------
@api_bp.route("/api/stream", methods=["GET"])
def video_stream():
    _, _, _, stream_service = _ctx()
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "X-Accel-Buffering": "no",
    }
    return Response(
        stream_with_context(stream_service.mjpeg_generator()),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers=headers,
    )


# ----------------------------------------------------------------------
# 3. SSE 事件流（严格五字段）
# ----------------------------------------------------------------------
@api_bp.route("/api/events", methods=["GET"])
def sse_events():
    config, session_service, event_bus, _ = _ctx()

    def generate():
        # 连接建立瞬间先发一帧当前状态，确保前端立刻完成首屏同步
        yield format_sse_message(session_service.build_sse_payload())
        with event_bus.subscribe() as sub_q:
            while True:
                try:
                    msg = sub_q.get(timeout=config.sse_keepalive_sec)
                except queue.Empty:
                    # 注释心跳不破坏 data 事件结构，防止代理或浏览器超时断开
                    yield ": keepalive\n\n"
                    continue
                if msg is None:
                    break
                yield format_sse_message(msg)

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }
    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream; charset=utf-8",
        headers=headers,
    )


# ----------------------------------------------------------------------
# 4. 开始会话
# ----------------------------------------------------------------------
@api_bp.route("/api/session/start", methods=["POST"])
def session_start():
    config, session_service, _, _ = _ctx()
    data, err = _parse_json_object(allow_empty=True)
    if err is not None:
        return err
    assert data is not None

    duration_min = data.get("duration_min", config.default_duration_min)
    try:
        result = session_service.start_session(duration_min)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result), 200


# ----------------------------------------------------------------------
# 5. 结束会话
# ----------------------------------------------------------------------
@api_bp.route("/api/session/stop", methods=["POST"])
def session_stop():
    _, session_service, _, _ = _ctx()
    try:
        result = session_service.stop_session()
    except NoActiveSessionError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result), 200


# ----------------------------------------------------------------------
# 6. 查询单次报告
# ----------------------------------------------------------------------
@api_bp.route("/api/report/<int:session_id>", methods=["GET"])
def get_report(session_id: int):
    _, session_service, _, _ = _ctx()
    report = session_service.get_report(session_id)
    if report is None:
        return jsonify({"error": f"未找到会话记录: session_id={session_id}"}), 404
    return jsonify(report), 200


# ----------------------------------------------------------------------
# 7. 个体 EAR 中值校准
# ----------------------------------------------------------------------
@api_bp.route("/api/calibrate", methods=["POST"])
def calibrate():
    _, _, _, stream_service = _ctx()
    data, err = _parse_json_object(allow_empty=False)
    if err is not None:
        return err
    assert data is not None

    phase = data.get("phase")
    if not isinstance(phase, str):
        return jsonify({"error": "phase 参数必填，且仅允许 'open' 或 'close'"}), 400
    try:
        result = stream_service.calibrate(phase)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except TimeoutError as exc:
        return jsonify({"error": str(exc)}), 504
    return jsonify(result), 200


# ----------------------------------------------------------------------
# 8. 历史会话摘要
# ----------------------------------------------------------------------
@api_bp.route("/api/history", methods=["GET"])
def history():
    config, session_service, _, _ = _ctx()
    raw_limit = request.args.get("limit")
    limit = config.default_history_limit
    if raw_limit is not None and raw_limit.strip() != "":
        try:
            limit = int(raw_limit)
        except ValueError:
            return jsonify({"error": "limit 查询参数必须是整数"}), 400
        if not (1 <= limit <= config.max_history_limit):
            return jsonify({"error": f"limit 必须在 1 到 {config.max_history_limit} 之间"}), 400
    return jsonify(session_service.get_history(limit=limit)), 200


# ----------------------------------------------------------------------
# 9. 模式切换（normal / reading）
# ----------------------------------------------------------------------
@api_bp.route("/api/mode", methods=["POST"])
def switch_mode():
    _, session_service, _, _ = _ctx()
    data, err = _parse_json_object(allow_empty=False)
    if err is not None:
        return err
    assert data is not None

    mode = data.get("mode")
    if not isinstance(mode, str):
        return jsonify({"error": "mode 参数必填，且仅允许 'normal' 或 'reading'"}), 400
    try:
        result = session_service.set_mode(mode)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result), 200
