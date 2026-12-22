"""Editable alias expansion per area (English and Portuguese, accent-insensitive)."""
from __future__ import annotations

import json
from pathlib import Path
import re

from .schema import normalize_text, tokenize


DEFAULT_ALIASES: dict[str, list[list[str]]] = {
    "global": [
        ["grid", "listagem", "datagrid", "tabela", "table"],
        ["form", "formulario", "cadastro"],
        ["pr", "pull request", "merge request"],
        ["qa", "testes", "teste", "homologacao", "testing"],
        ["bd", "banco", "banco de dados", "database", "mysql", "postgres", "sql"],
        ["senha", "password", "passwd", "credencial", "credenciais", "secret", "cofre", "keyring"],
        ["worker", "workers", "subagente", "subagentes", "agente", "agentes", "modelo", "modelos"],
        ["comentario", "comentar", "comment"],
        ["entrega", "entregar", "deliver", "delivery", "handoff"],
        ["card", "item", "work item", "tarefa", "ticket", "issue"],
        ["wiki", "documentacao", "doc", "docs", "padrao", "padroes", "convention"],
        ["link", "links", "url", "endereco", "address"],
        ["config", "configuracao", "settings", "env", "ambiente"],
        ["deploy", "publicar", "release", "build", "ci"],
        ["erro", "bug", "falha", "fix", "correcao"],
        ["api", "endpoint", "rota", "route", "rest"],
        ["auth", "login", "autenticacao", "sessao", "session"],
    ]
}


def load_aliases(root: Path | None = None) -> dict[str, list[list[str]]]:
    data = {k: [list(group) for group in v] for k, v in DEFAULT_ALIASES.items()}
    if root:
        path = Path(root) / "aliases.json"
        if path.exists():
            try:
                user_data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(user_data, dict):
                    for area, groups in user_data.items():
                        if isinstance(groups, list):
                            cleaned = []
                            for group in groups:
                                if isinstance(group, list):
                                    vals = [normalize_text(str(x)).strip() for x in group if str(x).strip()]
                                    if len(vals) >= 2:
                                        cleaned.append(vals)
                            if cleaned:
                                data[area] = data.get(area, []) + cleaned
            except (OSError, ValueError):
                pass
    return data


def save_default_aliases(root: Path) -> Path:
    path = Path(root) / "aliases.json"
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_ALIASES, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    return path


def expand_query_terms(query: str, area: str | None = None, root: Path | None = None) -> tuple[list[str], list[str]]:
    """Return (primary_tokens, expanded_alias_terms)."""
    norm_q = normalize_text(query)
    primary = tokenize(norm_q)
    if not primary:
        return [], []
    aliases = load_aliases(root)
    groups = list(aliases.get("global", []))
    if area:
        groups.extend(aliases.get(area, []))
        if ":" in area:
            base = area.split(":", 1)[0]
            short = re.sub(r"-[0-9a-f]{12}$", "", area)
            groups.extend(aliases.get(base, []))
            if short != area:
                groups.extend(aliases.get(short, []))

    primary_set = set(primary)
    expanded: list[str] = []
    seen = set(primary_set)
    for group in groups:
        norm_group = [normalize_text(g).strip() for g in group]
        matched = False
        for term in norm_group:
            if " " in term:
                if re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", norm_q):
                    matched = True
                    break
            elif term in primary_set:
                matched = True
                break
        if matched:
            for term in norm_group:
                for tok in tokenize(term):
                    if tok not in seen and len(tok) >= 2:
                        seen.add(tok)
                        expanded.append(tok)
    return primary, expanded
