"""Evaluate Loci retrieval quality, budgets, latency (1x & 10x), guards, and contradictions."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from loci.consolidate import consolidate
from loci.hooks import process_hook
from loci.remember import remember
from loci.retrieval import search_records
from loci.schema import DEFAULT_BUDGETS, estimate_tokens, short_id
from loci.store import Store

from fixture import build_fixture


def parse_eval_yaml(path: Path) -> list[dict]:
    """Minimal safe parser for eval/queries.yaml list-of-mappings format."""
    items: list[dict] = []
    cur: dict | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- "):
            if cur is not None:
                items.append(cur)
            cur = {}
            rest = line[2:].strip()
            if ":" in rest:
                k, v = rest.split(":", 1)
                cur[k.strip()] = _parse_val(v.strip())
        elif cur is not None and ":" in line:
            k, v = line.split(":", 1)
            cur[k.strip()] = _parse_val(v.strip())
    if cur is not None:
        items.append(cur)
    return items


def _parse_val(raw: str):
    if raw.lower() == "true":
        return True
    if raw.lower() == "false":
        return False
    if raw.startswith("[") and raw.endswith("]"):
        return json.loads(raw)
    if raw.isdigit():
        return int(raw)
    if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
        return json.loads(raw) if raw.startswith('"') else raw[1:-1]
    return raw


def _match_id(rid: str, expected: list[str]) -> bool:
    sid = short_id(rid)
    return any(rid == e or sid == e for e in expected)


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, int(round(0.95 * (len(s) - 1))))
    return s[idx]


def _build_synthetic_10x(src_root: Path, dst_root: Path) -> None:
    if dst_root.exists():
        shutil.rmtree(dst_root)
    shutil.copytree(src_root, dst_root)
    store = Store(dst_root)
    base_records = [r for r in store.records(normalize=True) if r["status"] == "active"]
    target_new = max(0, len(base_records) * 9)
    with store.lock():
        for i in range(target_new):
            tpl = base_records[i % len(base_records)]
            new_id = f"sessions/synthetic-{i // 50}/note-{i}"
            path = dst_root / (new_id + ".md")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            rec = {
                "id": new_id,
                "scope": f"sessions/synthetic-{i // 50}",
                "area": f"session:synthetic-{i // 50}",
                "room": f"session:synthetic-{i // 50}/general",
                "title": f"Synthetic note {i} about {tpl.get('title', 'record')[:40]}",
                "l0": f"synthetic {i}: filler context",
                "kind": "fact",
                "status": "active",
                "revision": 1,
                "provenance": "observed",
                "volatility": "stable",
                "sources": ["synthetic eval"],
                "tags": ["synthetic"],
                "anchors": {"path": [], "command": [], "tool": [], "topic": []},
                "links": [],
                "secret_refs": [],
                "mirrored_in": [],
                "created_at": "2026-12-01T00:00:00+00:00",
                "updated_at": "2026-12-01T00:00:00+00:00",
                "verified_at": "2026-12-01T00:00:00+00:00",
            }
            path.write_text(
                "---\n" + json.dumps(rec, ensure_ascii=False, indent=2) + "\n---\n"
                + f"Synthetic content {i} for the 10x scale benchmark.\n",
                encoding="utf-8",
            )
        store._reindex()


def run_eval(root: Path | None, queries_path: Path, run_10x: bool = True) -> dict:
    cases = parse_eval_yaml(queries_path)
    fixture_tmp = None
    project_cwd = None
    if root is None:
        fixture_tmp = tempfile.TemporaryDirectory()
        root, project_cwd = build_fixture(Path(fixture_tmp.name))
    for case in cases:
        if case.get("cwd") == "{project}":
            case["cwd"] = str(project_cwd) if project_cwd else None
    tmp_state = tempfile.TemporaryDirectory()
    os.environ["LOCI_STATE_DIR"] = tmp_state.name
    try:
        # Work on a disposable clone so conflict/guard/consolidate tests never mutate the target store.
        work_tmp = tempfile.TemporaryDirectory()
        work_root = Path(work_tmp.name) / "store"
        shutil.copytree(root, work_root)
        store = Store(work_root)
        store.reindex()  # measure the indexed path, as a deployed install runs it

        search_total = 0
        recall3_hits = 0
        top1_hits = 0
        budget_total = 0
        budget_ok = 0
        latencies_ms: list[float] = []
        failures: list[str] = []
        special_ok: dict[str, bool] = {}
        noise_total = 0
        noise_ok = 0

        for case in cases:
            cid = case["id"]
            mode = case["mode"]
            expect = case.get("expect", [])
            cwd = case.get("cwd") or str(work_root)

            if mode == "search":
                search_total += 1
                t0 = time.perf_counter()
                hits = search_records(store, query=case["query"], cwd=cwd, limit=5)
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                ids = [h.record["id"] for h in hits]
                in_top3 = any(_match_id(rid, expect) for rid in ids[:3])
                in_top1 = bool(ids) and _match_id(ids[0], expect)
                if in_top3:
                    recall3_hits += 1
                else:
                    failures.append(f"{cid}: recall@3 failed (expected={expect}, got={[short_id(x) for x in ids[:3]]})")
                if in_top1:
                    top1_hits += 1
                elif case.get("top1_required"):
                    failures.append(f"{cid}: required top@1 failed (got={short_id(ids[0]) if ids else 'nothing'})")

            elif mode == "pretool":
                budget_total += 1
                max_tok = case.get("max_tokens", DEFAULT_BUDGETS["tool"])
                t_in = {}
                if "command" in case:
                    t_in["command"] = case["command"]
                if "path" in case:
                    t_in["file_path"] = case["path"]
                t0 = time.perf_counter()
                resp = process_hook(store, "claude", "PreToolUse", {
                    "cwd": cwd, "session_id": f"eval-{cid}", "tool_name": case["tool"], "tool_input": t_in
                })
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                text = resp.get("hookSpecificOutput", {}).get("additionalContext", "")
                toks = estimate_tokens(text)
                if toks <= max_tok and text:
                    budget_ok += 1
                else:
                    failures.append(f"{cid}: budget failed ({toks}/{max_tok} tokens)")
                found = [e for e in expect if e in text]
                ok = len(found) == len(expect) if case.get("expect_all") else bool(found)
                if not ok:
                    failures.append(f"{cid}: missing {set(expect) - set(found)} in: {text!r}")
                else:
                    # Also count toward recall/top1 tracking.
                    search_total += 1
                    recall3_hits += 1
                    if expect and expect[0] in text.splitlines()[1 if text.startswith("⌖") else 0]:
                        top1_hits += 1

            elif mode == "prompt":
                resp = process_hook(store, "claude", "UserPromptSubmit", {
                    "cwd": cwd, "session_id": f"eval-{cid}", "prompt": case["query"]
                })
                text = resp.get("hookSpecificOutput", {}).get("additionalContext", "")
                special_ok[cid] = any(f"·id {e}" in text for e in expect)
                if not special_ok[cid]:
                    failures.append(f"{cid}: expected {expect} in the prompt context, got: {text!r}")

            elif mode == "session_start":
                budget_total += 1
                max_tok = case.get("max_tokens", DEFAULT_BUDGETS["session_start"])
                resp = process_hook(store, "claude", "SessionStart", {"cwd": cwd, "session_id": f"eval-{cid}"})
                text = resp.get("hookSpecificOutput", {}).get("additionalContext", "")
                toks = estimate_tokens(text)
                if toks <= max_tok and text:
                    budget_ok += 1
                else:
                    failures.append(f"{cid}: SessionStart budget failed ({toks}/{max_tok} tokens)")
                if expect and not any(e in text for e in expect):
                    failures.append(f"{cid}: expected {expect} missing from the starting map")

            elif mode == "dedup":
                sid = "eval-dedup"
                r1 = process_hook(store, "claude", "PreToolUse", {"cwd": cwd, "session_id": sid, "tool_name": case["tool"], "tool_input": {}})
                r2 = process_hook(store, "claude", "PreToolUse", {"cwd": cwd, "session_id": sid, "tool_name": case["tool"], "tool_input": {}})
                ok = bool(r1) and r2 == {}
                special_ok[cid] = ok
                if not ok:
                    failures.append(f"{cid}: second call injected content: {r2!r}")

            elif mode == "conflict":
                res = remember(store, case["query"], kind="rule", provenance="user_said")
                ok = res.get("action") == "conflict" and any(
                    _match_id(c["id"], expect) for c in res.get("conflicts", [])
                )
                special_ok[cid] = ok
                if not ok:
                    failures.append(f"{cid}: expected conflict not detected: {res!r}")

            elif mode == "noise":
                # Nothing relevant in memory: the hook must inject no record line at all.
                noise_total += 1
                if "tool" in case:
                    t_in = {"command": case["command"]} if "command" in case else {}
                    resp = process_hook(store, "claude", "PreToolUse", {
                        "cwd": cwd, "session_id": f"eval-{cid}", "tool_name": case["tool"], "tool_input": t_in
                    })
                else:
                    resp = process_hook(store, "claude", "UserPromptSubmit", {
                        "cwd": cwd, "session_id": f"eval-{cid}", "prompt": case["query"]
                    })
                text = resp.get("hookSpecificOutput", {}).get("additionalContext", "")
                injected = [ln for ln in text.splitlines() if ln.startswith("[")]
                if injected:
                    failures.append(f"{cid}: noise injected for an unrelated request: {injected}")
                else:
                    noise_ok += 1

            elif mode == "external_guard":
                try:
                    remember(store, case["query"], kind="rule", provenance="external")
                    special_ok[cid] = False
                    failures.append(f"{cid}: provenance=external became a rule!")
                except ValueError:
                    special_ok[cid] = True

        # Check contradictions after consolidate --apply
        cons = consolidate(store, apply=True)
        unflagged = cons.get("unflagged_contradictions", 0)

        p95_1x = _p95(latencies_ms)
        p95_10x = None
        count_10x = None
        if run_10x:
            syn_root = Path(work_tmp.name) / "store_10x"
            _build_synthetic_10x(root, syn_root)
            syn_store = Store(syn_root)
            syn_store.reindex()
            count_10x = len(syn_store.records())
            lat_10x = []
            for case in cases:
                if case["mode"] == "search":
                    t0 = time.perf_counter()
                    search_records(syn_store, query=case["query"], cwd=case.get("cwd"), limit=5)
                    lat_10x.append((time.perf_counter() - t0) * 1000.0)
            p95_10x = _p95(lat_10x)

        recall3 = recall3_hits / max(search_total, 1)
        top1 = top1_hits / max(search_total, 1)
        budget_rate = budget_ok / max(budget_total, 1)
        passed = (
            recall3 >= 0.90
            and top1 >= 0.75
            and budget_rate == 1.0
            and p95_1x < 150.0
            and (p95_10x is None or p95_10x < 400.0)
            and all(special_ok.values())
            and unflagged == 0
            and noise_ok == noise_total
        )
        work_tmp.cleanup()
        return {
            "passed": passed,
            "cases": len(cases),
            "recall_at_3": round(recall3, 4),
            "top_1": round(top1, 4),
            "budget_compliance": round(budget_rate, 4),
            "p95_ms_1x": round(p95_1x, 2),
            "p95_ms_10x": round(p95_10x, 2) if p95_10x is not None else None,
            "records_10x": count_10x,
            "mean_ms_1x": round(statistics.mean(latencies_ms), 2) if latencies_ms else 0.0,
            "special_checks": special_ok,
            "unflagged_contradictions": unflagged,
            "noise_free": f"{noise_ok}/{noise_total}",
            "failures": failures,
        }
    finally:
        tmp_state.cleanup()
        if fixture_tmp:
            fixture_tmp.cleanup()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, help="store to evaluate, on a copy (default: the synthetic store of eval/fixture.py)")
    parser.add_argument("--queries", type=Path, default=ROOT / "eval/queries.yaml")
    parser.add_argument("--no-10x", action="store_true")
    args = parser.parse_args()
    report = run_eval(args.root, args.queries, run_10x=not args.no_10x)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
