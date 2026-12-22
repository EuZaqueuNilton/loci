"""Compact fixed L0/L1/L2 rendering, strict token budgets, and per-session dedup."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import sqlite3

from .schema import (
    DEFAULT_BUDGETS,
    KIND_LABELS,
    display_area,
    effective_kind,
    estimate_tokens,
    loci_state_dir,
    make_l0,
    short_id,
)


SESSION_TTL_DAYS = 7
# Catalog shown when a search finds nothing close: about 30 short lines.
CATALOG_BUDGET = 600


def _session_db_path() -> Path:
    state = loci_state_dir()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    return state / "sessions.sqlite3"


def _root_hash(root: Path) -> str:
    return hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]


class SessionState:
    """Tracks delivered records per client session with TTL and revision checking."""

    def __init__(self, root: Path, session_id: str | None, db_path: Path | None = None):
        self.root_hash = _root_hash(root)
        self.session_id = (session_id or "").strip() or None
        self.db_path = db_path or _session_db_path()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=2.0)
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass
        conn.execute(
            """CREATE TABLE IF NOT EXISTS delivered (
                root_hash TEXT,
                session_id TEXT,
                record_id TEXT,
                revision INTEGER,
                delivered_at TEXT,
                PRIMARY KEY (root_hash, session_id, record_id)
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS session_meta (
                root_hash TEXT,
                session_id TEXT,
                key TEXT,
                value TEXT,
                updated_at TEXT,
                PRIMARY KEY (root_hash, session_id, key)
            )"""
        )
        return conn

    def prune_expired(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=SESSION_TTL_DAYS)).isoformat()
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM delivered WHERE delivered_at < ?", (cutoff,))
            conn.execute("DELETE FROM session_meta WHERE updated_at < ?", (cutoff,))

    def already_delivered(self, record_id: str, revision: int) -> bool:
        if not self.session_id:
            return False
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT revision FROM delivered WHERE root_hash=? AND session_id=? AND record_id=?",
                (self.root_hash, self.session_id, record_id),
            ).fetchone()
            return bool(row and row[0] == revision)

    def mark_delivered(self, items: list[tuple[str, int]]) -> None:
        if not self.session_id or not items:
            return
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT OR REPLACE INTO delivered VALUES (?,?,?,?,?)",
                [(self.root_hash, self.session_id, rid, rev, ts) for rid, rev in items],
            )

    def get_meta(self, key: str, default: str = "") -> str:
        if not self.session_id:
            return default
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM session_meta WHERE root_hash=? AND session_id=? AND key=?",
                (self.root_hash, self.session_id, key),
            ).fetchone()
            return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        if not self.session_id:
            return
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO session_meta VALUES (?,?,?,?,?)",
                (self.root_hash, self.session_id, key, value, ts),
            )


def format_header(project: dict | None = None, room: str | None = None, issue: str | None = None, route: dict | None = None) -> str:
    parts = []
    if project:
        parts.append(display_area(project.get("area", project.get("name", ""))))
    if room:
        r_tail = room.split("/", 1)[1] if "/" in room else room
        parts.append(r_tail)
    header = " › ".join(p for p in parts if p)
    extras = []
    if issue:
        extras.append(issue)
    if route:
        name = make_l0(route.get("name", ""), max_words=4)
        step = route.get("current_step")
        total = route.get("total_steps") or len(route.get("steps") or [])
        if step and total:
            extras.append(f"route: {name} ({step}/{total})")
        else:
            extras.append(f"route: {name}")
    if extras:
        header = (header + " · " if header else "") + " · ".join(extras)
    return f"⌖ {header}" if header else ""


def format_record_line(record: dict, level: str = "L0", reason: str | None = None, stale_check: bool = False) -> str:
    kind = effective_kind(record)
    label = f"[{KIND_LABELS.get(kind, kind)}]"
    sid = short_id(record["id"])
    l0 = record.get("l0") or make_l0(record.get("title", ""), record.get("body", ""))
    suffix_parts = []
    if stale_check:
        suffix_parts.append("verify")
    if reason and level == "L1":
        suffix_parts.append(reason)
    suffix = (" [" + "; ".join(suffix_parts) + "]") if suffix_parts else ""
    if level == "L0":
        return f"{label:<7} {l0}{suffix}  ·id {sid}"
    if level == "L1":
        lines = [f"{label:<7} {l0}{suffix}  ·id {record['id']}"]
        why = (record.get("why") or "").strip()
        apply_txt = (record.get("apply") or "").strip()
        if why:
            lines.append(f"  why: {why}")
        if apply_txt:
            lines.append(f"  apply: {apply_txt}")
        if not why and not apply_txt and record.get("body"):
            snippet = " ".join(record["body"].strip().splitlines())[:180]
            lines.append(f"  {snippet}")
        if record.get("secret_refs"):
            lines.append(f"  vault: {', '.join(record['secret_refs'])}")
        return "\n".join(lines)
    # L2 (full record, human-readable compact text, never JSON)
    lines = [
        f"{label} {record.get('title', sid)}",
        f"id: {record['id']} | area: {record.get('area', '')} | room: {record.get('room', '')} | rev: {record.get('revision', 1)} | status: {record.get('status', 'active')}",
        f"provenance: {record.get('provenance', 'observed')} | volatility: {record.get('volatility', 'stable')} | verified: {record.get('verified_at') or '-'}",
    ]
    if record.get("why"):
        lines.append(f"why: {record['why']}")
    if record.get("apply"):
        lines.append(f"apply: {record['apply']}")
    anchors = record.get("anchors") or {}
    anc_flat = [f"{k}:{v}" for k, vals in anchors.items() for v in vals]
    if anc_flat:
        lines.append(f"anchors: {', '.join(anc_flat)}")
    links = record.get("links") or []
    if links:
        lines.append("links: " + ", ".join(f"{l['type']}→{l['target']}" for l in links))
    if record.get("mirrored_in"):
        lines.append(f"mirrors: {', '.join(record['mirrored_in'])}")
    if record.get("secret_refs"):
        lines.append(f"vault: {', '.join(record['secret_refs'])}")
    if record.get("sources"):
        lines.append(f"sources: {'; '.join(record['sources'])}")
    if record.get("status") in {"superseded", "retired"}:
        lines.append(f"replacement: {record.get('replacement') or '-'} | reason: {record.get('reason') or '-'}")
    lines.append("")
    lines.append(record.get("body", "").strip())
    return "\n".join(lines)


def render_hits(
    hits: list,
    *,
    level: str = "L0",
    budget: int = DEFAULT_BUDGETS["prompt"],
    header: str = "",
    session: SessionState | None = None,
    extra_footer: str = "",
    force: bool = False,
) -> tuple[str, list[tuple[str, int]], int]:
    """Render hits within strict token budget, skipping already-delivered items in the session.

    Returns (text, delivered_pairs, tokens_used).
    """
    level = level.upper()
    if level not in {"L0", "L1", "L2"}:
        level = "L0"

    filtered = []
    for hit in hits:
        rec = hit.record
        if session and not force and session.already_delivered(rec["id"], rec.get("revision", 1)):
            continue
        filtered.append(hit)

    if not filtered and not extra_footer:
        return "", [], 0

    lines: list[str] = []
    delivered: list[tuple[str, int]] = []

    footer_text = extra_footer.strip()
    footer_tokens = estimate_tokens(footer_text + "\n") if footer_text else 0
    remaining_budget = max(0, budget - footer_tokens)

    include_header = False
    if header and filtered:
        if not session or force or session.get_meta("last_header") != header:
            include_header = True

    if include_header:
        h_cost = estimate_tokens(header + "\n")
        if h_cost <= remaining_budget:
            lines.append(header)
            remaining_budget -= h_cost
        else:
            include_header = False

    used_chars = sum(len(x) + 1 for x in lines)
    for hit in filtered:
        block = format_record_line(
            hit.record,
            level=level,
            reason=hit.reason,
            stale_check=hit.stale_check,
        )
        candidate_text = "\n".join(lines + [block] + ([footer_text] if footer_text else []))
        if estimate_tokens(candidate_text) <= budget:
            lines.append(block)
            delivered.append((hit.record["id"], hit.record.get("revision", 1)))
            used_chars += len(block) + 1
        elif level == "L1":
            # Fallback to L0 for tighter fit.
            l0_line = format_record_line(hit.record, level="L0", reason=hit.reason, stale_check=hit.stale_check)
            candidate_l0 = "\n".join(lines + [l0_line] + ([footer_text] if footer_text else []))
            if estimate_tokens(candidate_l0) <= budget:
                lines.append(l0_line)
                delivered.append((hit.record["id"], hit.record.get("revision", 1)))
                used_chars += len(l0_line) + 1
            else:
                break
        elif not delivered and level == "L0" and budget >= 16:
            # Truncate single line cleanly to stay strictly inside budget.
            avail = max(12, budget * 4 - used_chars - (len(footer_text) + 1 if footer_text else 0) - 2)
            lines.append(block[:avail].rstrip() + "…")
            delivered.append((hit.record["id"], hit.record.get("revision", 1)))
            break
        else:
            break

    if footer_text:
        candidate = "\n".join(lines + [footer_text])
        if estimate_tokens(candidate) <= budget:
            lines.append(footer_text)

    if not delivered and not (footer_text and lines):
        return "", [], 0

    output = "\n".join(lines)
    if session and delivered:
        session.mark_delivered(delivered)
        if include_header:
            session.set_meta("last_header", header)
    return output, delivered, estimate_tokens(output)


def render_catalog(
    store, project: dict | None, *, budget: int = CATALOG_BUDGET, first: list | None = None,
) -> tuple[str, list[str], int]:
    """One short line per active record, closest areas first, for a model to choose from.

    first: search hits worth listing on top. Returns (text, listed ids, tokens).
    """
    areas = {project["area"], *project.get("alias_areas", [])} if project else set()
    lead = [h.record["id"] for h in first or []]

    def order(rec: dict) -> tuple:
        area = rec.get("area", "")
        distance = 0 if area in areas else {"user": 1, "tools": 2, "env": 2}.get(area, 9)
        return (lead.index(rec["id"]) if rec["id"] in lead else len(lead), distance, rec["id"])

    records = [
        r for r in store.records(normalize=True)
        if r["status"] == "active" and effective_kind(r) != "episode"
        and (r["id"] in lead or order(r)[1] < 9)
    ]
    lines: list[str] = []
    listed: list[str] = []
    used = 0
    for rec in sorted(records, key=order):
        line = f"- {short_id(rec['id'])}: {make_l0(rec.get('l0') or rec['title'], max_words=9)}"
        if used + len(line) + 1 > budget * 4 - 40:
            lines.append(f"... and {len(records) - len(listed)} more")
            break
        lines.append(line)
        listed.append(rec["id"])
        used += len(line) + 1
    text = "\n".join(lines)
    return text, listed, estimate_tokens(text)


def render_session_map(
    store,
    project: dict | None,
    *,
    budget: int = DEFAULT_BUDGETS["session_start"],
    session: SessionState | None = None,
) -> tuple[str, list[tuple[str, int]], int]:
    """Render SessionStart map: user rules in L0 + room plates of the current project."""
    records = store.records(normalize=True)
    rooms = store.room_summaries()
    header = format_header(project=project)
    lines: list[str] = []
    delivered: list[tuple[str, int]] = []

    if header:
        lines.append(header)

    # 1. User rules (L0) — always prioritized.
    user_rules = sorted(
        [r for r in records if r["status"] == "active" and r.get("area") == "user" and effective_kind(r) == "rule"],
        key=lambda r: r["id"],
    )
    for rec in user_rules:
        if session and session.already_delivered(rec["id"], rec.get("revision", 1)):
            continue
        line = format_record_line(rec, level="L0")
        if estimate_tokens("\n".join(lines + [line])) <= budget:
            lines.append(line)
            delivered.append((rec["id"], rec.get("revision", 1)))

    # 2. Active project room plates (concise 1-line summary per room).
    proj_areas = set()
    if project:
        proj_areas.add(project["area"])
        proj_areas.update(project.get("alias_areas", []))
    proj_rooms = sorted(
        [info for info in rooms.values() if info["area"] in proj_areas],
        key=lambda i: i["room"],
    )
    if proj_rooms:
        plate_header = "rooms:"
        if estimate_tokens("\n".join(lines + [plate_header])) <= budget:
            lines.append(plate_header)
            for info in proj_rooms:
                summary_lines = [ln.strip() for ln in info["summary"].splitlines() if ln.strip() and not ln.startswith("#")]
                plate = summary_lines[0] if summary_lines else ""
                plate_short = plate[:95].rstrip(".,;:")
                rname = info["room"].split("/", 1)[1] if "/" in info["room"] else info["room"]
                entry = f"  {rname}: {plate_short}"
                if estimate_tokens("\n".join(lines + [entry])) <= budget:
                    lines.append(entry)
                else:
                    break

    # 3. Active project rules/routes if budget remains.
    proj_rules = sorted(
        [
            r for r in records
            if r["status"] == "active"
            and r.get("area") in proj_areas
            and effective_kind(r) in {"rule", "route"}
        ],
        key=lambda r: (effective_kind(r) != "rule", r["id"]),
    )
    for rec in proj_rules:
        if session and session.already_delivered(rec["id"], rec.get("revision", 1)):
            continue
        line = format_record_line(rec, level="L0")
        if estimate_tokens("\n".join(lines + [line])) <= budget:
            lines.append(line)
            delivered.append((rec["id"], rec.get("revision", 1)))

    if len(lines) <= (1 if header else 0):
        return "", [], 0

    output = "\n".join(lines)
    if session and delivered:
        session.mark_delivered(delivered)
        if header:
            session.set_meta("last_header", header)
    return output, delivered, estimate_tokens(output)
