"""Route lookup and step inference from current anchors/context."""
from __future__ import annotations

from .entities import match_anchors
from .lang import STOPWORDS
from .schema import effective_kind, normalize_text, tokenize


def list_routes(store) -> list[dict]:
    from .index import open_readonly_index
    import json

    conn = open_readonly_index(store.root, store.fingerprint())
    if conn is not None:
        try:
            rows = conn.execute(
                "SELECT metadata, body FROM notes_fts WHERE status = 'active' AND kind = 'route'"
            ).fetchall()
            return [{**json.loads(meta), "body": body} for meta, body in rows]
        finally:
            conn.close()
    records = store.records(normalize=True)
    return [r for r in records if r["status"] == "active" and effective_kind(r) == "route"]


def match_active_route(store, anchors: dict | None = None, query: str = "") -> dict | None:
    """Return the best matching active route with inferred current step (if any)."""
    routes = list_routes(store)
    if not routes:
        return None
    best = None
    best_score = 0
    q_norm = normalize_text(query)
    q_words = {w for w in tokenize(query) if len(w) >= 4}
    for route in routes:
        score = 0
        if anchors and match_anchors(route.get("anchors"), anchors):
            score += 3
        if q_norm:
            if match_anchors({"topic": (route.get("anchors") or {}).get("topic", [])}, {"topic": [q_norm]}):
                score += 1
            # One shared word is a coincidence; two words of the title name the route.
            score += len(q_words & (set(tokenize(route.get("title", ""))) - STOPWORDS))
        if score >= 2 and score > best_score:
            best_score = score
            best = route
    if not best:
        return None
    steps = best.get("route_steps") or []
    step_idx = infer_step(steps, anchors or {}, q_norm)
    return {
        "record": best,
        "id": best["id"],
        "name": best.get("title", best["id"]),
        "steps": steps,
        "current_step": step_idx,
        "total_steps": len(steps),
    }


def infer_step(steps: list[dict], anchors: dict, query_norm: str) -> int | None:
    if not steps:
        return None
    for idx, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            continue
        step_anchors = step.get("anchors")
        if step_anchors and match_anchors(step_anchors, anchors):
            return idx
        keywords = step.get("keywords") or []
        if query_norm and any(normalize_text(k) in query_norm for k in keywords if k):
            return idx
    return None
