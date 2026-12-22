"""Loci command line."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .consolidate import consolidate, format_consolidate_report
from .format import SessionState, format_header, format_record_line, render_hits, render_session_map
from .remember import remember
from .retrieval import search_records
from .routes import list_routes, match_active_route
from .schema import DEFAULT_BUDGETS, Conflict, normalize_anchors, project_identity
from .stats import get_stats, log_injection, log_l2_open
from .store import Store
from .vault import Vault


def _read_stdin_json():
    try:
        return json.load(sys.stdin)
    except (ValueError, UnicodeError):
        raise ValueError("Invalid JSON on standard input; content not shown.") from None


def _print_out(data, as_json: bool, text: str = "") -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(text)


def _choose_clients():
    """Ask which clients to set up; Enter takes every detected one."""
    from .clients import load_clients
    from .setup import select_clients

    clients = list(load_clients().values())
    print("Clients:")
    for number, client in enumerate(clients, start=1):
        print(f"  {number}. {client.name}{' [detected]' if client.detected else ''}")
    answer = input("Numbers or ids separated by commas (Enter = all detected): ").strip()
    if not answer:
        return select_clients()
    names = [
        clients[int(part) - 1].id if part.isdigit() and 1 <= int(part) <= len(clients) else part
        for part in (p.strip() for p in answer.split(","))
    ]
    return select_clients(",".join(names))


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="loci", description="Loci: local memory shared by your coding agents")
    root.add_argument("--root", type=Path, help="store folder (default: $LOCI_HOME or ~/.local/share/loci/store)")
    root.add_argument("--json", action="store_true", help="print JSON")
    cmds = root.add_subparsers(dest="command", required=True)

    recall = cmds.add_parser("recall", help="search records, optionally by path, command, tool or topic")
    recall.add_argument("query", nargs="?", default="")
    recall.add_argument("--cwd", default=".")
    recall.add_argument("--path", action="append", default=[])
    recall.add_argument("--cmd", action="append", default=[], dest="cmds")
    recall.add_argument("--tool", action="append", default=[])
    recall.add_argument("--topic", action="append", default=[])
    recall.add_argument("--scope")
    recall.add_argument("--tag")
    recall.add_argument("--level", choices=["L0", "L1", "L2", "l0", "l1", "l2"], default="L0")
    recall.add_argument("--budget", type=int, default=DEFAULT_BUDGETS["prompt"])
    recall.add_argument("--limit", type=int, default=10)
    recall.add_argument("--session")
    recall.add_argument("--history", action="store_true")
    recall.add_argument("--force", action="store_true")

    show = cmds.add_parser("show", help="read a full record (L2)")
    show.add_argument("id")
    show.add_argument("--level", choices=["L0", "L1", "L2", "l0", "l1", "l2"], default="L2")

    rem = cmds.add_parser("remember", help="save, merge a duplicate, or report a conflict")
    rem.add_argument("text")
    rem.add_argument("--why", default="")
    rem.add_argument("--apply", default="")
    rem.add_argument("--kind", choices=["rule", "fact", "hypothesis", "pointer", "route", "episode", "decision"])
    rem.add_argument("--anchor", action="append", default=[], help="type:pattern (path, command, tool, topic)")
    rem.add_argument("--supersedes")
    rem.add_argument("--area", choices=["user", "project", "env", "tools"], help="where the record lives (default: inferred)")
    rem.add_argument("--provenance", default="user_said", choices=["user_said", "observed", "external", "inferred"])
    rem.add_argument("--volatility", default="stable", choices=["stable", "volatile"])
    rem.add_argument("--cwd", default=".")
    rem.add_argument("--tag", action="append", default=[])
    rem.add_argument("--source", action="append", default=[])
    rem.add_argument("--author", default="cli:local")
    rem.add_argument("--expires-at")

    upd = cmds.add_parser("update", help="update a record from JSON on stdin")
    upd.add_argument("id", nargs="?")

    fgt = cmds.add_parser("forget", help="retire or replace a record, keeping its history")
    fgt.add_argument("id")
    fgt.add_argument("--reason", required=True)
    fgt.add_argument("--replacement")

    lnk = cmds.add_parser("link", help="link two records or entities")
    lnk.add_argument("source")
    lnk.add_argument("type", choices=["supersedes", "contradicts", "related", "applies_to"])
    lnk.add_argument("target")

    trc = cmds.add_parser("trace", help="show what replaced a record and its links")
    trc.add_argument("id")

    mp = cmds.add_parser("map", help="starting map: user rules and project rooms")
    mp.add_argument("--cwd", default=".")
    mp.add_argument("--budget", type=int, default=DEFAULT_BUDGETS["session_start"])
    mp.add_argument("--session")

    rt = cmds.add_parser("route", help="list routes or find the active one")
    rt.add_argument("query", nargs="?", default="")
    rt.add_argument("--cwd", default=".")

    cons = cmds.add_parser("consolidate", help="run maintenance and list proposals")
    cons.add_argument("--apply", action="store_true")

    cmds.add_parser("stats", help="local usage metrics")

    cmds.add_parser("reindex", help="rebuild the SQLite index from the Markdown files")
    cmds.add_parser("doctor", help="check store, index, vault, clients and mirrors")

    cmds.add_parser("clients", help="list supported agents and which ones are on this machine")

    setup = cmds.add_parser("setup", help="plug Loci into your agents (idempotent)")
    setup.add_argument("--clients", help="comma-separated ids, or all (default: the detected ones)")
    setup.add_argument("--yes", "-y", action="store_true", help="do not ask; use the detected clients")
    setup.add_argument("--dry-run", action="store_true")

    uninst = cmds.add_parser("uninstall", help="remove Loci from your agents, keeping your records")
    uninst.add_argument("--clients", help="comma-separated ids (default: all)")
    uninst.add_argument("--dry-run", action="store_true")

    sec = cmds.add_parser("secret", help="keep credentials in the system vault")
    secs = sec.add_subparsers(dest="operation", required=True)
    secs.add_parser("set", help="JSON {id,value} on stdin")
    run = secs.add_parser("run", help="run a command with secrets in its environment, masked in its output")
    run.add_argument("--env", action="append", required=True, metavar="NAME=ID")
    run.add_argument("argv", nargs=argparse.REMAINDER)

    hk = cmds.add_parser("hook", help="hook entry point called by the clients")
    # Free text on purpose: argparse exits with 2 on a bad choice, which some clients treat as "block".
    hk.add_argument("client", help="client id, or generic")
    hk.add_argument("event", help="event name as the client spells it")

    cmds.add_parser("mcp", help="start the stdio MCP server")
    return root


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(raw_argv)
    store = Store(args.root)
    as_json = bool(args.json)

    try:
        if args.command == "hook":
            from .hooks import handle_hook_cli
            return handle_hook_cli(store, args.client, args.event)

        if args.command == "mcp":
            from .mcp_server import run_server
            return run_server(store.root)

        if args.command == "recall":
            anchors = normalize_anchors({
                "path": args.path,
                "command": args.cmds,
                "tool": args.tool,
                "topic": args.topic,
            })
            hits = search_records(
                store,
                query=args.query,
                cwd=args.cwd,
                anchors=anchors,
                scope=args.scope,
                tag=args.tag,
                limit=args.limit,
                include_history=args.history,
            )
            proj = None
            try:
                proj = project_identity(args.cwd)
            except (OSError, ValueError):
                pass
            route = match_active_route(store, anchors=anchors, query=args.query)
            header = format_header(project=proj, route=route)
            session = SessionState(store.root, args.session) if args.session else None
            text, delivered, tokens = render_hits(
                hits,
                level=args.level.upper(),
                budget=args.budget,
                header=header,
                session=session,
                force=args.force,
            )
            if delivered:
                log_injection("recall", tokens, [rid for rid, _ in delivered], client="cli", session_id=args.session)
            payload = {
                "tokens": tokens,
                "count": len(hits),
                "delivered": [rid for rid, _ in delivered],
                "results": [
                    {
                        "id": h.record["id"],
                        "kind": h.record.get("kind"),
                        "l0": h.record.get("l0"),
                        "score": round(h.score, 3),
                        "reason": h.reason,
                        "stale_check": h.stale_check,
                    }
                    for h in hits
                ],
                "rendered": text,
            }
            _print_out(payload, as_json, text or "(no relevant records)")
            return 0

        if args.command == "show":
            rec = store.show(args.id, normalize=True)
            if args.level.upper() == "L2":
                log_l2_open(rec["id"])
            text = format_record_line(rec, level=args.level.upper())
            _print_out(rec, as_json, text)
            return 0

        if args.command == "remember":
            res = remember(
                store,
                args.text,
                why=args.why,
                apply=args.apply,
                kind=args.kind,
                anchors=args.anchor or None,
                supersedes=args.supersedes,
                provenance=args.provenance,
                volatility=args.volatility,
                cwd=args.cwd,
                author=args.author,
                tags=args.tag or None,
                sources=args.source or None,
                expires_at=args.expires_at,
                area=args.area,
            )
            msg = f"{res['action']}: {res.get('id', res.get('suggested_supersedes', ''))}"
            if res.get("message"):
                msg = res["message"]
            if res.get("mirrors_to_update"):
                msg += "\nmirrors to update: " + ", ".join(res["mirrors_to_update"])
            _print_out(res, as_json, msg)
            return 0

        if args.command == "update":
            data = _read_stdin_json()
            if args.id and not data.get("id"):
                data["id"] = args.id
            rec = store.put(data)
            res = {"id": rec["id"], "revision": rec["revision"], "mirrors_to_update": rec.get("mirrored_in", [])}
            _print_out(res, as_json, f"updated: {rec['id']} (rev {rec['revision']})")
            return 0

        if args.command == "forget":
            cur = store.show(args.id)
            rec = store.retire({
                "id": args.id,
                "expected_revision": cur["revision"],
                "reason": args.reason,
                "replacement": args.replacement,
            })
            res = {
                "id": rec["id"],
                "status": rec["status"],
                "revision": rec["revision"],
                "replacement": rec.get("replacement"),
                "mirrors_to_update": cur.get("mirrored_in", []),
            }
            msg = f"{rec['status']}: {rec['id']} (rev {rec['revision']})"
            if cur.get("mirrored_in"):
                msg += "\nmirrors to update: " + ", ".join(cur["mirrored_in"])
            _print_out(res, as_json, msg)
            return 0

        if args.command == "link":
            rec = store.add_link(args.source, args.type, args.target)
            res = {"id": rec["id"], "revision": rec["revision"], "links": rec["links"]}
            _print_out(res, as_json, f"linked: {args.source} --{args.type}--> {args.target}")
            return 0

        if args.command == "trace":
            rec = store.show(args.id, normalize=True)
            chain = [{"id": rec["id"], "status": rec["status"], "revision": rec["revision"], "replacement": rec.get("replacement")}]
            seen = {rec["id"]}
            nxt = rec.get("replacement")
            while nxt and nxt not in seen:
                seen.add(nxt)
                try:
                    t = store.show(nxt, normalize=True)
                    chain.append({"id": t["id"], "status": t["status"], "revision": t["revision"], "replacement": t.get("replacement")})
                    nxt = t.get("replacement")
                except (OSError, ValueError):
                    break
            data = {"id": rec["id"], "chain": chain, "links": rec.get("links", []), "mirrored_in": rec.get("mirrored_in", [])}
            lines = [f"trace: {rec['id']}"]
            for step in chain:
                lines.append(f"  - {step['id']} ({step['status']}, rev {step['revision']})")
            for l in rec.get("links", []):
                lines.append(f"  {l['type']} → {l['target']}")
            _print_out(data, as_json, "\n".join(lines))
            return 0

        if args.command == "map":
            proj = None
            try:
                proj = project_identity(args.cwd)
            except (OSError, ValueError):
                pass
            session = SessionState(store.root, args.session) if args.session else None
            text, delivered, tokens = render_session_map(store, proj, budget=args.budget, session=session)
            if delivered:
                log_injection("map", tokens, [rid for rid, _ in delivered], client="cli", session_id=args.session)
            _print_out({"tokens": tokens, "delivered": [rid for rid, _ in delivered], "rendered": text}, as_json, text or "(empty)")
            return 0

        if args.command == "route":
            if args.query:
                match = match_active_route(store, query=args.query)
                if not match:
                    _print_out({"route": None}, as_json, "(no matching route)")
                    return 0
                lines = [f"route: {match['name']} ·id {match['id']}"]
                for idx, st in enumerate(match["steps"], start=1):
                    mark = "▶" if idx == match["current_step"] else " "
                    label = st.get("label") if isinstance(st, dict) else str(st)
                    ref = f" ({st['ref']})" if isinstance(st, dict) and st.get("ref") else ""
                    lines.append(f" {mark} {idx}. {label}{ref}")
                _print_out(match, as_json, "\n".join(lines))
            else:
                routes = list_routes(store)
                data = [{"id": r["id"], "title": r["title"], "steps": len(r.get("route_steps") or [])} for r in routes]
                text = "\n".join(f"- {r['id']}: {r['title']} ({r['steps']} steps)" for r in data) or "(no routes)"
                _print_out(data, as_json, text)
            return 0

        if args.command == "consolidate":
            report = consolidate(store, apply=args.apply)
            _print_out(report, as_json, format_consolidate_report(report))
            return 0

        if args.command == "stats":
            data = get_stats(store)
            lines = [
                "Loci metrics",
                f"- Active records: {data['total_active']} (delivered: {data['delivered_unique']}, opened at L2: {data['l2_opened_unique']}, never delivered: {data['never_delivered_count']})",
                f"- Sessions: {data['sessions']} | Tokens injected: {data['total_tokens_injected']}",
                f"- Conflicts: {data['conflicts_detected']} | Merges: {data['merges']} | Repeated corrections: {data['repeat_corrections']}",
            ]
            for ev in data["by_event"]:
                lines.append(f"  {ev['event']}: {ev['count']} calls, {ev['tokens']} tokens, {ev['delivered']} deliveries")
            _print_out(data, as_json, "\n".join(lines))
            return 0

        if args.command == "reindex":
            store.reindex()
            _print_out({"reindexed": True}, as_json, "Index rebuilt.")
            return 0

        if args.command == "doctor":
            from .setup import format_doctor_report, run_doctor
            report = run_doctor(store)
            _print_out(report, as_json, format_doctor_report(report))
            return 0 if report["ok"] else 1

        if args.command == "clients":
            from .clients import load_clients
            data = [
                {"id": c.id, "name": c.name, "detected": c.detected, "mcp": bool(c.mcp),
                 "hooks": list(c.events), "instructions": c.instructions}
                for c in load_clients().values()
            ]
            text = "\n".join(
                f"{'✓' if c['detected'] else '·'} {c['id']}: {c['name']} (" + ", ".join(
                    label for label, on in (("mcp", c["mcp"]), ("hooks", c["hooks"]), ("instructions", c["instructions"])) if on
                ) + ")" for c in data
            )
            _print_out(data, as_json, text)
            return 0

        if args.command in {"setup", "uninstall"}:
            from .setup import format_client_report, run_setup, run_uninstall, select_clients
            if args.command == "setup":
                interactive = args.clients is None and not (args.yes or args.dry_run or as_json) and sys.stdin.isatty()
                clients = _choose_clients() if interactive else select_clients(args.clients)
                report = run_setup(store, clients, dry_run=args.dry_run)
                title = f"Loci setup{' (dry run)' if args.dry_run else ''}: store at {report['store']}"
                if report["backup"]:
                    title += f"\n  backup: {report['backup']}"
            else:
                report = run_uninstall(select_clients(args.clients or "all"), dry_run=args.dry_run)
                title = f"Loci uninstall{' (dry run)' if args.dry_run else ''}: records kept at {store.root}"
            _print_out(report, as_json, f"{title}\n{format_client_report(report)}")
            failed = any(s.startswith("error") for steps in report["clients"].values() for s in steps.values())
            return 1 if failed else 0

        if args.command == "secret":
            vault = Vault(store.root)
            if args.operation == "set":
                data = _read_stdin_json()
                if not isinstance(data, dict) or set(data) != {"id", "value"}:
                    raise ValueError("Send only id and value on standard input.")
                vault.set(data["id"], data["value"])
                _print_out({"id": data["id"], "stored_in": "Secret Service"}, as_json, f"Stored in the vault: {data['id']}")
                return 0
            cmd = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            status = vault.run(args.env, cmd)
            return 128 - status if status < 0 else status

        return 1
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, Conflict) as err:
        msg = str(err) if isinstance(err, ValueError) and not isinstance(err, json.JSONDecodeError) else "Operation unavailable or invalid record."
        print("Error: " + msg, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
