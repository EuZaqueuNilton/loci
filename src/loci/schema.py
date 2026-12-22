"""Schema, normalization, token estimation, and ID/area helpers for Loci."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import math
import os
from pathlib import Path
import re
import subprocess
import unicodedata


# A store keeps one on-disk layout. New stores use "en"; stores created by early releases use "pt"
# and stay as they are, so ids and links never change under the user.
LAYOUTS: dict[str, dict[str, dict[str, str]]] = {
    "en": {
        "roots": {"user": "user", "env": "env", "tools": "tools", "project": "projects", "session": "sessions"},
        "rooms": {"preferences": "preferences", "conventions": "conventions", "notes": "notes", "local": "local", "general": "general"},
    },
    "pt": {
        "roots": {"user": "usuario", "env": "ambiente", "tools": "ferramentas", "project": "projetos", "session": "sessoes"},
        "rooms": {"preferences": "preferencias", "conventions": "convencoes", "notes": "notas", "local": "local", "general": "geral"},
    },
}

CANONICAL_ROOTS = tuple(LAYOUTS["en"]["roots"].values())
LOCALIZED_ROOTS = tuple(LAYOUTS["pt"]["roots"].values())
ALL_ROOTS = LOCALIZED_ROOTS + CANONICAL_ROOTS
ROOT_TO_AREA = {root: area for layout in LAYOUTS.values() for area, root in layout["roots"].items()}
# Roots whose second segment is a project or session id.
SCOPED_ROOTS = frozenset(root for root, area in ROOT_TO_AREA.items() if area in {"project", "session"})

KINDS = {"rule", "fact", "hypothesis", "pointer", "route", "episode"}
# "decision" is an accepted alias of "rule".
LEGACY_KINDS = {"decision"}
STATES = {"active", "superseded", "retired"}
PROVENANCES = {"user_said", "observed", "external", "inferred"}
VOLATILITIES = {"stable", "volatile"}
ANCHOR_TYPES = {"path", "command", "tool", "topic"}
LINK_TYPES = {"supersedes", "contradicts", "related", "applies_to"}

KIND_LABELS = {
    "rule": "rule",
    "pointer": "ptr",
    "route": "route",
    "fact": "fact",
    "hypothesis": "hyp",
    "episode": "ep",
    "decision": "rule",
}

KIND_WEIGHTS = {
    "rule": 1.25,
    "route": 1.15,
    "pointer": 1.12,
    "fact": 1.00,
    "hypothesis": 0.78,
    "episode": 0.72,
}

DEFAULT_BUDGETS = {
    # Claude Code cuts hook output at 10,000 characters; this stays below it.
    "session_start": 2300,
    "prompt": 300,
    "tool": 150,
}

ALLOWED_FIELDS = {
    "id", "title", "body", "kind", "tags", "sources", "related", "secret_refs",
    "verified_at", "expected_revision",
    # Loci fields
    "area", "room", "l0", "why", "apply", "provenance", "volatility",
    "expires_at", "last_served_at", "author", "anchors", "links", "mirrored_in",
    "legacy_id", "legacy_kind", "route_steps", "mirror_keys",
}


class Conflict(ValueError):
    """Raised on revision mismatch, inactive edit, or semantic contradiction."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def loci_state_dir() -> Path:
    """Runtime state: metrics, session dedup, hook log, and setup backups."""
    return Path(os.environ.get("LOCI_STATE_DIR") or _data_home() / "loci").expanduser().resolve()


def _data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share").expanduser()


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser() / "loci"


def default_store_root() -> Path:
    """$LOCI_HOME, else the XDG data dir, else an existing store at the pre-0.2 location."""
    env_root = os.environ.get("LOCI_HOME")
    if env_root:
        return Path(env_root).expanduser().resolve()
    root = _data_home() / "loci/store"
    if not root.exists():
        early = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser() / "knowledge"
        if (early / "PROTOCOL.md").exists():
            return early.resolve()
    return root.resolve()


def normalize_text(value: str) -> str:
    if not value:
        return ""
    if value.isascii():
        return value.lower()
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def tokenize(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", normalize_text(value))


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return math.ceil(len(text) / 4)


def make_l0(title: str, body: str = "", max_words: int = 15) -> str:
    candidate = (title or body or "").strip().splitlines()[0].strip()
    candidate = re.sub(r"\s+", " ", candidate)
    words = candidate.split()
    if len(words) > max_words:
        candidate = " ".join(words[:max_words]).rstrip(".,;:") + "…"
    return candidate


def short_id(identifier: str) -> str:
    return identifier.rsplit("/", 1)[-1]


def slugify(text: str, max_len: int = 48) -> str:
    norm = normalize_text(text)
    slug = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rsplit("-", 1)[0] or slug[:max_len]
    return slug or "record"


def validate_id(value: str) -> str:
    if not isinstance(value, str) or len(value) > 240:
        raise ValueError("id must be text of at most 240 characters.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)+", value):
        raise ValueError("id must be a path of lowercase segments, without dots or spaces.")
    parts = value.split("/")
    if parts[0] not in ALL_ROOTS:
        raise ValueError(
            "Use user/..., env/..., tools/..., projects/<id>/... or sessions/<id>/..."
        )
    if parts[0] in SCOPED_ROOTS and len(parts) < 3:
        raise ValueError("Project and session records need a scope: projects/<id>/<subject>.")
    return value


def scope_for(identifier: str) -> str:
    parts = identifier.split("/")
    if parts[0] in SCOPED_ROOTS:
        return "/".join(parts[:2])
    return parts[0]


def area_for(identifier: str) -> str:
    parts = identifier.split("/")
    prefix = ROOT_TO_AREA[parts[0]]
    if prefix in {"project", "session"}:
        return f"{prefix}:{parts[1]}"
    return prefix


def room_for(identifier: str) -> str:
    parts = identifier.split("/")
    area = area_for(identifier)
    if parts[0] in SCOPED_ROOTS:
        subject = parts[2] if len(parts) > 3 else "general"
        return f"{area}/{subject}"
    subject = parts[1] if len(parts) > 2 else "general"
    return f"{area}/{subject}"


def room_dir_for(identifier: str) -> str:
    parts = identifier.split("/")
    if parts[0] in SCOPED_ROOTS:
        return "/".join(parts[:3]) if len(parts) > 3 else "/".join(parts[:2])
    return "/".join(parts[:2]) if len(parts) > 2 else parts[0]


def display_area(area: str) -> str:
    if area.startswith("project:"):
        pid = area.split(":", 1)[1]
        # Strip trailing 12-char hash for readable header.
        return re.sub(r"-[0-9a-f]{12}$", "", pid)
    if area.startswith("session:"):
        return area.split(":", 1)[1]
    return area


def area_from_scope(scope: str) -> str:
    parts = scope.split("/")
    base = ROOT_TO_AREA.get(parts[0], parts[0])
    if base in {"project", "session"} and len(parts) >= 2:
        return f"{base}:{parts[1]}"
    return base


_PROJECT_CACHE: dict[str, dict] = {}


def _branch_name(head: Path) -> str:
    """Branch from the HEAD file: unlike rev-parse, it works before the first commit."""
    try:
        ref = head.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return ref.removeprefix("ref: refs/heads/") if ref.startswith("ref: ") else "HEAD"


def project_identity(cwd: str | Path) -> dict:
    cwd_path = Path(cwd).expanduser().resolve(strict=True)
    cache_key = str(cwd_path)
    # Fast check: invalidate cache if .git/HEAD changed.
    cached = _PROJECT_CACHE.get(cache_key)
    if cached:
        head_path = cached.get("_head_path")
        head_mtime = cached.get("_head_mtime")
        if head_path is None:
            return {k: v for k, v in cached.items() if not k.startswith("_")}
        try:
            if Path(head_path).stat().st_mtime_ns == head_mtime:
                return {k: v for k, v in cached.items() if not k.startswith("_")}
        except OSError:
            pass
    result = subprocess.run(
        ["git", "-C", str(cwd_path), "rev-parse", "--path-format=absolute", "--git-common-dir", "--git-path", "HEAD"],
        capture_output=True,
        text=True,
    )
    lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
    if result.returncode == 0 and len(lines) >= 2:
        common = Path(lines[0]).resolve()
        head_path = lines[1]
        branch = _branch_name(Path(head_path))
    else:
        common = None
        head_path = None
        branch = ""
    root = common.parent if common and common.name == ".git" else common or cwd_path
    name = re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-")[:40] or "project"
    digest = hashlib.sha256(str(common or cwd_path).encode()).hexdigest()[:12]
    identifier = f"{name}-{digest}"
    info = {
        "id": identifier,
        "name": name,
        "scope": f"projects/{identifier}",
        "area": f"project:{identifier}",
        "root": str(root),
        "branch": branch,
        "git_common_dir": str(common) if common else None,
        "alias_areas": [f"project:{name}"],
        "alias_scopes": [f"projects/{name}", f"projetos/{name}", f"projetos/{identifier}"],
    }
    head_mtime = None
    if head_path:
        try:
            head_mtime = Path(head_path).stat().st_mtime_ns
        except OSError:
            head_path = None
    _PROJECT_CACHE[cache_key] = {**info, "_head_path": head_path, "_head_mtime": head_mtime}
    return info


def sensitive_text(text: str) -> bool:
    """Catch recognizable accidental credentials."""
    return bool(re.search(
        r"-----BEGIN (?:[A-Z ]+)?PRIVATE KEY-----|"
        r"(?i:\b(?:password|passwd|senha|token|api[_-]?key|client_secret)\b\s*[=:]\s*[\"']?[^\s<>\"']+)|"
        r"https?://[^\s/:]+:[^\s/@]+@|"
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|[a-z0-9]+_pat_[A-Za-z0-9]{16,})\b",
        text,
    ))


def normalize_anchors(anchors: dict | list | None) -> dict[str, list[str]]:
    result = {k: [] for k in sorted(ANCHOR_TYPES)}
    if not anchors:
        return result
    if isinstance(anchors, dict):
        for key, vals in anchors.items():
            if key not in ANCHOR_TYPES:
                raise ValueError(f"Invalid anchor type: {key}. Use path, command, tool or topic.")
            if isinstance(vals, str):
                vals = [vals]
            if not isinstance(vals, list) or any(not isinstance(v, str) for v in vals):
                raise ValueError(f"{key} anchors must be a list of strings.")
            result[key] = list(dict.fromkeys(v.strip() for v in vals if v.strip()))
        return result
    if isinstance(anchors, list):
        for item in anchors:
            if not isinstance(item, str) or ":" not in item:
                raise ValueError("Anchor lists use the type:pattern format (e.g. path:*.py).")
            key, val = item.split(":", 1)
            key = key.strip()
            val = val.strip()
            if key not in ANCHOR_TYPES or not val:
                raise ValueError(f"Invalid anchor: {item}.")
            if val not in result[key]:
                result[key].append(val)
        return result
    raise ValueError("anchors must be a {path,command,tool,topic} object or a type:pattern list.")


def normalize_links(links: list | dict | None, related: list[str] | None = None) -> list[dict]:
    items: list[dict] = []
    seen: set[tuple[str, str]] = set()
    if isinstance(links, list):
        for entry in links:
            if not isinstance(entry, dict):
                raise ValueError("Each entry in links must be {type, target}.")
            rel = entry.get("type")
            target = entry.get("target")
            if rel not in LINK_TYPES or not isinstance(target, str) or not target.strip():
                raise ValueError(f"Invalid link: {entry}.")
            key = (rel, target.strip())
            if key not in seen:
                seen.add(key)
                items.append({"type": rel, "target": target.strip()})
    elif isinstance(links, dict):
        for rel, targets in links.items():
            if rel not in LINK_TYPES:
                raise ValueError(f"Invalid link type: {rel}.")
            if isinstance(targets, str):
                targets = [targets]
            for target in targets:
                if not isinstance(target, str) or not target.strip():
                    continue
                key = (rel, target.strip())
                if key not in seen:
                    seen.add(key)
                    items.append({"type": rel, "target": target.strip()})
    elif links is not None:
        raise ValueError("links must be a list of {type, target} or an object.")
    for target in (related or []):
        if isinstance(target, str) and target.strip():
            key = ("related", target.strip())
            if key not in seen:
                seen.add(key)
                items.append({"type": "related", "target": target.strip()})
    return items


def is_volatile_stale(record: dict, days: int = 30, ref_time: datetime | None = None) -> bool:
    if record.get("volatility") != "volatile":
        return False
    verified = parse_iso(record.get("verified_at") or record.get("updated_at"))
    if not verified:
        return True
    now = ref_time or datetime.now(timezone.utc)
    return (now - verified).days > days


def is_episode_expired(record: dict, ref_time: datetime | None = None) -> bool:
    if record.get("kind") != "episode":
        return False
    exp = parse_iso(record.get("expires_at"))
    if not exp:
        return False
    now = ref_time or datetime.now(timezone.utc)
    return now >= exp


def effective_kind(record: dict) -> str:
    kind = record.get("kind", "fact")
    if kind == "decision":
        return "rule"
    return kind if kind in KINDS else "fact"


def is_rule_like(record: dict) -> bool:
    return effective_kind(record) == "rule"
