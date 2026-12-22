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
INDEX_LINE_CHARS = 80
# Index shown when a search finds nothing close: about 25 lines.
SHORT_INDEX_BUDGET = 600


def index_budget() -> int:
    """Tokens for the session index; $LOCI_INDEX_BUDGET overrides, 0 turns it off."""
    try:
        return max(0, int(os.environ["LOCI_INDEX_BUDGET"]))
    except (KeyError, ValueError):
        return DEFAULT_BUDGETS["session_start"]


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

    def mark_listed(self, items: list[tuple[str, int]]) -> None:
        """Remember what the index showed: prompts skip it, tool triggers may still repeat it once."""
        if not self.session_id or not items:
            return
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT OR REPLACE INTO session_meta VALUES (?,?,?,?,?)",
                [(self.root_hash, self.session_id, f"listed:{rid}", str(rev), ts) for rid, rev in items],
            )

    def already_listed(self, record_id: str, revision: int) -> bool:
        return self.get_meta(f"listed:{record_id}") == str(revision)

    def reset(self) -> None:
        """Forget what was delivered: the client dropped it from the context."""
        if not self.session_id:
            return
        with closing(self._connect()) as conn, conn:
            for table in ("delivered", "session_meta"):
                conn.execute(f"DELETE FROM {table} WHERE root_hash=? AND session_id=?", (self.root_hash, self.session_id))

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


INDEX_SECTIONS = (("user", "rules and preferences"), ("project", "this project"), ("tools", "tools"), ("env", "environment"))


def _index_line(rec: dict) -> str:
    text = " ".join((rec.get("l0") or make_l0(rec["title"])).split())
    # Rules are meant to be followed straight from the index; the rest only has to be recognizable.
    if effective_kind(rec) != "rule" and len(text) > INDEX_LINE_CHARS:
        text = text[:INDEX_LINE_CHARS].rsplit(" ", 1)[0] + "…"
    return f"- {short_id(rec['id'])}: {text}"


def render_index(
    store, project: dict | None, *, budget: int | None = None, first: list | None = None,
) -> tuple[str, list[tuple[str, int]], int]:
    """One line per record that applies here, so the model itself picks by meaning.

    Rules come first within each section, then the most recently updated. What exceeds the budget
    is dropped from the largest section, whose oldest records matter least.
    first: ids to put on top. Returns (text, [(id, revision)], tokens).
    """
    budget = index_budget() if budget is None else budget
    areas = {project["area"], *project.get("alias_areas", [])} if project else set()
    sections: dict[str, list[dict]] = {key: [] for key, _ in INDEX_SECTIONS}
    lead: list[dict] = []
    for rec in store.records(normalize=True):
        if rec["status"] != "active" or effective_kind(rec) == "episode":
            continue
        area = "project" if rec["area"] in areas else rec["area"]
        if rec["id"] in (first or []):
            lead.append(rec)
        elif area in sections:
            sections[area].append(rec)
    for records in sections.values():
        records.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
        records.sort(key=lambda r: effective_kind(r) != "rule")
    lead.sort(key=lambda r: first.index(r["id"]))

    def build() -> str:
        lines = [format_header(project=project)] if project else []
        lines += [_index_line(r) for r in lead]
        for key, title in INDEX_SECTIONS:
            if sections[key]:
                lines += [f"{title}:", *(_index_line(r) for r in sections[key])]
        if omitted:
            lines.append(f"({omitted} more: search with recall)")
        return "\n".join(lines)

    omitted = 0
    text = build()
    while estimate_tokens(text) > budget:
        largest = max(sections.values(), key=len)
        if not largest:
            break
        largest.pop()
        omitted += 1
        text = build()
    listed = [(r["id"], r.get("revision", 1)) for r in (*lead, *(r for key, _ in INDEX_SECTIONS for r in sections[key]))]
    return (text, listed, estimate_tokens(text)) if listed else ("", [], 0)
