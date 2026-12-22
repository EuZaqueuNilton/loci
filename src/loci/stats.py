"""Local, network-free usage metrics for Loci."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3

from .schema import loci_state_dir


def _metrics_path(db_path: Path | None = None) -> Path:
    if db_path:
        return db_path
    state = loci_state_dir()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    return state / "metrics.sqlite3"


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = _metrics_path(db_path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=2.0)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    conn.execute(
        """CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT,
            client TEXT,
            event TEXT,
            session_id TEXT,
            tokens INTEGER,
            delivered_count INTEGER,
            record_ids TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS record_stats (
            record_id TEXT PRIMARY KEY,
            served_count INTEGER DEFAULT 0,
            l2_count INTEGER DEFAULT 0,
            last_served_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT,
            kind TEXT,
            detail TEXT
        )"""
    )
    return conn


def log_injection(
    event: str,
    tokens: int,
    record_ids: list[str],
    *,
    client: str = "cli",
    session_id: str | None = None,
    db_path: Path | None = None,
) -> None:
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with closing(_connect(db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO events(ts, client, event, session_id, tokens, delivered_count, record_ids) VALUES (?,?,?,?,?,?,?)",
                (ts, client, event, session_id or "", int(tokens), len(record_ids), ",".join(record_ids)),
            )
            for rid in record_ids:
                conn.execute(
                    """INSERT INTO record_stats(record_id, served_count, l2_count, last_served_at)
                       VALUES (?, 1, 0, ?)
                       ON CONFLICT(record_id) DO UPDATE SET
                       served_count = served_count + 1,
                       last_served_at = excluded.last_served_at""",
                    (rid, ts),
                )
    except sqlite3.Error:
        pass


def log_l2_open(record_id: str, db_path: Path | None = None) -> None:
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with closing(_connect(db_path)) as conn, conn:
            conn.execute(
                """INSERT INTO record_stats(record_id, served_count, l2_count, last_served_at)
                   VALUES (?, 0, 1, ?)
                   ON CONFLICT(record_id) DO UPDATE SET
                   l2_count = l2_count + 1,
                   last_served_at = excluded.last_served_at""",
                (record_id, ts),
            )
    except sqlite3.Error:
        pass


def log_signal(kind: str, detail: str = "", db_path: Path | None = None) -> None:
    """Record signals such as 'conflict', 'repeat_correction', 'merge', 'remember'."""
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with closing(_connect(db_path)) as conn, conn:
            conn.execute("INSERT INTO signals(ts, kind, detail) VALUES (?,?,?)", (ts, kind, detail[:240]))
    except sqlite3.Error:
        pass


def saved_since(timestamp: str, db_path: Path | None = None) -> bool:
    """True when some record was saved after an ISO timestamp."""
    try:
        with closing(_connect(db_path)) as conn:
            row = conn.execute(
                "SELECT 1 FROM signals WHERE kind IN ('remember', 'merge', 'supersede') AND ts >= ? LIMIT 1",
                (timestamp[:19],),
            ).fetchone()
            return row is not None
    except sqlite3.Error:
        return False


def get_stats(store, db_path: Path | None = None) -> dict:
    active_ids = {r["id"] for r in store.records(normalize=True) if r["status"] == "active"}
    with closing(_connect(db_path)) as conn:
        by_event = [
            {"event": ev, "count": cnt, "tokens": toks or 0, "delivered": deliv or 0}
            for ev, cnt, toks, deliv in conn.execute(
                "SELECT event, COUNT(*), SUM(tokens), SUM(delivered_count) FROM events GROUP BY event ORDER BY event"
            ).fetchall()
        ]
        sessions = conn.execute("SELECT COUNT(DISTINCT session_id) FROM events WHERE session_id != ''").fetchone()[0]
        total_tokens = conn.execute("SELECT COALESCE(SUM(tokens), 0) FROM events").fetchone()[0]
        served_rows = conn.execute("SELECT record_id, served_count, l2_count, last_served_at FROM record_stats").fetchall()
        served_map = {r[0]: {"served": r[1], "l2": r[2], "last_served_at": r[3]} for r in served_rows}
        signals = dict(
            conn.execute("SELECT kind, COUNT(*) FROM signals GROUP BY kind").fetchall()
        )
    delivered_active = sorted(rid for rid in active_ids if served_map.get(rid, {}).get("served", 0) > 0)
    l2_opened = sorted(rid for rid in active_ids if served_map.get(rid, {}).get("l2", 0) > 0)
    never_delivered = sorted(active_ids - set(delivered_active))
    return {
        "total_active": len(active_ids),
        "sessions": sessions,
        "total_tokens_injected": total_tokens,
        "by_event": by_event,
        "delivered_unique": len(delivered_active),
        "l2_opened_unique": len(l2_opened),
        "never_delivered_count": len(never_delivered),
        "never_delivered_sample": never_delivered[:15],
        "conflicts_detected": signals.get("conflict", 0),
        "repeat_corrections": signals.get("repeat_correction", 0),
        "merges": signals.get("merge", 0),
        "served_map": served_map,
    }
