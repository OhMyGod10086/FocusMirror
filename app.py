"""FocusMirror Flask 应用入口（应用工厂模式）。

启动方式：
    python app.py

默认访问地址（与 README / static/FRONTEND.md 一致）：
- C 线前端（真实后端模式）：http://127.0.0.1:5000/?mode=live
- B 线测试页面：            http://127.0.0.1:5000/demo

若 macOS 的 AirPlay 接收器占用了 5000 端口，可改用：
    FOCUSMIRROR_PORT=5050 python app.py
"""

from __future__ import annotations

import atexit
import errno
import logging
import signal
import sys
from typing import Any

from flask import Flask, jsonify
from flask_cors import CORS
from werkzeug.exceptions import HTTPException

from config import Config, load_config
from routes.api import api_bp
from service.algorithm_adapter import AlgorithmAdapter
from service.db import Database
from service.event_bus import EventBus
from service.session import SessionService
from service.state import AppState
from service.video_stream import VideoStreamService


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def create_app(
    config: Config | None = None,
    *,
    analyzer: AlgorithmAdapter | None = None,
    start_worker: bool = True,
) -> Flask:
    """创建并装配完整的 FocusMirror Flask 应用实例。"""
    cfg = config or load_config()
    _configure_logging(cfg.log_level)

    app = Flask(
        __name__,
        static_folder=str(cfg.static_dir),
        static_url_path="/static",
    )

    if hasattr(app, "json") and hasattr(app.json, "ensure_ascii"):
        app.json.ensure_ascii = False
    else:
        app.config["JSON_AS_ASCII"] = False

    CORS(app, resources={r"/api/*": {"origins": "*"}})

    state = AppState(cfg)
    db = Database(cfg)
    db.init_db()
    saved_cal = db.load_calibration()
    if saved_cal is not None:
        if state.restore_calibration(
            open_ear=saved_cal.get("open_ear"),
            close_ear=saved_cal.get("close_ear"),
            threshold_ear=saved_cal["threshold_ear"],
        ):
            logging.getLogger(__name__).info(
                "已恢复上次的 EAR 校准阈值: %.4f", state.get_threshold_ear()
            )
    event_bus = EventBus(max_queue_size=cfg.sse_queue_size)
    session_service = SessionService(cfg, state, db, event_bus)
    video_stream = VideoStreamService(cfg, state, db, session_service, analyzer=analyzer)

    app.extensions["focusmirror"] = {
        "config": cfg,
        "state": state,
        "db": db,
        "event_bus": event_bus,
        "session_service": session_service,
        "video_stream": video_stream,
    }

    app.register_blueprint(api_bp)

    @app.errorhandler(HTTPException)
    def handle_http_exception(exc: HTTPException):
        return jsonify({"error": exc.description or exc.name}), exc.code

    @app.errorhandler(Exception)
    def handle_unexpected_exception(exc: Exception):
        app.logger.exception("未捕获的服务端异常: %s", exc)
        return jsonify({"error": "服务器内部错误，请查看后端日志"}), 500

    def shutdown() -> None:
        event_bus.close_all()
        video_stream.stop()

    app.extensions["focusmirror"]["shutdown"] = shutdown

    if start_worker:
        video_stream.start()
        atexit.register(shutdown)

    return app


def _install_signal_handlers(app: Flask) -> None:
    shutdown = app.extensions["focusmirror"]["shutdown"]

    def _handle(signum: int, _frame: Any) -> None:
        logging.getLogger(__name__).info("收到退出信号 (%s)，正在释放资源...", signum)
        shutdown()
        sys.exit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except ValueError:
            pass


if __name__ == "__main__":
    cfg = load_config()
    application = create_app(cfg, start_worker=True)
    _install_signal_handlers(application)
    log = logging.getLogger(__name__)
    log.info("FocusMirror 已启动：")
    log.info("  C 线真实模式页面 -> http://%s:%d/?mode=live", cfg.host, cfg.port)
    log.info("  B 线测试页面     -> http://%s:%d/demo", cfg.host, cfg.port)
    try:
        application.run(
            host=cfg.host,
            port=cfg.port,
            debug=cfg.debug,
            threaded=True,
            use_reloader=False,
        )
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            log.error(
                "端口 %d 已被占用（macOS 上常为 AirPlay 接收器），请改用: FOCUSMIRROR_PORT=5050 python app.py",
                cfg.port,
            )
            sys.exit(1)
        raise
