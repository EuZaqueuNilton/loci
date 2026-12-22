"""Single-call remember with area/room deduction, dedup merge, contradiction detection, and provenance guard."""
from __future__ import annotations

import re

from .entities import extract_entities
from .lang import (
    EXCLUSIVE,
    OBLIGATION,
    POINTER_CUES,
    PROHIBITION,
    RULE_CUES,
    STOPWORDS,
    SUPERSEDED_MENTION,
    WITH,
    WITHOUT,
)
from .schema import (
    effective_kind,
    make_l0,
    normalize_anchors,
    normalize_text,
    now_iso,
    project_identity,
    slugify,
    tokenize,
)
from .stats import log_signal


# Addresses, ports and versions change without notice: such facts come back marked [verify].
VOLATILE = re.compile(
    r"\b\d{1,3}(?:\.\d{1,3}){3}\b|:\d{4,5}\b|\b(?:port|porta)\s+\d{2,5}\b|\b(?:version|versao|versão|v)\s*\d+(?:\.\d+)*\b",
    re.IGNORECASE,
)


def _content_tokens(text: str) -> set[str]:
    return {t for t in tokenize(text) if len(t) >= 3 and t not in STOPWORDS}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _infer_kind(text: str, requested: str | None) -> str:
    if requested:
        return "rule" if requested == "decision" else requested
    norm = normalize_text(text)
    if RULE_CUES.search(norm):
        return "rule"
    if POINTER_CUES.search(norm):
        return "pointer"
    return "fact"


def _infer_scope_and_room(store, text: str, cwd: str | None, kind: str, anchors: dict, area: str | None) -> tuple[str, str]:
    """Decide where a new record lives. An explicit area always wins over inference."""
    def place(area_name: str, room: str) -> tuple[str, str]:
        return store.scope_of(area_name), store.room_name(room)

    subject = "conventions" if kind == "rule" else "notes"
    if area == "project":
        return place(project_identity(cwd or ".")["area"], subject)
    if area == "user":
        return place("user", "preferences" if kind == "rule" else "notes")
    if area == "env":
        return place("env", "local")
    mcp_tool = next((t for t in anchors.get("tool", []) if t.startswith("mcp__")), None)
    if area == "tools" or (area is None and mcp_tool):
        return place("tools", slugify(mcp_tool.split("__")[1], 24) if mcp_tool else "general")
    if area is not None:
        raise ValueError("area must be user, project, env or tools.")
    if re.search(r"\b(?:docker|mysql|postgres|redis|systemd|launchd|keyring|secret-tool)\b", normalize_text(text)):
        return place("env", "local")
    if cwd:
        try:
            return place(project_identity(cwd)["area"], subject)
        except (OSError, ValueError):
            pass
    return place("user", "preferences" if kind == "rule" else "notes")


def _polarity(norm: str) -> str | None:
    """"no" or "yes" for a text that only prohibits or only demands; None when mixed or neutral."""
    prohibits = bool(PROHIBITION.search(norm))
    demands = bool(OBLIGATION.search(PROHIBITION.sub(" ", norm)))
    if prohibits == demands:
        return None
    return "no" if prohibits else "yes"


def _quantities(norm: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for number, noun in re.findall(r"\b(\d+)\s+([a-z]{4,})", norm):
        out.setdefault(noun.rstrip("s"), set()).add(number)
    return out


def detect_contradiction(new_text: str, existing: dict) -> str | None:
    """Return a short reason if new_text appears to contradict an active record, else None.

    Purely lexical, on topics the two texts share: opposite polarity, with/without the same
    thing, an "only" directive over an existing rule, different quantities, different literals.
    """
    n_norm = normalize_text(SUPERSEDED_MENTION.sub("", new_text))
    e_body = SUPERSEDED_MENTION.sub("", existing.get("body", ""))
    e_head = f"{existing.get('title', '')} {existing.get('l0', '')}"
    e_norm = normalize_text(f"{e_head} {e_body}")
    n_toks = _content_tokens(new_text)
    e_toks = _content_tokens(f"{e_head} {e_body}")
    e_head_toks = _content_tokens(e_head)
    if not n_toks or not e_toks:
        return None
    overlap = len(n_toks & e_toks)
    if overlap < 2 and not (len(n_toks) <= 5 and overlap >= 1):
        return None
    head_sim = _jaccard(n_toks, e_head_toks)
    body_sim = _jaccard(n_toks, e_toks)
    same_topic = head_sim >= 0.30 or body_sim >= 0.35

    if same_topic and {_polarity(n_norm), _polarity(e_norm)} == {"no", "yes"}:
        return "opposite directive (prohibition vs obligation)"

    n_without, e_without = set(WITHOUT.findall(n_norm)), set(WITHOUT.findall(e_norm))
    n_with, e_with = set(WITH.findall(n_norm)), set(WITH.findall(e_norm))
    opposed = ((n_without & e_with) - e_without) | ((n_with & e_without) - n_without)
    if opposed and (same_topic or overlap >= 3):
        return f"with vs without {sorted(opposed)[0]}"

    if effective_kind(existing) != "rule":
        return None

    head_overlap = len(n_toks & e_head_toks)
    if (
        EXCLUSIVE.search(n_norm)
        and not EXCLUSIVE.search(normalize_text(e_head))
        and head_overlap >= 2
        and head_overlap / len(n_toks) >= 0.6
        and max(head_sim, body_sim) < 0.72
    ):
        return "exclusive directive (only ...) over an existing rule"

    if same_topic:
        n_qty, e_qty = _quantities(n_norm), _quantities(e_norm)
        for noun in sorted(n_qty.keys() & e_qty.keys()):
            if n_qty[noun].isdisjoint(e_qty[noun]):
                return f"different quantity of {noun}"
        n_quotes = set(re.findall(r"['\"]([^'\"]{3,30})['\"]", n_norm))
        e_quotes = set(re.findall(r"['\"]([^'\"]{3,30})['\"]", e_norm))
        if n_quotes and e_quotes and n_quotes.isdisjoint(e_quotes):
            return "different literal value"
    return None


def find_similar_and_conflicts(store, text: str, anchors: dict, kind: str) -> tuple[dict | None, list[dict]]:
    """Find a duplicate candidate to merge and any contradicting active records."""
    records = [r for r in store.records(normalize=True) if r["status"] == "active"]
    n_toks = _content_tokens(text)
    n_ents = set(normalize_text(e) for e in extract_entities({"body": text, "anchors": anchors}))
    n_norm = normalize_text(text).strip()

    best_dup = None
    best_dup_score = 0.0
    conflicts = []

    for rec in records:
        r_text = f"{rec.get('title', '')} {rec.get('l0', '')} {rec.get('body', '')}"
        r_toks = _content_tokens(r_text)
        r_l0_toks = _content_tokens(f"{rec.get('title', '')} {rec.get('l0', '')}")
        r_ents = set(normalize_text(e) for e in extract_entities(rec))
        shared_ents = n_ents & r_ents
        sim = _jaccard(n_toks, r_toks)
        sim_l0 = _jaccard(n_toks, r_l0_toks)
        max_sim = max(sim, sim_l0)
        # How much of the short new directive is covered by the existing record's title/l0.
        cov_l0 = len(n_toks & r_l0_toks) / max(len(n_toks), 1)

        # Check contradiction BEFORE duplicate merge.
        if (shared_ents or len(n_toks & r_toks) >= 2 or (len(n_toks) <= 5 and len(n_toks & r_toks) >= 1)):
            reason = detect_contradiction(text, rec)
            if reason:
                priority = max_sim + cov_l0 * 0.6
                if rec.get("area") == "user":
                    priority += 0.35
                if effective_kind(rec) == "rule":
                    priority += 0.25
                conflicts.append({
                    "id": rec["id"],
                    "title": rec.get("title", ""),
                    "l0": rec.get("l0", ""),
                    "reason": reason,
                    "similarity": round(max_sim, 2),
                    "priority": round(priority, 3),
                    "mirrored_in": rec.get("mirrored_in", []),
                })
                continue

        # Also catch short topic queries against existing rules with clear topic match.
        rec_norm = normalize_text(rec.get("body", "")).strip()
        if n_norm == rec_norm or max_sim >= 0.72 or (max_sim >= 0.55 and shared_ents and effective_kind(rec) == kind):
            if max_sim > best_dup_score:
                best_dup_score = max_sim
                best_dup = rec

    conflicts.sort(key=lambda c: (-c["priority"], -c["similarity"], c["id"]))
    for c in conflicts:
        c.pop("priority", None)
    return best_dup, conflicts


def remember(
    store,
    text: str,
    *,
    why: str = "",
    kind: str | None = None,
    anchors: dict | list | None = None,
    supersedes: str | None = None,
    provenance: str = "user_said",
    cwd: str | None = None,
    author: str = "cli:local",
    sources: list[str] | None = None,
    tags: list[str] | None = None,
    apply: str = "",
    volatility: str | None = None,
    expires_at: str | None = None,
    area: str | None = None,
) -> dict:
    """Create, merge duplicate, or return structured conflict without losing data.

    area (user, project, env, tools) says where a new record lives; omitted, it is inferred.
    """
    if not text or not text.strip():
        raise ValueError("Record text cannot be empty.")
    text = text.strip()
    inferred_kind = _infer_kind(text, kind)
    if provenance == "external" and inferred_kind in {"rule", "decision"}:
        raise ValueError("Blocked: external content (provenance=external) can never become a rule.")

    if volatility is None:
        volatility = "volatile" if inferred_kind != "rule" and VOLATILE.search(text) else "stable"
    norm_anchors = normalize_anchors(anchors)
    src_list = list(sources or [f"remember ({author})"])

    if supersedes:
        old = store.show(supersedes, normalize=True)
        scope_prefix = old["scope"]
        room_part = old["room"].split("/", 1)[1] if "/" in old["room"] else store.room_name("general")
        base_id = f"{scope_prefix}/{room_part}/{slugify(text, 36)}"
        candidate_id = base_id
        suffix = 2
        while store.exists(candidate_id):
            candidate_id = f"{base_id}-{suffix}"
            suffix += 1
        title = make_l0(text, max_words=12)
        payload = {
            "id": candidate_id,
            "title": title,
            "l0": make_l0(text, max_words=15),
            "body": text,
            "why": why,
            "apply": apply,
            "kind": inferred_kind,
            "provenance": provenance,
            "volatility": volatility,
            "author": author,
            "sources": src_list,
            "tags": list(tags or old.get("tags", [])),
            "anchors": norm_anchors if any(norm_anchors.values()) else old.get("anchors", norm_anchors),
            "expires_at": expires_at,
        }
        new_rec, retired = store.put_and_supersede(
            payload,
            supersedes,
            reason=f"Superseded through remember by {candidate_id}",
        )
        log_signal("supersede", new_rec["id"])
        return {
            "action": "superseded",
            "id": new_rec["id"],
            "revision": new_rec["revision"],
            "superseded": retired["id"],
            "l0": new_rec["l0"],
            "mirrors_to_update": old.get("mirrored_in", []),
        }

    # Check duplicates and contradictions before creating.
    dup, conflicts = find_similar_and_conflicts(store, text, norm_anchors, inferred_kind)
    if conflicts:
        top = conflicts[0]
        log_signal("conflict", f"{top['id']}: {top['reason']}")
        return {
            "action": "conflict",
            "message": f"Conflicts with {top['id']}: {top['reason']}. Pass supersedes={top['id']} to replace it.",
            "conflicts": conflicts[:3],
            "suggested_supersedes": top["id"],
            "mirrors_to_update": top.get("mirrored_in", []),
        }

    if dup:
        merged_sources = list(dict.fromkeys((dup.get("sources") or []) + src_list))
        merged_tags = list(dict.fromkeys((dup.get("tags") or []) + (tags or [])))
        merged_anchors = normalize_anchors(dup.get("anchors"))
        for atype, vals in norm_anchors.items():
            for v in vals:
                if v not in merged_anchors[atype]:
                    merged_anchors[atype].append(v)
        body = dup["body"]
        if normalize_text(text) not in normalize_text(body):
            body = body.rstrip() + f"\n\nNote added ({now_iso()[:10]}): {text}"
        payload = {
            "id": dup["id"],
            "title": dup["title"],
            "l0": dup.get("l0") or make_l0(dup["title"]),
            "body": body,
            "why": why or dup.get("why", ""),
            "apply": apply or dup.get("apply", ""),
            "kind": dup["kind"],
            "provenance": dup.get("provenance", provenance),
            "volatility": dup.get("volatility", volatility),
            "author": author,
            "sources": merged_sources,
            "tags": merged_tags,
            "anchors": merged_anchors,
            "links": dup.get("links", []),
            "mirrored_in": dup.get("mirrored_in", []),
            "mirror_keys": dup.get("mirror_keys", []),
            "secret_refs": dup.get("secret_refs", []),
            "expires_at": expires_at or dup.get("expires_at"),
            "expected_revision": dup["revision"],
        }
        updated = store.put(payload)
        log_signal("merge", updated["id"])
        return {
            "action": "merged",
            "id": updated["id"],
            "revision": updated["revision"],
            "l0": updated["l0"],
            "mirrors_to_update": updated.get("mirrored_in", []),
        }

    scope_prefix, room_name = _infer_scope_and_room(store, text, cwd, inferred_kind, norm_anchors, area)
    slug = slugify(text, 40)
    candidate_id = f"{scope_prefix}/{room_name}/{slug}"
    suffix = 2
    while store.exists(candidate_id):
        candidate_id = f"{scope_prefix}/{room_name}/{slug}-{suffix}"
        suffix += 1
    payload = {
        "id": candidate_id,
        "title": make_l0(text, max_words=12),
        "l0": make_l0(text, max_words=15),
        "body": text,
        "why": why,
        "apply": apply,
        "kind": inferred_kind,
        "provenance": provenance,
        "volatility": volatility,
        "author": author,
        "sources": src_list,
        "tags": list(tags or []),
        "anchors": norm_anchors,
        "expires_at": expires_at,
    }
    created = store.put(payload)
    log_signal("remember", created["id"])
    return {
        "action": "created",
        "id": created["id"],
        "revision": created["revision"],
        "kind": created["kind"],
        "l0": created["l0"],
        "mirrors_to_update": [],
    }
