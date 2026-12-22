"""Synthetic palace used by the public evaluation (no personal data).

Builds a small, realistic memory for a fictional project ("acme-app") plus user, tools and
environment records, so retrieval, triggers, budgets, dedup and conflict checks can be measured
by anyone who clones the repository.
"""
from __future__ import annotations

from pathlib import Path

from loci.schema import project_identity
from loci.store import Store

PROJECT_DIR = "acme-app"


def _rec(rid, kind, title, l0, *, why="", apply="", body="", anchors=None, tags=None,
         provenance="user_said", volatility="stable", route_steps=None):
    payload = {
        "id": rid,
        "kind": kind,
        "title": title,
        "l0": l0,
        "why": why,
        "apply": apply,
        "body": body or f"{l0}. {why}".strip(),
        "anchors": anchors or {},
        "tags": tags or [],
        "sources": ["evaluation fixture"],
        "provenance": provenance,
        "volatility": volatility,
        "related": [],
        "secret_refs": [],
        "expected_revision": 0,
    }
    if route_steps:
        payload["route_steps"] = route_steps
    return payload


def build_fixture(base: Path) -> tuple[Path, Path]:
    """Create palace at base/palace and a project dir at base/acme-app. Returns (root, cwd)."""
    root = base / "palace"
    cwd = base / PROJECT_DIR
    cwd.mkdir(parents=True, exist_ok=True)
    store = Store(root)
    store.initialize()
    proj = project_identity(str(cwd))["scope"]

    records = [
        # User preferences
        _rec("user/preferences/commit-no-signature", "rule",
             "Commits without automatic signature, never on main",
             "no automatic signature in commits/PRs; never commit on main",
             why="Clean history and mandatory review before merging.",
             apply="Before git commit or gh pr create: check the branch and the message.",
             anchors={"command": ["git commit*", "gh pr create*"], "topic": ["commit", "pr"]},
             tags=["git", "commit"]),
        _rec("user/preferences/short-answers", "rule",
             "Short, direct answers",
             "short answers; technical detail only on request",
             why="The user reads in a terminal and wants the point first.",
             tags=["style"]),
        _rec("user/tracker/delivery-comment", "rule",
             "Delivery comment on the tracker: 1-3 plain sentences",
             "delivery comment: 1-3 plain sentences; test URL in the Links tab",
             why="Testers know the product but do not program; technical detail clutters the ticket.",
             apply="When moving a ticket to Testing: short comment, environment link in the Links tab.",
             anchors={"tool": ["mcp__tracker__add_comment", "mcp__tracker__update_item"],
                      "topic": ["delivery", "testing", "ACME-*"]},
             tags=["tracker", "delivery", "comment"]),
        _rec("user/credentials/vault", "rule",
             "Credentials only in the system vault",
             "credentials only in the vault (loci secret); never in plain text",
             why="Avoids leaks through history, logs and indexes.",
             anchors={"topic": ["password", "credential", "token"]},
             tags=["security"]),
        # Environment
        _rec("env/postgres-local", "fact",
             "Local Postgres of acme-app",
             "local postgres on port 5433; password in the vault (acme/pg-root)",
             why="The default port is taken by another service.",
             anchors={"command": ["psql*"], "topic": ["postgres", "local database"]},
             tags=["database", "postgres"], volatility="volatile"),
        _rec("env/node-version", "fact",
             "Node version used by the project",
             "Node 22 through mise; nvm is not installed",
             tags=["node", "environment"], volatility="volatile"),
        # Tools
        _rec("tools/tracker/fields", "fact",
             "Tracker API: states and links",
             "update_item takes the state by name; add_link never duplicates a URL",
             anchors={"tool": ["mcp__tracker__update_item"]},
             tags=["tracker", "api"]),
        _rec("tools/tracker/route-deliver", "route",
             "Route: deliver a ticket for testing",
             "deliver route: green tests, commit, environment link, short comment, Testing",
             why="Keeps the link and the comment from being forgotten.",
             anchors={"tool": ["mcp__tracker__update_item"], "topic": ["deliver", "delivery", "testing"]},
             route_steps=["run the tests", "commit on the branch", "environment link in the Links tab",
                          "comment with 1-3 sentences", "move to Testing"],
             tags=["tracker", "route"]),
        # Project
        _rec(f"{proj}/conventions/ptr-api", "pointer",
             "API conventions: read docs/api.md",
             "api: read docs/api.md before editing routes",
             anchors={"path": ["src/api/**/*.ts"], "topic": ["api", "endpoint"]},
             tags=["api"]),
        _rec(f"{proj}/conventions/migrations-sql", "rule",
             "Migrations: production SQL is delivered separately",
             "every schema change ships its production SQL in the answer",
             why="Deploys apply reviewed SQL by hand.",
             anchors={"path": ["db/migrations/**/*"], "command": ["git commit*"], "topic": ["migration", "schema", "sql"]},
             tags=["database", "migration"]),
        _rec(f"{proj}/conventions/tests-in-container", "fact",
             "Tests run inside the container",
             "tests: docker compose exec app npm test (dependencies are missing outside)",
             anchors={"command": ["npm test*", "docker compose exec*"], "topic": ["tests"]},
             tags=["tests", "docker"]),
        _rec(f"{proj}/billing/rounding", "fact",
             "Invoice rounding",
             "invoices round per line (half-even), not on the total",
             why="Matches the tax system; rounding the total is off by cents.",
             anchors={"path": ["src/billing/**/*"], "topic": ["invoice", "rounding"]},
             tags=["billing", "invoice"]),
        _rec(f"{proj}/inventory/suppliers", "fact",
             "Suppliers in inventory",
             "suppliers are searched by name; the filter uses the exact id",
             anchors={"path": ["src/inventory/**/*"], "topic": ["supplier", "inventory"]},
             tags=["inventory", "supplier"]),
        _rec(f"{proj}/conventions/pending-bugs", "rule",
             "Out-of-scope bugs go to BUGS.md",
             "bug found but not fixed: note it in BUGS.md with file:line",
             why="Findings outside the scope must not get lost.",
             tags=["bugs"]),
        _rec(f"{proj}/history/performance-report", "fact",
             "Performance report of the 2026 migration",
             "latency measurements of the 2026 migration (history)",
             tags=["history", "performance"]),
        # Portuguese records: retrieval must work across accents and in both languages.
        _rec(f"{proj}/relatorios/exportacao", "rule",
             "Exportação de relatórios sempre em CSV",
             "relatórios: exportação sempre em CSV com separador ponto e vírgula",
             why="A planilha do cliente não abre outro formato.",
             anchors={"path": ["src/reports/**/*"], "topic": ["relatório", "exportação"]},
             tags=["relatorio"]),
    ]
    for rec in records:
        store.put(rec)
    return root, cwd
