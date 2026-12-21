"""SQLite persistence layer with WAL mode and strict uniqueness constraints."""

import json
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from . import config

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        _conn = conn
    return _conn


def reset_conn(new_path: Optional[str] = None) -> None:
    """Close and reset DB connection (useful for isolated test runs)."""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None
        if new_path is not None:
            config.DB_PATH = new_path


def init_db() -> None:
    conn = get_conn()
    with _lock:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'fan' CHECK(role IN ('fan', 'admin')),
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS matches (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                team_a TEXT NOT NULL,
                team_b TEXT NOT NULL,
                overs_limit INTEGER NOT NULL DEFAULT 6,
                status TEXT NOT NULL DEFAULT 'live',
                current_innings INTEGER NOT NULL DEFAULT 1,
                batting_team TEXT NOT NULL,
                bowling_team TEXT NOT NULL,
                target INTEGER,
                cycle INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS balls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                innings INTEGER NOT NULL,
                over_num INTEGER NOT NULL,
                ball_in_over INTEGER NOT NULL,
                is_legal INTEGER NOT NULL,
                extra_type TEXT,
                runs_off_bat INTEGER NOT NULL,
                extras INTEGER NOT NULL,
                total_runs INTEGER NOT NULL,
                is_wicket INTEGER NOT NULL,
                wicket_type TEXT,
                batsman TEXT NOT NULL,
                non_striker TEXT NOT NULL,
                bowler TEXT NOT NULL,
                dismissed_player TEXT,
                commentary TEXT,
                created_at REAL NOT NULL,
                UNIQUE(match_id, seq),
                FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_balls_match_seq ON balls(match_id, seq);

            CREATE TABLE IF NOT EXISTS predictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                innings INTEGER NOT NULL,
                over_num INTEGER NOT NULL,
                bucket TEXT NOT NULL CHECK(bucket IN ('0-5', '6-10', '11+')),
                points INTEGER,
                actual_runs INTEGER,
                actual_bucket TEXT,
                scored INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                UNIQUE(match_id, user_id, innings, over_num),
                FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_preds_match_over
                ON predictions(match_id, innings, over_num);

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                user_name TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_chat_match_id ON chat_messages(match_id, id);

            CREATE TABLE IF NOT EXISTS innings_summaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id TEXT NOT NULL,
                innings INTEGER NOT NULL,
                cycle INTEGER NOT NULL DEFAULT 1,
                highlights_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE(match_id, innings, cycle)
            );
            """
        )
        conn.commit()


def ensure_demo_match() -> Dict[str, Any]:
    conn = get_conn()
    with _lock:
        row = conn.execute("SELECT * FROM matches WHERE id = 'demo'").fetchone()
        if row is None:
            now = time.time()
            conn.execute(
                """
                INSERT INTO matches (id, title, team_a, team_b, overs_limit, status,
                                     current_innings, batting_team, bowling_team, target, cycle, created_at)
                VALUES ('demo', 'IND vs AUS · T20 Live Demo', 'IND', 'AUS', 6, 'live',
                        1, 'IND', 'AUS', NULL, 1, ?)
                """,
                (now,),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM matches WHERE id = 'demo'").fetchone()
        return dict(row)


def row_to_ball(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "type": "ball",
        "match_id": row["match_id"],
        "seq": row["seq"],
        "innings": row["innings"],
        "over": row["over_num"],
        "ball_in_over": row["ball_in_over"],
        "is_legal": bool(row["is_legal"]),
        "extra_type": row["extra_type"],
        "runs_off_bat": row["runs_off_bat"],
        "extras": row["extras"],
        "total_runs": row["total_runs"],
        "is_wicket": bool(row["is_wicket"]),
        "wicket_type": row["wicket_type"],
        "batsman": row["batsman"],
        "non_striker": row["non_striker"],
        "bowler": row["bowler"],
        "dismissed_player": row["dismissed_player"],
        "commentary": row["commentary"],
        "created_at": row["created_at"],
    }


def get_balls_since(match_id: str, since: int = 0) -> List[Dict[str, Any]]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM balls WHERE match_id = ? AND seq > ? ORDER BY seq ASC",
        (match_id, since),
    ).fetchall()
    return [row_to_ball(r) for r in rows]


def get_all_balls(match_id: str) -> List[Dict[str, Any]]:
    return get_balls_since(match_id, 0)


def get_latest_seq(match_id: str) -> int:
    conn = get_conn()
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS m FROM balls WHERE match_id = ?",
        (match_id,),
    ).fetchone()
    return int(row["m"]) if row else 0


def insert_ball(ball: Dict[str, Any]) -> Dict[str, Any]:
    conn = get_conn()
    with _lock:
        seq = int(
            conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM balls WHERE match_id = ?",
                (ball["match_id"],),
            ).fetchone()["next_seq"]
        )
        now = time.time()
        conn.execute(
            """
            INSERT INTO balls (
                match_id, seq, innings, over_num, ball_in_over, is_legal, extra_type,
                runs_off_bat, extras, total_runs, is_wicket, wicket_type,
                batsman, non_striker, bowler, dismissed_player, commentary, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ball["match_id"],
                seq,
                ball["innings"],
                ball["over"],
                ball["ball_in_over"],
                1 if ball["is_legal"] else 0,
                ball.get("extra_type"),
                ball["runs_off_bat"],
                ball["extras"],
                ball["total_runs"],
                1 if ball["is_wicket"] else 0,
                ball.get("wicket_type"),
                ball["batsman"],
                ball["non_striker"],
                ball["bowler"],
                ball.get("dismissed_player"),
                ball.get("commentary"),
                now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM balls WHERE match_id = ? AND seq = ?",
            (ball["match_id"], seq),
        ).fetchone()
        return row_to_ball(row)


def update_ball_commentary(match_id: str, seq: int, commentary: str) -> None:
    conn = get_conn()
    with _lock:
        conn.execute(
            "UPDATE balls SET commentary = ? WHERE match_id = ? AND seq = ?",
            (commentary, match_id, seq),
        )
        conn.commit()


def save_innings_summary(match_id: str, innings: int, cycle: int, highlights: List[str]) -> None:
    conn = get_conn()
    with _lock:
        conn.execute(
            """
            INSERT OR REPLACE INTO innings_summaries (match_id, innings, cycle, highlights_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (match_id, innings, cycle, json.dumps(highlights), time.time()),
        )
        conn.commit()


def get_innings_summaries(match_id: str, cycle: int) -> List[Dict[str, Any]]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT innings, highlights_json, created_at FROM innings_summaries WHERE match_id = ? AND cycle = ? ORDER BY innings ASC",
        (match_id, cycle),
    ).fetchall()
    return [
        {
            "innings": r["innings"],
            "highlights": json.loads(r["highlights_json"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def get_leaderboard(match_id: str) -> List[Dict[str, Any]]:
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT
            u.id AS user_id,
            u.name AS name,
            COALESCE(SUM(CASE WHEN p.scored = 1 THEN p.points ELSE 0 END), 0) AS points,
            COUNT(p.id) AS predictions_made,
            COALESCE(SUM(CASE WHEN p.scored = 1 AND p.points = 10 THEN 1 ELSE 0 END), 0) AS exact_hits
        FROM users u
        JOIN predictions p ON p.user_id = u.id AND p.match_id = ?
        GROUP BY u.id, u.name
        ORDER BY points DESC, exact_hits DESC, u.id ASC
        """,
        (match_id,),
    ).fetchall()
    return [
        {
            "rank": idx + 1,
            "user_id": r["user_id"],
            "name": r["name"],
            "points": int(r["points"]),
            "predictions_made": int(r["predictions_made"]),
            "exact_hits": int(r["exact_hits"]),
        }
        for idx, r in enumerate(rows)
    ]
