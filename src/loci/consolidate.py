"""Consolidation: automatic hygiene plus reviewable proposals (--apply)."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from .entities import extract_entities
from .remember import _content_tokens, _jaccard, detect_contradiction
from .schema import effective_kind, is_episode_expired, make_l0, now_iso, parse_iso
from .stats import get_stats


def consolidate(store, apply: bool = False) -> dict:
    """Run automatic maintenance and produce (optionally apply) structural proposals."""
    now = datetime.now(timezone.utc)
    automatic: dict = {
        "expired_episodes": [],
        "rooms_created": [],
        "reindexed": False,
    }
    proposals: dict = {
        "duplicates": [],
        "contradictions": [],
        "missing_fields": [],
        "never_delivered_90d": [],
        "repeated_episodes": [],
        "promotable_episodes": [],
    }

    # 1. Automatic: expire episodes, create missing _room.md, rebuild index.
    all_records = store.records(normalize=True)
    for rec in all_records:
        if rec["status"] == "active" and is_episode_expired(rec, now):
            store.retire({
                "id": rec["id"],
                "expected_revision": rec["revision"],
                "reason": "Episode expired during consolidation.",
            })
            automatic["expired_episodes"].append(rec["id"])

    all_records = store.records(normalize=True)
    active = [r for r in all_records if r["status"] == "active"]
    with store.lock():
        automatic["rooms_created"] = store.ensure_room_summaries(all_records)
        store._reindex()
        automatic["reindexed"] = True

    # 2. Proposals: duplicates & contradictions among active records.
    for i in range(len(active)):
        r1 = active[i]
        t1 = _content_tokens(f"{r1.get('title', '')} {r1.get('body', '')}")
        e1 = set(extract_entities(r1))
        for j in range(i + 1, len(active)):
            r2 = active[j]
            if r1["scope"] != r2["scope"] and r1["area"] != "user" and r2["area"] != "user":
                continue
            reason = detect_contradiction(f"{r2.get('title', '')} {r2.get('body', '')}", r1)
            if reason and (r1["area"] == r2["area"] or effective_kind(r1) == effective_kind(r2) == "rule"):
                # Skip if already linked as contradicts.
                linked = any(
                    l["type"] == "contradicts" and l["target"] == r2["id"]
                    for l in (r1.get("links") or [])
                ) or any(
                    l["type"] == "contradicts" and l["target"] == r1["id"]
                    for l in (r2.get("links") or [])
                )
                proposals["contradictions"].append({
                    "a": r1["id"],
                    "b": r2["id"],
                    "reason": reason,
                    "flagged": linked,
                })
                continue
            t2 = _content_tokens(f"{r2.get('title', '')} {r2.get('body', '')}")
            sim = _jaccard(t1, t2)
            shared_ents = e1 & set(extract_entities(r2))
            if sim >= 0.78 or (sim >= 0.65 and len(shared_ents) >= 2):
                proposals["duplicates"].append({
                    "keep": r1["id"] if r1["revision"] >= r2["revision"] else r2["id"],
                    "merge": r2["id"] if r1["revision"] >= r2["revision"] else r1["id"],
                    "similarity": round(sim, 2),
                })

    # 3. Missing l0/why/apply/anchors.
    for rec in active:
        missing = []
        raw = store.show(rec["id"], normalize=False)
        if not raw.get("l0"):
            missing.append("l0")
        if effective_kind(rec) == "rule" and not raw.get("why"):
            missing.append("why")
        if effective_kind(rec) == "rule" and not raw.get("apply"):
            missing.append("apply")
        if missing:
            proposals["missing_fields"].append({
                "id": rec["id"],
                "missing": missing,
                "suggested_l0": make_l0(rec.get("title", ""), rec.get("body", "")),
            })

    # 4. Never delivered > 90 days.
    stats = get_stats(store)
    served_map = stats["served_map"]
    for rec in active:
        if served_map.get(rec["id"], {}).get("served", 0) > 0:
            continue
        created = parse_iso(rec.get("created_at"))
        if created and (now - created).days >= 90:
            proposals["never_delivered_90d"].append(rec["id"])

    # 5. Repeated patterns in >= 3 sessions/episodes.
    entity_episodes: Counter[str] = Counter()
    for rec in active:
        if rec["area"].startswith("session:") or effective_kind(rec) == "episode":
            for ent in set(extract_entities(rec)):
                if len(ent) >= 6:
                    entity_episodes[ent] += 1
    for ent, count in entity_episodes.most_common(10):
        if count >= 3:
            proposals["repeated_episodes"].append({"entity": ent, "episodes": count})

    applied: dict = {"contradictions_flagged": 0, "fields_filled": 0}
    if apply:
        # Safely apply non-destructive enrichments: flag unlinked contradictions and fill missing l0.
        for item in proposals["contradictions"]:
            if not item["flagged"]:
                try:
                    store.add_link(item["a"], "contradicts", item["b"])
                    applied["contradictions_flagged"] += 1
                except ValueError:
                    pass
        for item in proposals["missing_fields"]:
            if "l0" in item["missing"]:
                try:
                    raw = store.show(item["id"], normalize=False)
                    raw["l0"] = item["suggested_l0"]
                    raw["expected_revision"] = raw["revision"]
                    raw.pop("status", None)
                    raw.pop("revision", None)
                    raw.pop("scope", None)
                    raw.pop("created_at", None)
                    raw.pop("updated_at", None)
                    store.put(raw)
                    applied["fields_filled"] += 1
                except ValueError:
                    pass

    return {
        "automatic": automatic,
        "proposals": proposals,
        "applied": applied if apply else None,
        "unflagged_contradictions": sum(1 for c in proposals["contradictions"] if not c["flagged"]) if not apply else 0,
    }


def format_consolidate_report(report: dict) -> str:
    auto = report["automatic"]
    prop = report["proposals"]
    lines = [
        "Loci consolidation",
        f"- Automatic: index rebuilt={auto['reindexed']}, expired episodes={len(auto['expired_episodes'])}, rooms created={len(auto['rooms_created'])}",
        f"- Proposals: duplicates={len(prop['duplicates'])}, contradictions={len(prop['contradictions'])}, missing fields={len(prop['missing_fields'])}, never delivered in 90d={len(prop['never_delivered_90d'])}, repeated patterns={len(prop['repeated_episodes'])}",
    ]
    for c in prop["contradictions"][:10]:
        mark = "flagged" if c["flagged"] else "NEW"
        lines.append(f"  [conflict {mark}] {c['a']} <> {c['b']} ({c['reason']})")
    for d in prop["duplicates"][:10]:
        lines.append(f"  [duplicate {d['similarity']}] keep {d['keep']} / merge {d['merge']}")
    for r in prop["repeated_episodes"][:5]:
        lines.append(f"  [suggested lesson] {r['entity']} appears in {r['episodes']} episodes")
    if report.get("applied"):
        ap = report["applied"]
        lines.append(f"- Applied: contradictions flagged={ap['contradictions_flagged']}, l0 filled={ap['fields_filled']}")
    return "\n".join(lines)
