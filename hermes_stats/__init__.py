"""
Hermes Stats — Skill Usage Tracking & Analytics Engine
Maintains skill call logs, computes health metrics, drives metabolism.
"""

import sqlite3
import json
import os
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional

HERMES_DIR = Path.home() / ".hermes"
STATS_DB = HERMES_DIR / "skills" / ".hermes_stats.db"


def _get_db() -> sqlite3.Connection:
    """Get a connection to the stats DB, creating it if needed."""
    HERMES_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(STATS_DB), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _init_schema(conn)
    return conn


def _init_schema(conn: sqlite3.Connection):
    """Create tables if they don't exist."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS skill_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        skill_name TEXT NOT NULL,
        tool_name TEXT,
        timestamp TEXT NOT NULL,
        success INTEGER NOT NULL,
        latency_ms REAL,
        error_type TEXT,
        context_hash TEXT,
        session_id TEXT
    );

    CREATE TABLE IF NOT EXISTS skill_metadata (
        skill_name TEXT PRIMARY KEY,
        first_seen TEXT,
        last_used TEXT,
        total_calls INTEGER DEFAULT 0,
        successful_calls INTEGER DEFAULT 0,
        failed_calls INTEGER DEFAULT 0,
        total_latency_ms REAL DEFAULT 0,
        consecutive_failures INTEGER DEFAULT 0,
        maturity TEXT DEFAULT 'ephemeral',   -- ephemeral|provisional|candidate|established|deprecated|archived
        status TEXT DEFAULT 'active',         -- active|deprecated|archived
        tags TEXT DEFAULT '[]',                -- JSON array
        keywords TEXT DEFAULT '[]',            -- JSON array extracted from description
        conflicts_with TEXT DEFAULT '[]',     -- JSON array of conflicting skill names
        imported_by TEXT DEFAULT '[]',        -- JSON array of skill names that import this
        last_health_check TEXT,
        health_score REAL DEFAULT 0.0
    );

    CREATE INDEX IF NOT EXISTS idx_calls_skill ON skill_calls(skill_name);
    CREATE INDEX IF NOT EXISTS idx_calls_time ON skill_calls(timestamp);
    CREATE INDEX IF NOT EXISTS idx_metadata_status ON skill_metadata(status);
    CREATE INDEX IF NOT EXISTS idx_metadata_maturity ON skill_metadata(maturity);
    """)


# ─────────────────────────────────────────────────────────
# Writing
# ─────────────────────────────────────────────────────────

def record_skill_invocation(
    skill_name: str,
    tool_name: Optional[str] = None,
    success: bool = True,
    latency_ms: Optional[float] = None,
    error_type: Optional[str] = None,
    context_hash: Optional[str] = None,
    session_id: Optional[str] = None,
):
    """Record a single skill invocation. Called from post_tool_call hook."""
    conn = _get_db()
    now = datetime.utcnow().isoformat()
    try:
        conn.execute(
            """INSERT INTO skill_calls
               (skill_name, tool_name, timestamp, success, latency_ms, error_type, context_hash, session_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (skill_name, tool_name, now, int(success), latency_ms, error_type, context_hash, session_id)
        )

        # Upsert metadata
        row = conn.execute(
            "SELECT * FROM skill_metadata WHERE skill_name = ?", (skill_name,)
        ).fetchone()

        if row is None:
            conn.execute(
                """INSERT INTO skill_metadata
                   (skill_name, first_seen, last_used, total_calls, successful_calls,
                    failed_calls, total_latency_ms, consecutive_failures, maturity, status)
                   VALUES (?, ?, ?, 1, ?, ?, ?, ?, 'ephemeral', 'active')""",
                (skill_name, now, now, int(success), 0 if not success else 1,
                 latency_ms or 0, 0 if success else 1)
            )
        else:
            total = row["total_calls"] + 1
            succ = row["successful_calls"] + int(success)
            fail = row["failed_calls"] + (0 if success else 1)
            consec = 0 if success else row["consecutive_failures"] + 1
            conn.execute(
                """UPDATE skill_metadata SET
                   last_used = ?,
                   total_calls = ?,
                   successful_calls = ?,
                   failed_calls = ?,
                   total_latency_ms = total_latency_ms + ?,
                   consecutive_failures = ?
                   WHERE skill_name = ?""",
                (now, total, succ, fail, latency_ms or 0, consec, skill_name)
            )
        conn.commit()
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────
# Reading / Analytics
# ─────────────────────────────────────────────────────────

def get_skill_stats(skill_name: str) -> Optional[dict]:
    """Get full stats for one skill."""
    conn = _get_db()
    try:
        row = conn.execute(
            "SELECT * FROM skill_metadata WHERE skill_name = ?", (skill_name,)
        ).fetchone()
        if not row:
            return None
        return dict(row)
    finally:
        conn.close()


def get_all_stats(sort_by: str = "total_calls", limit: int = 50,
                  status: Optional[str] = None,
                  maturity: Optional[str] = None) -> list[dict]:
    """Get aggregated stats for all skills."""
    conn = _get_db()
    try:
        query = "SELECT * FROM skill_metadata"
        conditions = []
        params = []
        if status:
            conditions.append("status = ?")
            params.append(status)
        if maturity:
            conditions.append("maturity = ?")
            params.append(maturity)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)

        valid_sorts = {"total_calls", "last_used", "health_score",
                       "success_rate", "consecutive_failures"}
        if sort_by not in valid_sorts:
            sort_by = "total_calls"

        query += f" ORDER BY {sort_by} DESC LIMIT ?"
        params.append(limit)

        rows = conn.execute(query, params).fetchall()
        result = []
        for row in rows:
            r = dict(row)
            total = r["total_calls"] or 1
            r["success_rate"] = r["successful_calls"] / total
            result.append(r)
        return result
    finally:
        conn.close()


def get_zombie_skills(threshold_days: int = 30) -> list[dict]:
    """Find skills that haven't been used in threshold_days."""
    conn = _get_db()
    try:
        cutoff = (datetime.utcnow() - timedelta(days=threshold_days)).isoformat()
        rows = conn.execute(
            """SELECT * FROM skill_metadata
               WHERE last_used < ? AND status = 'active'
               ORDER BY last_used ASC""",
            (cutoff,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_conflicting_skills() -> list[dict]:
    """Find skills with known conflicts."""
    conn = _get_db()
    try:
        rows = conn.execute(
            """SELECT * FROM skill_metadata
               WHERE conflicts_with != '[]' AND status = 'active'"""
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def compute_health_scores() -> dict[str, float]:
    """Recompute health scores for all active skills."""
    conn = _get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM skill_metadata WHERE status = 'active'"
        ).fetchall()

        scores = {}
        for row in rows:
            total = row["total_calls"] or 1
            success_rate = row["successful_calls"] / total
            recency = 1.0
            if row["last_used"]:
                days_ago = (datetime.utcnow() - datetime.fromisoformat(row["last_used"])).days
                recency = max(0, 1.0 - days_ago / 90)
            churn_risk = min(1.0, row["consecutive_failures"] / 10)

            # Health = success * recency * (1 - churn_risk)
            score = success_rate * recency * (1.0 - churn_risk * 0.5)
            scores[row["skill_name"]] = round(score, 3)

            conn.execute(
                "UPDATE skill_metadata SET health_score = ? WHERE skill_name = ?",
                (score, row["skill_name"])
            )
        conn.commit()
        return scores
    finally:
        conn.close()


def get_trend(skill_name: str, window_days: int = 7) -> str:
    """Get usage trend for a skill: rising | stable | declining."""
    conn = _get_db()
    try:
        cutoff = (datetime.utcnow() - timedelta(days=window_days * 2)).isoformat()
        recent = conn.execute(
            "SELECT COUNT(*) FROM skill_calls WHERE skill_name = ? AND timestamp > ?",
            (skill_name, cutoff)
        ).fetchone()[0]

        older_cutoff = (datetime.utcnow() - timedelta(days=window_days * 4)).isoformat()
        older = conn.execute(
            "SELECT COUNT(*) FROM skill_calls WHERE skill_name = ? AND timestamp > ? AND timestamp <= ?",
            (skill_name, older_cutoff, cutoff)
        ).fetchone()[0]

        if recent > older * 1.3:
            return "rising"
        elif recent < older * 0.7:
            return "declining"
        return "stable"
    finally:
        conn.close()
