"""Hybrid retrieval: FTS5 BM25 + trigram + aliases + anchors + 1-hop neighbors + ranking."""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from functools import lru_cache
import json
import re
import sqlite3

from .aliases import expand_query_terms
from .entities import ISSUE_RE, extract_entities, match_anchors
from .index import open_readonly_index
from .lang import QUERY_STOPWORDS
from .schema import (
    KIND_WEIGHTS,
    effective_kind,
    is_episode_expired,
    is_volatile_stale,
    normalize_anchors,
    normalize_links,
    normalize_text,
    project_identity,
    short_id,
    tokenize,
)


@dataclass
class SearchHit:
    record: dict
    score: float
    reason: str
    stale_check: bool = False
    strong: bool = False


def _short_reason(parts: list[str]) -> str:
    text = parts[0] if parts else "relevance"
    words = text.split()
    return " ".join(words[:4])


# A term found in more than this share of records is too common to be strong evidence.
STRONG_TERM_MAX_SHARE = 0.08
# From this many words on, one word in common is a coincidence: two are needed.
LONG_PROMPT_WORDS = 6
# Words scored per query. Long pasted text would otherwise match everything, slowly.
MAX_QUERY_TOKENS = 32

def _meaningful_tokens(tokens: list[str]) -> list[str]:
    filtered = [t for t in tokens if len(t) >= 2 and t not in QUERY_STOPWORDS]
    return filtered or tokens


def _area_weight(record: dict, project: dict | None) -> float:
    area = record.get("area", "")
    scope = record.get("scope", "")
    if project:
        if area == project["area"] or scope == project["scope"]:
            return 1.25
        if area in project.get("alias_areas", []) or scope in project.get("alias_scopes", []):
            return 1.22
    if area == "user":
        return 1.15
    if area == "tools":
        return 1.05
    if area == "env":
        return 1.00
    if area.startswith("project:"):
        return 0.65 if project else 0.92
    if area.startswith("session:"):
        return 0.65
    return 0.90


def _belongs(record: dict, project: dict) -> bool:
    area = record.get("area", "")
    if not area.startswith(("project:", "session:")):
        return True
    return area == project["area"] or area in project.get("alias_areas", [])


def _named_by_issue(record: dict, anchors: dict) -> bool:
    """True when an issue key of the request is one of the record's topics (globs do not count)."""
    issues = {topic.upper() for topic in anchors["topic"] if ISSUE_RE.fullmatch(topic)}
    return any(topic.upper() in issues for topic in (record.get("anchors") or {}).get("topic") or [])


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _fts_phrase(token: str) -> str:
    return '"' + token.replace('"', '""') + '"*'


def _trigram_queries(tokens: list[str]) -> list[str]:
    grams: list[str] = []
    seen = set()
    for tok in tokens:
        if len(tok) < 4:
            continue
        # Substring 3-grams from start/mid/end catch typos: "invoce" still shares "inv", "nvo", "voc" with "invoice".
        for i in range(0, len(tok) - 2):
            g = tok[i:i + 3]
            if g not in seen:
                seen.add(g)
                grams.append(g)
    return grams[:24]


def _load_records_from_index(conn: sqlite3.Connection, include_history: bool, scope: str | None) -> dict[str, dict]:
    clauses, params = [], []
    if not include_history:
        clauses.append("status = 'active'")
    if scope:
        clauses.append("(scope = ? OR substr(scope, 1, ?) = ?)")
        params += [scope, len(scope) + 1, scope + "/"]
    sql = "SELECT id, metadata, body FROM notes_fts" + (" WHERE " + " AND ".join(clauses) if clauses else "")
    recs: dict[str, dict] = {}
    for rid, meta_raw, body in conn.execute(sql, params).fetchall():
        meta = json.loads(meta_raw)
        meta["body"] = body
        if not include_history and is_episode_expired(meta):
            continue
        recs[rid] = meta
    return recs


def _load_neighbors_from_index(conn: sqlite3.Connection, seed_ids: set[str], recs: dict[str, dict]) -> dict[str, tuple[float, str]]:
    if not seed_ids:
        return {}
    placeholders = ",".join("?" for _ in seed_ids)
    seed_list = list(seed_ids)
    boosts: dict[str, tuple[float, str]] = {}
    # Explicit links touching any seed.
    for src, dst in conn.execute(
        f"SELECT src, dst FROM record_links WHERE src IN ({placeholders}) OR dst IN ({placeholders})",
        seed_list + seed_list,
    ).fetchall():
        for a, b in ((src, dst), (dst, src)):
            if a in seed_ids and b in recs and b not in seed_ids:
                prev = boosts.get(b, (0.0, ""))
                if 1.8 > prev[0]:
                    boosts[b] = (1.8, f"near {short_id(a)[:18]}")
    # Shared entities (>= 6 chars) with any seed.
    seed_ents: dict[str, str] = {}
    for rid, ent_norm in conn.execute(
        f"SELECT record_id, entity_norm FROM record_entities WHERE record_id IN ({placeholders}) AND length(entity_norm) >= 6",
        seed_list,
    ).fetchall():
        seed_ents.setdefault(ent_norm, rid)
    if seed_ents:
        ent_keys = list(seed_ents.keys())[:40]
        e_ph = ",".join("?" for _ in ent_keys)
        counts: dict[str, tuple[int, str]] = {}
        for rid, ent_norm in conn.execute(
            f"SELECT record_id, entity_norm FROM record_entities WHERE entity_norm IN ({e_ph})",
            ent_keys,
        ).fetchall():
            if rid in seed_ids or rid not in recs:
                continue
            c, s = counts.get(rid, (0, seed_ents[ent_norm]))
            counts[rid] = (c + 1, s)
        for rid, (c, sid) in counts.items():
            boost = min(0.9 + 0.35 * c, 1.8)
            prev = boosts.get(rid, (0.0, ""))
            if boost > prev[0]:
                boosts[rid] = (boost, f"near {short_id(sid)[:16]}")
    return boosts


def search_records(
    store,
    query: str = "",
    cwd: str | None = None,
    anchors: dict | None = None,
    scope: str | None = None,
    tag: str | None = None,
    limit: int = 10,
    include_history: bool = False,
    min_score: float = 0.0,
    require_strong: bool = False,
    context_anchors: dict | None = None,
    relative_floor: float = 0.0,
    local_only: bool = False,
) -> list[SearchHit]:
    """Hybrid search.

    require_strong: keep only hits backed by a direct term, an anchor, a topic or an exact
    excerpt (fuzzy-only and neighbor-only hits are dropped). relative_floor: drop hits scoring
    below this fraction of the best hit. Both exist for automatic injection, where silence is
    better than noise. local_only: inside a git project, skip records of other projects and
    sessions, unless an issue key given in anchors names them.
    """
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100.")
    if not store.root.exists():
        return []

    project = None
    if cwd:
        try:
            project = project_identity(cwd)
        except (OSError, ValueError):
            project = None

    ctx_anchors = normalize_anchors(anchors) if anchors else normalize_anchors(None)
    has_ctx_anchors = any(ctx_anchors.values())

    query_str = (query or "").strip()
    raw_primary, alias_tokens = expand_query_terms(
        query_str,
        area=project["area"] if project else None,
        root=store.root,
    )
    primary_tokens = list(dict.fromkeys(_meaningful_tokens(raw_primary)))[:MAX_QUERY_TOKENS]
    has_query = bool(query_str)

    # Load only active records metadata (and links/entities on demand for speed).
    conn = open_readonly_index(store.root, store.fingerprint())
    try:
        if conn is not None:
            recs = _load_records_from_index(conn, include_history, scope)
            fts_scores = _score_fts(conn, primary_tokens, alias_tokens, include_history, scope) if primary_tokens else {}
            need_tri = bool(primary_tokens) and (
                len(fts_scores) < 3
                or not any(v[0] >= 14.0 for v in fts_scores.values())
            )
            tri_scores = _score_trigram(conn, query_str, primary_tokens) if need_tri else {}
            ent_map: dict[str, set[str]] | None = None
            link_map: dict[str, set[str]] | None = None
        else:
            raw_recs = store.records(normalize=True)
            recs = {
                r["id"]: r
                for r in raw_recs
                if (include_history or (r["status"] == "active" and not is_episode_expired(r)))
                and (not scope or r["scope"] == scope or r["scope"].startswith(scope + "/"))
            }
            ent_map = {rid: {normalize_text(e) for e in extract_entities(r)} for rid, r in recs.items()}
            link_map = {}
            for rid, r in recs.items():
                for lnk in normalize_links(r.get("links"), r.get("related")):
                    link_map.setdefault(rid, set()).add(lnk["target"])
                    link_map.setdefault(lnk["target"], set()).add(rid)
            fts_scores = _score_lexical_fallback(recs, primary_tokens, alias_tokens) if primary_tokens else {}
            tri_scores = _score_trigram_fallback(recs, primary_tokens) if primary_tokens else {}

        # Precompute lazy neighbors while SQLite connection is still open.
        if conn is not None and primary_tokens:
            pre_seeds = {rid for rid, v in sorted(fts_scores.items(), key=lambda x: -x[1][0])[:4] if v[0] >= 6.0}
            pre_neighbors = _load_neighbors_from_index(conn, pre_seeds, recs)
        else:
            pre_neighbors = None
    finally:
        if conn is not None:
            conn.close()

    if local_only and project and project["git_common_dir"]:
        recs = {rid: r for rid, r in recs.items() if _belongs(r, project) or _named_by_issue(r, ctx_anchors)}

    if tag:
        recs = {rid: r for rid, r in recs.items() if tag in (r.get("tags") or [])}

    # Exact ID / short ID lookup.
    exact_id_match: str | None = None
    if query_str:
        q_lower = query_str.lower()
        if q_lower in recs:
            exact_id_match = q_lower
        else:
            matches = [rid for rid in recs if short_id(rid) == q_lower]
            if len(matches) == 1:
                exact_id_match = matches[0]

    # No query and no anchors: deterministic listing by id.
    if not has_query and not has_ctx_anchors:
        ordered = sorted(recs.values(), key=lambda r: r["id"])
        return [
            SearchHit(record=r, score=1.0, reason="listing", stale_check=is_volatile_stale(r))
            for r in ordered[:limit]
        ]

    # Raw relevance scoring.
    base_scores: dict[str, float] = {}
    strong: set[str] = set()
    reasons: dict[str, list[str]] = {}

    if exact_id_match:
        base_scores[exact_id_match] = 100.0
        reasons[exact_id_match] = ["exact id"]

    # Anchor matching (works even with zero words in common).
    for rid, rec in recs.items():
        if not has_ctx_anchors:
            break
        hits = match_anchors(rec.get("anchors"), ctx_anchors)
        if hits:
            anchor_bonus = 0.0
            for atype, label in hits:
                weight = {"tool": 10.0, "command": 10.0, "path": 9.0, "topic": 6.5}.get(atype, 6.0)
                anchor_bonus += weight
                prefix = {"path": "path", "command": "cmd", "tool": "tool", "topic": "topic"}.get(atype, "anchor")
                reasons.setdefault(rid, []).append(f"{prefix} {label}")
            base_scores[rid] = base_scores.get(rid, 0.0) + min(anchor_bonus, 22.0)
            strong.add(rid)

    # Words of the query that count as evidence, per record. A topic anchor adds its own words;
    # a topic of several words, or an issue key, is specific enough to stand alone.
    evidence: dict[str, set[str]] = {}
    needed = 2 if len(raw_primary) >= LONG_PROMPT_WORDS else 1

    # Topic anchors named in the query itself, singular or plural.
    if has_query:
        query_words = {_singular(tok) for tok in raw_primary}
        for rid, rec in recs.items():
            named = [
                topic for topic in (rec.get("anchors") or {}).get("topic") or []
                if _singular(normalize_text(topic)) in query_words
                or match_anchors({"topic": [topic]}, {"topic": [query_str]})
            ]
            if named:
                words = {_singular(tok) for topic in named for tok in tokenize(topic)}
                # Each further topic word counts more: long prompts dilute the lexical score.
                base_scores[rid] = base_scores.get(rid, 0.0) + 1.4 + 4.0 * (len(words) - 1)
                reasons.setdefault(rid, []).append(f"topic {named[0][:20]}")
                evidence.setdefault(rid, set()).update(words)

    # Lexical (FTS5 BM25 + coverage) scores.
    if primary_tokens:
        for rid, fts_val in fts_scores.items():
            if rid not in recs:
                continue
            lex_score, matched_term = fts_val[0], fts_val[1]
            base_scores[rid] = base_scores.get(rid, 0.0) + lex_score
            evidence.setdefault(rid, set()).update(_singular(term) for term in fts_val[2])
            if matched_term:
                reasons.setdefault(rid, []).append(f"term {matched_term}")

        # Trigram fuzzy boost (for typos and partial words).
        for rid, (tri_score, hint) in tri_scores.items():
            if rid not in recs:
                continue
            if rid in fts_scores:
                base_scores[rid] = base_scores.get(rid, 0.0) + tri_score * 0.35
            elif tri_score >= 0.32:
                base_scores[rid] = base_scores.get(rid, 0.0) + tri_score * 5.2
                reasons.setdefault(rid, []).append(f"similar {hint}" if hint else "partial term")

        # Direct substring match for non-ASCII / CJK scripts (e.g. Chinese).
        if any(ord(ch) > 127 and not ch.isalpha() for ch in query_str) or not primary_tokens:
            q_norm = normalize_text(query_str)
            for rid, rec in recs.items():
                hay = normalize_text(rec.get("title", "") + " " + rec.get("body", ""))
                if q_norm and q_norm in hay:
                    base_scores[rid] = base_scores.get(rid, 0.0) + 6.0
                    reasons.setdefault(rid, []).append("exact excerpt")
                    strong.add(rid)
    elif has_query:
        q_norm = normalize_text(query_str)
        for rid, rec in recs.items():
            hay = normalize_text(rec.get("title", "") + " " + rec.get("body", ""))
            if q_norm and q_norm in hay:
                base_scores[rid] = base_scores.get(rid, 0.0) + 6.0
                reasons.setdefault(rid, []).append("exact excerpt")
                strong.add(rid)

    strong.update(rid for rid, words in evidence.items() if len(words) >= needed)

    # Ambient context (the git branch) only reorders records that already matched something.
    # On its own it says nothing about this request, so it never brings a record in.
    branch = (project or {}).get("branch") or ""
    weak_ctx = normalize_anchors(context_anchors) if context_anchors else normalize_anchors(None)
    if branch.lower() not in {"", "main", "master", "develop", "dev", "head"} and branch not in weak_ctx["topic"]:
        weak_ctx["topic"].append(branch)
    if any(weak_ctx.values()):
        for rid in base_scores:
            if match_anchors(recs[rid].get("anchors"), weak_ctx):
                base_scores[rid] += 2.0
                reasons.setdefault(rid, []).append("context")

    # 1-hop neighborhood boost from top seeds (only when index loaded lazily below).
    seeds = sorted(base_scores.items(), key=lambda x: -x[1])[:4]
    seed_ids = {rid for rid, sc in seeds if sc >= 6.0}
    if seed_ids:
        if pre_neighbors is not None:
            neighbor_boosts = pre_neighbors
        elif ent_map is not None and link_map is not None:
            neighbor_boosts = {}
            entity_to_seeds: dict[str, str] = {}
            for sid in seed_ids:
                for ent in ent_map.get(sid, set()):
                    if len(ent) >= 6:
                        entity_to_seeds.setdefault(ent, sid)
            for sid in seed_ids:
                s_short = short_id(sid)[:18]
                for target in link_map.get(sid, set()):
                    if target in recs and target not in seed_ids:
                        prev = neighbor_boosts.get(target, (0.0, ""))
                        if 1.8 > prev[0]:
                            neighbor_boosts[target] = (1.8, f"near {s_short}")
            for rid, ents in ent_map.items():
                if rid in seed_ids or rid not in recs:
                    continue
                shared = ents & entity_to_seeds.keys()
                if shared:
                    seed_id = entity_to_seeds[next(iter(shared))]
                    boost = min(0.9 + 0.35 * len(shared), 1.8)
                    prev = neighbor_boosts.get(rid, (0.0, ""))
                    if boost > prev[0]:
                        neighbor_boosts[rid] = (boost, f"near {short_id(seed_id)[:16]}")
        else:
            neighbor_boosts = {}
        for rid, (boost, why) in neighbor_boosts.items():
            # Never let a pure neighbor without lexical/anchor hit outrank direct matches.
            if rid in base_scores:
                base_scores[rid] += boost
                reasons.setdefault(rid, []).append(why)
            elif not has_query and boost >= 1.5:
                base_scores[rid] = boost
                reasons.setdefault(rid, []).append(why)

    # Apply final multipliers: type × area × freshness.
    candidates: list[SearchHit] = []
    for rid, raw in base_scores.items():
        if raw <= 0:
            continue
        rec = recs[rid]
        stale = is_volatile_stale(rec)
        if rid == exact_id_match:
            final_score = raw
        else:
            kind_w = KIND_WEIGHTS.get(effective_kind(rec), 1.0)
            area_w = _area_weight(rec, project)
            fresh_w = 0.75 if stale else 1.0
            final_score = raw * kind_w * area_w * fresh_w
        if final_score < min_score and rid != exact_id_match:
            continue
        candidates.append(
            SearchHit(
                record=rec,
                score=final_score,
                reason=_short_reason(reasons.get(rid, ["relevance"])),
                stale_check=stale,
                strong=rid in strong or rid == exact_id_match,
            )
        )

    if require_strong:
        candidates = [h for h in candidates if h.strong]
    candidates.sort(key=lambda h: (-h.score, h.record["id"]))
    if relative_floor and candidates:
        floor = candidates[0].score * relative_floor
        candidates = [h for h in candidates if h.score >= floor]

    # Diversity cap: at most 2 near-duplicate titles/l0 in a single result set.
    selected: list[SearchHit] = []
    selected_sets: list[set[str]] = []
    for hit in candidates:
        tokens = set(tokenize((hit.record.get("l0") or "") + " " + hit.record.get("title", "")))
        near_dups = sum(1 for other in selected_sets if _jaccard(tokens, other) >= 0.72)
        if near_dups >= 2 and hit.record["id"] != exact_id_match:
            continue
        selected.append(hit)
        selected_sets.append(tokens)
        if len(selected) >= limit:
            break
    return selected


@lru_cache(maxsize=8192)
def _stem(tok: str) -> str:
    if tok.endswith("ens") and len(tok) >= 5:
        return tok[:-3] + "em"
    if tok.endswith("es") and len(tok) >= 5:
        return tok[:-2]
    if tok.endswith("s") and len(tok) >= 4:
        return tok[:-1]
    return tok


def _singular(tok: str) -> str:
    """One spelling per word, so "teste" and "testes" count as the same evidence."""
    if tok.endswith("ens") and len(tok) >= 5:
        return tok[:-3] + "em"
    return tok[:-1] if tok.endswith("s") and len(tok) >= 4 else tok


class _Words:
    """Word set with fast "does any word start with ..." checks, plural forms included."""

    __slots__ = ("words", "stems")

    def __init__(self, words: set[str]):
        self.words = sorted(words)
        self.stems = sorted({_stem(w) for w in words})

    def has(self, term: str) -> bool:
        stem = _stem(term)
        return _any_prefix(self.words, term) or _any_prefix(self.words, stem) or _any_prefix(self.stems, stem)


def _any_prefix(ordered: list[str], prefix: str) -> bool:
    at = bisect_left(ordered, prefix)
    return at < len(ordered) and ordered[at].startswith(prefix)


def _score_fts(
    conn: sqlite3.Connection,
    primary: list[str],
    aliases: list[str],
    include_history: bool,
    scope: str | None,
) -> dict[str, tuple[float, str, set[str]]]:
    """Per record: score, label term, and the discriminative terms found in its short fields."""
    if not primary:
        return {}
    # Score primary query terms with BM25 (no alias inflation inside BM25).
    prim_terms = list(dict.fromkeys(primary))
    # Support simple Portuguese plurals like subitem <-> subitens.
    fts_terms = []
    for t in prim_terms:
        fts_terms.append(_fts_phrase(t))
        if t.endswith("em") and len(t) >= 5:
            fts_terms.append(_fts_phrase(t[:-2] + "ens"))
        elif t.endswith("ens") and len(t) >= 5:
            fts_terms.append(_fts_phrase(t[:-3] + "em"))
    # Include up to 8 alias terms ONLY to recall candidates that miss exact words.
    cand_terms = fts_terms + [_fts_phrase(a) for a in aliases[:8]]
    match_expr = " OR ".join(dict.fromkeys(cand_terms))
    clauses = ["notes_fts MATCH ?"]
    params: list = [match_expr]
    if not include_history:
        clauses.append("status = 'active'")
    if scope:
        clauses.append("(scope = ? OR substr(scope, 1, ?) = ?)")
        params += [scope, len(scope) + 1, scope + "/"]
    sql = (
        "SELECT id, title, l0, tags, anchors_text, body, "
        "bm25(notes_fts, 0, 0, 0, 0, 0, 0, 4.0, 4.5, 2.5, 2.5, 1.0, 0) AS b "
        "FROM notes_fts WHERE " + " AND ".join(clauses) + " ORDER BY b LIMIT 80"
    )
    primary_set = set(prim_terms)
    alias_set = set(aliases)
    out: dict[str, tuple[float, str, set[str]]] = {}
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return {}

    # Compute document frequency of primary terms across retrieved rows for lightweight IDF boost.
    row_toks = []
    df: dict[str, int] = {t: 0 for t in primary_set}
    for rid, title, l0, tags, anc, body, bm in rows:
        f_title = set(tokenize(title))
        f_l0 = set(tokenize(l0))
        f_tags = set(tokenize(tags))
        f_anc = set(tokenize(anc))
        f_body = set(tokenize(body))
        short_toks = _Words(f_title | f_l0)
        mid_toks = _Words(f_tags | f_anc)
        all_toks = _Words(f_title | f_l0 | f_tags | f_anc | f_body)
        for t in primary_set:
            if all_toks.has(t):
                df[t] += 1
        row_toks.append((rid, short_toks, mid_toks, all_toks, max(0.0, -float(bm))))

    n_docs = max(len(rows), 1)
    # Corpus-wide frequency decides which terms are discriminative enough to count as strong
    # evidence: a word present in many records ("project", "check") proves nothing.
    try:
        corpus = conn.execute("SELECT count(*) FROM notes_fts WHERE status = 'active'").fetchone()[0] or 1
    except sqlite3.Error:
        corpus = n_docs
    corpus_df: dict[str, int] = {}
    for t in primary_set:
        try:
            corpus_df[t] = conn.execute(
                "SELECT count(*) FROM notes_fts WHERE notes_fts MATCH ? AND status = 'active'",
                (_fts_phrase(t),),
            ).fetchone()[0]
        except sqlite3.Error:
            corpus_df[t] = df.get(t, 0)
    common_cut = max(3, int(corpus * STRONG_TERM_MAX_SHARE))
    for rid, short_toks, mid_toks, all_toks, bm_pos in row_toks:
        prim_hits = [t for t in primary_set if all_toks.has(t)]
        alias_hits = [t for t in alias_set if all_toks.has(t)]
        cov = len(prim_hits) / max(len(primary_set), 1)
        idf_sum = 0.0
        field_bonus = 0.0
        rarest_term = ""
        rarest_df = n_docs + 1
        for t in prim_hits:
            idf = 1.0 + max(0.0, (n_docs - df[t]) / n_docs) * 2.2
            idf_sum += idf
            if df[t] < rarest_df:
                rarest_df = df[t]
                rarest_term = t
            if short_toks.has(t):
                field_bonus += 2.6 * (idf * 0.65)
            elif mid_toks.has(t):
                field_bonus += 1.6 * (idf * 0.55)
            else:
                field_bonus += 0.6 * (idf * 0.5)
        alias_bonus = min(len(alias_hits) * 0.6, 2.0)
        total = min(bm_pos, 18.0) * 0.45 + cov * 13.0 + idf_sum * 2.2 + field_bonus + alias_bonus
        if cov < 0.5 and len(primary_set) >= 2 and not alias_hits:
            total *= 0.5
        matched_term = rarest_term or (prim_hits[0] if prim_hits else (alias_hits[0] if alias_hits else ""))
        strong_terms = {
            t for t in prim_hits
            if len(t) >= 3 and corpus_df.get(t, 0) <= common_cut and (short_toks.has(t) or mid_toks.has(t))
        }
        out[rid] = (total, matched_term, strong_terms)
    return out


def _score_trigram(conn: sqlite3.Connection, query_str: str, primary: list[str]) -> dict[str, tuple[float, str]]:
    grams = _trigram_queries(primary)
    if not grams:
        q_norm = normalize_text(query_str).strip()
        if len(q_norm) >= 3:
            grams = [q_norm[:12]]
        else:
            return {}
    out: dict[str, tuple[float, str]] = {}
    hit_counts: dict[str, int] = {}
    first_word: dict[str, str] = {}
    for tok in primary:
        if len(tok) < 4:
            continue
        t_grams = [tok[i:i + 3] for i in range(0, len(tok) - 2)]
        if not t_grams:
            continue
        expr = " OR ".join('"' + g.replace('"', '""') + '"' for g in t_grams[:10])
        try:
            rows = conn.execute("SELECT id, text FROM notes_tri WHERE notes_tri MATCH ? LIMIT 40", (expr,)).fetchall()
        except sqlite3.Error:
            continue
        for rid, text in rows:
            matches = sum(1 for g in t_grams if g in text)
            ratio = matches / len(t_grams)
            if ratio >= 0.55:
                hit_counts[rid] = hit_counts.get(rid, 0) + 1
                prev = out.get(rid, (0.0, ""))
                # Find the closest word in text for a clear reason label.
                hint = prev[1]
                if not hint:
                    for w in text.split():
                        if len(w) >= 4 and sum(1 for g in t_grams if g in w) / len(t_grams) >= 0.60:
                            hint = w.strip(".,;:()")[:16]
                            break
                score = min(prev[0] + ratio, 3.0)
                out[rid] = (score, hint or first_word.get(rid, tok[:14]))
                first_word.setdefault(rid, hint or tok[:14])
    if len(primary) > 1:
        for rid in list(out):
            if hit_counts.get(rid, 1) >= 2:
                sc, h = out[rid]
                out[rid] = (sc * 1.25, h)
    return out


def _score_lexical_fallback(
    recs: dict[str, dict], primary: list[str], aliases: list[str]
) -> dict[str, tuple[float, str, set[str]]]:
    primary_set = set(primary)
    alias_set = set(aliases)
    out: dict[str, tuple[float, str, set[str]]] = {}
    doc_freq = {t: 0 for t in primary_set}
    for rec in recs.values():
        toks = set(tokenize(" ".join([rec.get("title", ""), rec.get("l0", ""), rec.get("body", ""), " ".join(rec.get("tags", []))])))
        for t in primary_set:
            if any(p.startswith(t) for p in toks):
                doc_freq[t] += 1
    common_cut = max(3, int(len(recs) * STRONG_TERM_MAX_SHARE))
    for rid, rec in recs.items():
        f_title = set(tokenize(rec.get("title", "")))
        f_l0 = set(tokenize(rec.get("l0", "")))
        f_tags = set(tokenize(" ".join(rec.get("tags", []))))
        f_anc = set(tokenize(" ".join(v for vals in (rec.get("anchors") or {}).values() for v in vals)))
        f_body = set(tokenize(rec.get("body", "")))
        all_toks = f_title | f_l0 | f_tags | f_anc | f_body

        def _hit(term: str, pool: set[str]) -> bool:
            return any(p.startswith(term) for p in pool)

        prim_hits = [t for t in primary_set if _hit(t, all_toks)]
        alias_hits = [t for t in alias_set if _hit(t, all_toks)]
        if not prim_hits and not alias_hits:
            continue
        cov = len(prim_hits) / max(len(primary_set), 1)
        bonus = 0.0
        for t in prim_hits:
            if _hit(t, f_l0) or _hit(t, f_title):
                bonus += 2.2
            elif _hit(t, f_anc) or _hit(t, f_tags):
                bonus += 1.4
            else:
                bonus += 0.6
        total = cov * 6.5 + bonus + min(len(alias_hits) * 0.55, 2.2)
        short = f_title | f_l0 | f_tags | f_anc
        strong_terms = {t for t in prim_hits if len(t) >= 3 and doc_freq.get(t, 0) <= common_cut and _hit(t, short)}
        out[rid] = (total, prim_hits[0] if prim_hits else alias_hits[0], strong_terms)
    return out


def _score_trigram_fallback(recs: dict[str, dict], primary: list[str]) -> dict[str, tuple[float, str]]:
    out: dict[str, tuple[float, str]] = {}
    long_toks = [t for t in primary if len(t) >= 4]
    if not long_toks:
        return out
    for rid, rec in recs.items():
        text = normalize_text(
            " ".join([rec.get("title", ""), rec.get("l0", ""), " ".join(rec.get("tags", [])), rec.get("body", "")])
        )
        total = 0.0
        hint = ""
        for tok in long_toks:
            grams = [tok[i:i + 3] for i in range(0, len(tok) - 2)]
            ratio = sum(1 for g in grams if g in text) / len(grams)
            if ratio >= 0.50:
                total += ratio
                if not hint:
                    hint = tok[:14]
        if total > 0:
            out[rid] = (total, hint)
    return out
