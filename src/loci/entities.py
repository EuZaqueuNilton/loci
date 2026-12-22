"""Entity extraction and anchor glob matching."""
from __future__ import annotations

from functools import lru_cache
import re

from .schema import ANCHOR_TYPES, normalize_text


ISSUE_RE = re.compile(r"\b([A-Z]{2,10}-\d{1,6})\b")
CLASS_METHOD_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]{2,}(?:::[A-Za-z_][A-Za-z0-9_]*)?)\b")
URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+")
PATH_RE = re.compile(r"(?:~|\.{1,2}|[A-Za-z0-9_-]+)(?:/[A-Za-z0-9_.*?{}\[\]-]+)+\.[A-Za-z0-9]{1,8}|(?:app|bin|docs|lib|src|tests?|wiki)/[A-Za-z0-9_.*?/-]+")
TABLE_RE = re.compile(r"(?i:\b(?:from|join|into|update|table)\s+`?([a-z][a-z0-9_]{2,})`?)|\b([a-z]+_[a-z0-9_]{2,})\b")
CMD_RE = re.compile(r"\b(git\s+(?:commit|push|pull|checkout|branch|merge|rebase|pr)|gh\s+pr\s+(?:create|view|merge|list)|docker\s+exec|mysql|mysqldump|php\s+-l|phpunit|npm\s+(?:publish|run|test)|pytest|make|loci)\b")
MCP_TOOL_RE = re.compile(r"\b(mcp__[a-z0-9_]+__[a-z0-9_]+)\b", re.IGNORECASE)

IGNORED_CLASSES = {
    "HTTP", "HTTPS", "JSON", "YAML", "HTML", "CSS", "SQL", "DDL", "DML", "PDF",
    "ZIP", "PNG", "JPG", "CSV", "UTF", "URL", "URI", "CLI", "MCP", "API", "SSH",
    "DNS", "SSL", "TLS", "PID", "CPU", "RAM", "TTL", "PHP", "SQLITE", "LOCAL",
    "INDEX", "PROTOCOL", "AGENTS", "README", "GEMINI", "CLAUDE", "CODEX", "PROJECT",
    "TRUE", "FALSE", "NULL", "NONE", "SELECT", "UPDATE", "DELETE", "INSERT",
    "WHERE", "FROM", "JOIN", "CREATE", "TABLE", "ALTER", "DROP", "SHOW",
}

IGNORED_TABLES = {
    "user_said", "secret_refs", "expected_revision",
    "created_at", "updated_at", "verified_at", "expires_at", "last_served_at",
    "mirrored_in", "route_steps", "mirror_keys", "git_common_dir",
}


def extract_entities(record: dict) -> list[str]:
    """Extract normalized entities from title, body, sources, and anchors."""
    chunks = [
        record.get("title", ""),
        record.get("l0", ""),
        record.get("body", ""),
        " ".join(record.get("sources", []) or []),
        " ".join(record.get("tags", []) or []),
    ]
    anchors = record.get("anchors") or {}
    if isinstance(anchors, dict):
        for vals in anchors.values():
            chunks.extend(vals)
    text = "\n".join(chunks)
    entities: set[str] = set()

    for match in ISSUE_RE.findall(text):
        entities.add(match.upper())
    for match in URL_RE.findall(text):
        entities.add(match.rstrip(".,;:"))
    for match in MCP_TOOL_RE.findall(text):
        entities.add(match.lower())
    for match in CMD_RE.findall(text):
        entities.add(re.sub(r"\s+", " ", match.lower()))
    for match in PATH_RE.findall(text):
        cleaned = match.rstrip(".,;:")
        if len(cleaned) >= 4 and not cleaned.startswith("http"):
            entities.add(cleaned)
    for match in CLASS_METHOD_RE.findall(text):
        if match.upper() in IGNORED_CLASSES:
            continue
        if "::" in match or (any(c.islower() for c in match) and any(c.isupper() for c in match[1:])):
            entities.add(match)
        elif match.endswith(("Grid", "Form", "List", "Record", "Model", "Controller", "Service")):
            entities.add(match)
    for g1, g2 in TABLE_RE.findall(text):
        tbl = (g1 or g2).lower()
        if tbl in IGNORED_TABLES or len(tbl) < 4:
            continue
        if g1 or (tbl.count("_") >= 1 and not tbl.startswith(("http", "www", "utf_", "iso_"))):
            entities.add(tbl)
    return sorted(entities)


@lru_cache(maxsize=512)
def glob_to_regex(pattern: str, case_insensitive: bool = True) -> re.Pattern[str]:
    """Compile a glob pattern supporting **, *, and ?."""
    out = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = pattern.find("]", i + 1)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                out.append(pattern[i:j + 1])
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    flags = re.IGNORECASE if case_insensitive else 0
    return re.compile("".join(out), flags)


@lru_cache(maxsize=512)
def _compiled_command_regex(pat_norm: str) -> re.Pattern[str]:
    return re.compile(glob_to_regex(pat_norm, case_insensitive=True).pattern.replace("[^/]*", ".*"), re.IGNORECASE)


@lru_cache(maxsize=512)
def _compiled_topic_regex(pat_norm: str) -> re.Pattern[str]:
    rx_body = glob_to_regex(pat_norm, case_insensitive=True).pattern.replace("[^/]*", r"[a-z0-9_-]*")
    return re.compile(r"(?<![a-z0-9])" + rx_body + r"(?![a-z0-9])", re.IGNORECASE)


def _tool_name(name: str) -> str:
    """Clients spell MCP tools differently (mcp__server__tool, mcp_server_tool): compare one form."""
    return re.sub(r"_+", "_", name.strip().lower())


def match_anchor(anchor_type: str, pattern: str, value: str) -> bool:
    """Return True if value matches an anchor pattern of anchor_type."""
    if not pattern or not value:
        return False
    if anchor_type == "path":
        val = value.replace("\\", "/")
        pat = pattern.replace("\\", "/")
        rx = glob_to_regex(pat, case_insensitive=True)
        # Match full path, suffix after repo root, or basename when pattern has no slash.
        if "/" not in pat:
            target = val.rsplit("/", 1)[-1]
            return bool(rx.fullmatch(target))
        if rx.fullmatch(val):
            return True
        if rx.search(val):
            return True
        return False
    if anchor_type == "command":
        pat_norm = normalize_text(pattern).strip()
        val_norm = normalize_text(value).strip()
        rx = _compiled_command_regex(pat_norm)
        if rx.fullmatch(val_norm):
            return True
        # Match each command of a chain (&&, ||, ;, |) from its start only. Quoted text is
        # blanked first so words inside arguments (a regex, a message) never trigger anchors.
        unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", " ", val_norm)
        for seg in re.split(r"\s*(?:&&|\|\||;|\|)\s*", unquoted):
            seg = re.sub(r"^(?:cd\s+\S+\s+)?", "", seg.strip())
            seg = re.sub(r"^(?:(?:[a-z_][a-z0-9_]*=\S*|sudo|env|time|nice)\s+)*", "", seg)
            if seg and rx.match(seg):
                return True
        return False
    if anchor_type == "tool":
        pat_norm = _tool_name(pattern)
        val_norm = _tool_name(value)
        rx = glob_to_regex(pat_norm, case_insensitive=True)
        if rx.fullmatch(val_norm):
            return True
        # Handle short tool names (e.g. add_comment vs mcp__tracker__add_comment).
        if pat_norm.startswith("mcp_") and val_norm == _tool_name(pattern.split("__")[-1]):
            return True
        return False
    if anchor_type == "topic":
        pat_norm = normalize_text(pattern).strip()
        val_norm = normalize_text(value).strip()
        if not pat_norm:
            return False
        return bool(_compiled_topic_regex(pat_norm).search(val_norm))
    return False


def match_anchors(record_anchors: dict | None, context_anchors: dict | None) -> list[tuple[str, str]]:
    """Return list of (anchor_type, matched_label) pairs."""
    if not record_anchors or not context_anchors:
        return []
    hits: list[tuple[str, str]] = []
    for atype in ANCHOR_TYPES:
        patterns = record_anchors.get(atype) or []
        values = context_anchors.get(atype) or []
        if isinstance(values, str):
            values = [values]
        for pat in patterns:
            for val in values:
                if match_anchor(atype, pat, val):
                    label = _short_anchor_label(atype, pat, val)
                    hits.append((atype, label))
                    break
    return hits


def _short_anchor_label(atype: str, pattern: str, value: str) -> str:
    if atype == "path":
        base = value.replace("\\", "/").rsplit("/", 1)[-1]
        return base.split(".", 1)[0][:24] or base[:24]
    if atype == "command":
        return pattern.rstrip("*").strip()[:22]
    if atype == "tool":
        return pattern.split("__")[-1].rstrip("*")[:24]
    return pattern.rstrip("*")[:20]
