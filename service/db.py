"""SQLite 数据读写和评分曲线保存。

说明：
1. SQLite 里只建 `sessions` 和 `events` 两张表，字段名和文档一致。
2. 评分曲线另外存成 JSON 文件（先写临时文件再替换，防止写一半损坏），
   重启后报告曲线还在，也不用往数据库里加多余的表。
3. init_db() 会顺便把上次没正常结束的会话补上结束时间。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from config import VALID_EVENTS, Config
from service.state import now_iso

logger = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    duration_min INTEGER NOT NULL,
    avg_score REAL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    type TEXT NOT NULL CHECK(type IN ('blink', 'head_down', 'away')),
    ts TEXT NOT NULL,
    value REAL,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_events_session_id ON events(session_id);
"""


class Database:
    """线程安全的 FocusMirror 持久层封装。"""

    def __init__(self, config: Config) -> None:
        self._db_path: Path = config.db_path
        self._score_dir: Path = config.score_series_dir
        self._calibration_path: Path = config.data_dir / "calibration.json"
        self._lock = threading.RLock()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> int:
        """建表、开 WAL 模式，并清理上次没正常结束的会话。"""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._score_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(_SCHEMA_SQL)
            cur = conn.execute("SELECT id FROM sessions WHERE ended_at IS NULL")
            zombie_ids = [int(row["id"]) for row in cur.fetchall()]
            if zombie_ids:
                ended_at = now_iso()
                for sid in zombie_ids:
                    series = self.load_score_series(sid)
                    avg_score = self._compute_avg_score(series)
                    conn.execute(
                        "UPDATE sessions SET ended_at = ?, avg_score = ? WHERE id = ?",
                        (ended_at, avg_score, sid),
                    )
                logger.warning("已自动结束 %d 条上次没正常退出的会话: %s", len(zombie_ids), zombie_ids)
            return len(zombie_ids)

    # ------------------------------------------------------------------
    # sessions CRUD
    # ------------------------------------------------------------------
    def create_session(self, started_at: str, duration_min: int) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO sessions (started_at, ended_at, duration_min, avg_score) VALUES (?, NULL, ?, NULL)",
                (started_at, int(duration_min)),
            )
            return int(cur.lastrowid)

    def end_session(
        self,
        session_id: int,
        ended_at: str,
        avg_score: float | None,
        score_series: list[dict[str, int]] | None = None,
    ) -> None:
        if score_series is not None:
            self.save_score_series(session_id, score_series)
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE sessions SET ended_at = ?, avg_score = ? WHERE id = ?",
                (ended_at, avg_score, int(session_id)),
            )

    def get_session(self, session_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, started_at, ended_at, duration_min, avg_score FROM sessions WHERE id = ?",
                (int(session_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_history(self, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(100, int(limit)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    s.id,
                    s.started_at,
                    s.ended_at,
                    s.duration_min,
                    s.avg_score,
                    COALESCE(SUM(CASE WHEN e.type = 'blink' THEN 1 ELSE 0 END), 0) AS blink_count,
                    COALESCE(SUM(CASE WHEN e.type = 'head_down' THEN 1 ELSE 0 END), 0) AS head_down_count,
                    COALESCE(SUM(CASE WHEN e.type = 'away' THEN 1 ELSE 0 END), 0) AS away_count
                FROM sessions s
                LEFT JOIN events e ON e.session_id = s.id
                GROUP BY s.id
                ORDER BY s.id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            results = []
            for row in rows:
                item = dict(row)
                item["session_id"] = item["id"]
                results.append(item)
            return results

    # ------------------------------------------------------------------
    # events CRUD
    # ------------------------------------------------------------------
    def record_event(self, session_id: int, event_type: str, ts: str, value: float | None = None) -> int:
        if event_type not in VALID_EVENTS:
            raise ValueError(f"非法事件类型: {event_type!r}，仅允许 {sorted(VALID_EVENTS)}")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO events (session_id, type, ts, value) VALUES (?, ?, ?, ?)",
                (int(session_id), event_type, ts, value),
            )
            return int(cur.lastrowid)

    def get_events(self, session_id: int) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT type, ts, value FROM events WHERE session_id = ? ORDER BY id ASC",
                (int(session_id),),
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # 报告查询与评分曲线保存（先写临时文件再替换）
    # ------------------------------------------------------------------
    def _series_path(self, session_id: int) -> Path:
        return self._score_dir / f"session_{int(session_id)}.json"

    def save_score_series(self, session_id: int, score_series: list[dict[str, int]]) -> None:
        self._score_dir.mkdir(parents=True, exist_ok=True)
        target = self._series_path(session_id)
        tmp = target.with_suffix(".json.tmp")
        payload = json.dumps(score_series, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, target)

    def load_score_series(self, session_id: int) -> list[dict[str, int]]:
        target = self._series_path(session_id)
        if not target.is_file():
            return []
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取会话 %s 的 score_series 失败: %s", session_id, exc)
        return []

    def get_report(self, session_id: int) -> dict[str, Any] | None:
        session = self.get_session(session_id)
        if session is None:
            return None
        series = self.load_score_series(session_id)
        events = self.get_events(session_id)
        avg_score = session["avg_score"]
        if avg_score is None:
            avg_score = self._compute_avg_score(series)
        return {
            "session_id": int(session["id"]),
            "avg_score": avg_score,
            "score_series": series,
            "events": events,
        }

    @staticmethod
    def _compute_avg_score(score_series: list[dict[str, int]]) -> float | None:
        scores = [float(p["score"]) for p in score_series if isinstance(p, dict) and "score" in p]
        if not scores:
            return None
        return round(sum(scores) / len(scores), 1)

    # ------------------------------------------------------------------
    # 个人 EAR 校准结果保存（重启后不用重新校准）
    # ------------------------------------------------------------------
    def save_calibration(
        self,
        *,
        open_ear: float | None,
        close_ear: float | None,
        threshold_ear: float,
    ) -> None:
        self._calibration_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "open_ear": open_ear,
            "close_ear": close_ear,
            "threshold_ear": threshold_ear,
            "updated_at": now_iso(),
        }
        tmp = self._calibration_path.with_suffix(".json.tmp")
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        with self._lock:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._calibration_path)

    def load_calibration(self) -> dict[str, Any] | None:
        if not self._calibration_path.is_file():
            return None
        try:
            data = json.loads(self._calibration_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("threshold_ear"), (int, float)):
                return data
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取校准记录失败: %s", exc)
        return None
