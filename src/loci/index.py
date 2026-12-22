"""Disposable SQLite index with FTS5 (unicode61 + trigram), entities, links, and anchors."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from .entities import extract_entities
from .schema import ALL_ROOTS, ANCHOR_TYPES, SCOPED_ROOTS, effective_kind, normalize_anchors, normalize_links, normalize_text


SCHEMA_VERSION = 3


def _id_words(identifier: str) -> str:
    """Searchable words of an id: room and slug only. The area root (user/, projects/...) and
    the project hash would otherwise make every record look similar to words like "project"."""
    parts = [p for p in identifier.split("/") if p]
    if parts and parts[0] in ALL_ROOTS:
        root = parts.pop(0)
        if root in SCOPED_ROOTS and parts:
            parts.pop(0)
    return " ".join(parts).replace("-", " ")


def rebuild_index(root: Path, records: list[dict], fingerprint: str) -> Path:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".index-", dir=root)
    os.close(fd)
    try:
        os.chmod(temporary, 0o600)
        with closing(sqlite3.connect(temporary)) as conn, conn:
            conn.execute("CREATE TABLE meta (fingerprint TEXT, schema_version INTEGER)")
            conn.execute("INSERT INTO meta VALUES (?, ?)", (fingerprint, SCHEMA_VERSION))
            conn.execute(
                """CREATE VIRTUAL TABLE notes_fts USING fts5(
                    id UNINDEXED,
                    area UNINDEXED,
                    room UNINDEXED,
                    scope UNINDEXED,
                    kind UNINDEXED,
                    status UNINDEXED,
                    title,
                    l0,
                    tags,
                    anchors_text,
                    body,
                    metadata UNINDEXED,
                    tokenize='unicode61 remove_diacritics 2'
                )"""
            )
            conn.execute(
                """CREATE VIRTUAL TABLE notes_tri USING fts5(
                    id UNINDEXED,
                    text,
                    tokenize='trigram'
                )"""
            )
            conn.execute("CREATE TABLE record_entities (record_id TEXT, entity TEXT, entity_norm TEXT)")
            conn.execute("CREATE INDEX idx_ent_rec ON record_entities(record_id)")
            conn.execute("CREATE INDEX idx_ent_norm ON record_entities(entity_norm)")
            conn.execute("CREATE TABLE record_links (src TEXT, dst TEXT, rel TEXT)")
            conn.execute("CREATE INDEX idx_lnk_src ON record_links(src)")
            conn.execute("CREATE INDEX idx_lnk_dst ON record_links(dst)")
            conn.execute("CREATE TABLE record_anchors (record_id TEXT, kind TEXT, pattern TEXT)")
            conn.execute("CREATE INDEX idx_anc_kind ON record_anchors(kind)")

            for rec in records:
                anchors = normalize_anchors(rec.get("anchors"))
                anchors_flat = " ".join(val for vals in anchors.values() for val in vals)
                tags_flat = " ".join(rec.get("tags", []))
                l0 = rec.get("l0") or rec.get("title", "")
                meta = {k: v for k, v in rec.items() if k != "body"}
                meta["effective_kind"] = effective_kind(rec)
                conn.execute(
                    "INSERT INTO notes_fts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rec["id"],
                        rec.get("area", ""),
                        rec.get("room", ""),
                        rec.get("scope", ""),
                        effective_kind(rec),
                        rec.get("status", "active"),
                        rec.get("title", ""),
                        l0,
                        tags_flat,
                        anchors_flat,
                        rec.get("body", ""),
                        json.dumps(meta, ensure_ascii=False),
                    ),
                )
                tri_text = normalize_text(
                    " ".join([_id_words(rec.get("id", "")), rec.get("title", ""), l0, tags_flat, anchors_flat, rec.get("body", "")])
                )
                conn.execute("INSERT INTO notes_tri VALUES (?, ?)", (rec["id"], tri_text))
                for ent in extract_entities(rec):
                    conn.execute(
                        "INSERT INTO record_entities VALUES (?, ?, ?)",
                        (rec["id"], ent, normalize_text(ent)),
                    )
                for lnk in normalize_links(rec.get("links"), rec.get("related")):
                    conn.execute(
                        "INSERT INTO record_links VALUES (?, ?, ?)",
                        (rec["id"], lnk["target"], lnk["type"]),
                    )
                for atype in ANCHOR_TYPES:
                    for pat in anchors.get(atype, []):
                        conn.execute(
                            "INSERT INTO record_anchors VALUES (?, ?, ?)",
                            (rec["id"], atype, pat),
                        )
        dest = root / "index.sqlite3"
        os.replace(temporary, dest)
        return dest
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def open_readonly_index(root: Path, expected_fingerprint: str) -> sqlite3.Connection | None:
    index_path = root / "index.sqlite3"
    if not index_path.exists():
        return None
    conn = None
    try:
        conn = sqlite3.connect(index_path.as_uri() + "?mode=ro", uri=True)
        row = conn.execute("SELECT fingerprint, schema_version FROM meta").fetchone()
        if not row or row[0] != expected_fingerprint or row[1] != SCHEMA_VERSION:
            conn.close()
            return None
        return conn
    except sqlite3.Error:
        if conn is not None:
            conn.close()
        return None
