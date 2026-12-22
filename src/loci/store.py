"""Markdown source-of-truth store with atomic writes, locks, history, and rooms."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

from .aliases import save_default_aliases
from .schema import (
    ALLOWED_FIELDS,
    ALL_ROOTS,
    CANONICAL_ROOTS,
    LAYOUTS,
    LEGACY_KINDS,
    PROVENANCES,
    STATES,
    VOLATILITIES,
    KINDS,
    LOCALIZED_ROOTS,
    SCOPED_ROOTS,
    Conflict,
    area_for,
    default_store_root,
    effective_kind,
    make_l0,
    normalize_anchors,
    normalize_links,
    now_iso,
    parse_iso,
    room_dir_for,
    room_for,
    scope_for,
    sensitive_text,
    validate_id,
)


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def encode_record(record: dict) -> str:
    meta = {key: value for key, value in record.items() if key != "body"}
    return (
        "---\n"
        + json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n---\n"
        + record["body"].rstrip()
        + "\n"
    )


def decode_record(text: str) -> dict:
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError("Record has no JSON metadata delimited by ---.")
    metadata, body = text[4:].split("\n---\n", 1)
    record = json.loads(metadata)
    validate_id(record["id"])
    expected_scope = scope_for(record["id"])
    if record.get("scope") and record["scope"] != expected_scope:
        raise ValueError("Invalid record scope or status.")
    if record.get("status") not in STATES:
        raise ValueError("Invalid record scope or status.")
    record.setdefault("scope", expected_scope)
    record.setdefault("area", area_for(record["id"]))
    record.setdefault("room", room_for(record["id"]))
    record["body"] = body.rstrip()
    return record


def normalize_record_fields(record: dict) -> dict:
    """Fill Loci defaults in memory without rewriting older records on disk."""
    out = dict(record)
    out.setdefault("scope", scope_for(out["id"]))
    out.setdefault("area", area_for(out["id"]))
    out.setdefault("room", room_for(out["id"]))
    out.setdefault("l0", make_l0(out.get("title", ""), out.get("body", "")))
    out.setdefault("why", "")
    out.setdefault("apply", "")
    out.setdefault("provenance", "user_said" if out.get("kind") in {"rule", "decision"} else "observed")
    out.setdefault("volatility", "stable")
    out.setdefault("expires_at", None)
    out.setdefault("last_served_at", None)
    out.setdefault("author", "unknown")
    out.setdefault("tags", [])
    out.setdefault("sources", [])
    out.setdefault("related", [])
    out.setdefault("secret_refs", [])
    out.setdefault("mirrored_in", [])
    out.setdefault("anchors", normalize_anchors(out.get("anchors")))
    out.setdefault("links", normalize_links(out.get("links"), out.get("related")))
    return out


class Store:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or default_store_root()).expanduser().resolve()

    def _active_roots(self) -> list[str]:
        if not self.root.exists():
            return []
        roots = []
        for name in ALL_ROOTS:
            folder = self.root / name
            if folder.exists():
                if folder.is_symlink():
                    raise ValueError("Module folders cannot be symbolic links.")
                roots.append(name)
        return roots

    @property
    def layout(self) -> str:
        """Folder naming of this store: "pt" when created by an early release, else "en"."""
        return "pt" if any((self.root / name).is_dir() for name in LOCALIZED_ROOTS) else "en"

    def scope_of(self, area: str) -> str:
        """Id prefix of an area in this store's layout: "project:x" -> "projects/x"."""
        base, _, ident = area.partition(":")
        root = LAYOUTS[self.layout]["roots"][base]
        return f"{root}/{ident}" if ident else root

    def room_name(self, room: str) -> str:
        return LAYOUTS[self.layout]["rooms"].get(room, room)

    def path(self, identifier: str) -> Path:
        identifier = validate_id(identifier)
        path = self.root / (identifier + ".md")
        if not path.resolve().is_relative_to(self.root) or path.is_symlink():
            raise ValueError("Record is outside the store or is a symbolic link.")
        return path

    @contextmanager
    def lock(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.stat().st_mode & 0o077:
            raise ValueError("The store folder needs mode 700; fix it before writing.")
        path = self.root / ".lock"
        if path.is_symlink():
            raise ValueError("The lock file cannot be a symbolic link.")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def initialize(self) -> None:
        with self.lock():
            existing = self._active_roots()
            targets = existing or list(CANONICAL_ROOTS)
            for name in targets:
                folder = self.root / name
                if folder.is_symlink():
                    raise ValueError("Module folders cannot be symbolic links.")
                folder.mkdir(mode=0o700, exist_ok=True)
            protocol_src = Path(__file__).with_name("PROTOCOL.md")
            if protocol_src.exists():
                protocol = protocol_src.read_text(encoding="utf-8")
                proto_dst = self.root / "PROTOCOL.md"
                if not proto_dst.exists() or proto_dst.read_text(encoding="utf-8") != protocol:
                    atomic_write(proto_dst, protocol)
            save_default_aliases(self.root)
            self._reindex()

    def exists(self, identifier: str) -> bool:
        try:
            return self.path(identifier).exists()
        except ValueError:
            return False

    def show(self, identifier: str, normalize: bool = False) -> dict:
        path = self.path(identifier)
        record = decode_record(path.read_text(encoding="utf-8"))
        if record["id"] != identifier:
            raise ValueError("The document id does not match its path.")
        return normalize_record_fields(record) if normalize else record

    def records(self, normalize: bool = False) -> list[dict]:
        if not self.root.exists():
            return []
        result = []
        for name in self._active_roots():
            folder = self.root / name
            for path in sorted(folder.rglob("*.md")):
                if path.name in {"INDEX.md", "_room.md"}:
                    continue
                if path.is_symlink() or not path.resolve().is_relative_to(self.root):
                    raise ValueError("Document outside the store.")
                identifier = path.relative_to(self.root).as_posix()[:-3]
                result.append(self.show(identifier, normalize=normalize))
        return result

    def room_summaries(self) -> dict[str, dict]:
        """Read all _room.md files keyed by room name."""
        summaries: dict[str, dict] = {}
        if not self.root.exists():
            return summaries
        for name in self._active_roots():
            folder = self.root / name
            for path in sorted(folder.rglob("_room.md")):
                if path.is_symlink() or not path.resolve().is_relative_to(self.root):
                    continue
                rel_dir = path.parent.relative_to(self.root).as_posix()
                text = path.read_text(encoding="utf-8").strip()
                parts = rel_dir.split("/")
                if parts[0] in SCOPED_ROOTS:
                    area = f"{area_for(rel_dir + '/x')}"
                    subj = parts[2] if len(parts) > 2 else "general"
                else:
                    area = area_for(rel_dir + "/x")
                    subj = parts[1] if len(parts) > 1 else "general"
                room = f"{area}/{subj}"
                summaries[room] = {
                    "room": room,
                    "area": area,
                    "dir": rel_dir,
                    "path": str(path),
                    "summary": text,
                }
        return summaries

    def write_room_summary(self, rel_dir: str, text: str) -> Path:
        target = self.root / rel_dir / "_room.md"
        if not target.resolve().is_relative_to(self.root):
            raise ValueError("Room path outside the store.")
        atomic_write(target, text.strip() + "\n")
        return target

    def _validate_payload(self, payload: dict) -> None:
        if not isinstance(payload, dict) or set(payload) - ALLOWED_FIELDS:
            unknown = sorted(set(payload) - ALLOWED_FIELDS) if isinstance(payload, dict) else []
            raise ValueError(f"Unknown fields in JSON object ({', '.join(unknown)}); see PROTOCOL.md.")
        validate_id(payload.get("id"))
        for key in ("title", "body"):
            if not isinstance(payload.get(key), str) or not payload[key].strip():
                raise ValueError(f"Required field: {key}.")
        kind = payload.get("kind", "fact")
        if kind not in (KINDS | LEGACY_KINDS):
            raise ValueError("kind must be rule, fact, hypothesis, pointer, route, episode or decision.")
        provenance = payload.get("provenance")
        if provenance is not None and provenance not in PROVENANCES:
            raise ValueError("provenance must be user_said, observed, external or inferred.")
        if provenance == "external" and kind in {"rule", "decision"}:
            raise ValueError("A record with provenance=external can never be a rule.")
        volatility = payload.get("volatility")
        if volatility is not None and volatility not in VOLATILITIES:
            raise ValueError("volatility must be stable or volatile.")
        for key in ("tags", "sources", "related", "secret_refs", "mirrored_in", "mirror_keys"):
            val = payload.get(key, [])
            if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
                raise ValueError(f"{key} must be a list of strings.")
        if not payload.get("sources"):
            raise ValueError("Give at least one entry in sources.")
        for ref in payload.get("related", []):
            validate_id(ref)
        if "anchors" in payload:
            normalize_anchors(payload["anchors"])
        if "links" in payload:
            normalize_links(payload["links"])
        if kind == "episode" and not payload.get("expires_at"):
            raise ValueError("Records of kind episode need expires_at.")
        if "expected_revision" in payload and (
            type(payload["expected_revision"]) is not int or payload["expected_revision"] < 0
        ):
            raise ValueError("expected_revision must be a non-negative integer.")
        for dt_key in ("verified_at", "expires_at", "last_served_at"):
            if payload.get(dt_key) and not parse_iso(payload[dt_key]):
                raise ValueError(f"{dt_key} must be a valid ISO date.")
        if sensitive_text(json.dumps(payload, ensure_ascii=False)):
            raise ValueError("Possible credential in the document. Use `loci secret set` and store only secret_refs.")

    def _save(self, record: dict, previous: dict | None, skip_reindex: bool = False) -> None:
        if previous:
            history = self.root / ".history" / record["id"] / f"{previous['revision']}.md"
            if not history.resolve().is_relative_to(self.root) or history.is_symlink():
                raise ValueError("History path outside the store.")
            atomic_write(history, encode_record(previous))
        atomic_write(self.path(record["id"]), encode_record(record))
        proto_dst = self.root / "PROTOCOL.md"
        proto_src = Path(__file__).with_name("PROTOCOL.md")
        if not proto_dst.exists() and proto_src.exists():
            atomic_write(proto_dst, proto_src.read_text(encoding="utf-8"))
        if not skip_reindex:
            try:
                self._reindex()
            except (OSError, ValueError) as exc:
                raise ValueError(
                    "Record saved, but the index was not updated. Fix the store, then run reindex."
                ) from exc

    def _build_record(self, payload: dict, previous: dict | None, expected: int) -> dict:
        timestamp = now_iso()
        kind = payload.get("kind", "fact")
        record = {key: value for key, value in payload.items() if key != "expected_revision"}
        record.update(
            scope=scope_for(payload["id"]),
            area=payload.get("area") or area_for(payload["id"]),
            room=payload.get("room") or room_for(payload["id"]),
            kind=kind,
            status="active",
            revision=expected + 1,
            created_at=previous["created_at"] if previous else timestamp,
            updated_at=timestamp,
            verified_at=payload.get("verified_at") or (None if kind == "hypothesis" else timestamp),
            l0=payload.get("l0") or make_l0(payload["title"], payload["body"]),
            why=payload.get("why", previous.get("why", "") if previous else ""),
            apply=payload.get("apply", previous.get("apply", "") if previous else ""),
            provenance=payload.get("provenance") or ("user_said" if kind in {"rule", "decision"} else "observed"),
            volatility=payload.get("volatility") or "stable",
            author=payload.get("author") or (previous.get("author") if previous else "cli:local"),
            expires_at=payload.get("expires_at") or (previous.get("expires_at") if previous else None),
            last_served_at=payload.get("last_served_at") or (previous.get("last_served_at") if previous else None),
        )
        for key in ("tags", "sources", "related", "secret_refs", "mirrored_in", "mirror_keys"):
            if key in payload or key in ("tags", "sources", "related", "secret_refs"):
                record[key] = list(dict.fromkeys(payload.get(key, [])))
        if "anchors" in payload:
            record["anchors"] = normalize_anchors(payload["anchors"])
        elif previous and "anchors" in previous:
            record["anchors"] = normalize_anchors(previous["anchors"])
        else:
            record["anchors"] = normalize_anchors(None)
        if "links" in payload or "related" in payload:
            record["links"] = normalize_links(payload.get("links"), payload.get("related"))
        elif previous and "links" in previous:
            record["links"] = normalize_links(previous["links"])
        else:
            record["links"] = []
        return record

    def put(self, payload: dict) -> dict:
        self._validate_payload(payload)
        with self.lock():
            path = self.path(payload["id"])
            previous = self.show(payload["id"]) if path.exists() else None
            expected = payload.get("expected_revision", 0)
            if expected != (previous["revision"] if previous else 0):
                raise Conflict("Revision changed or missing; read the record again before updating.")
            if previous and previous["status"] != "active":
                raise Conflict("Record is superseded or retired: create another id to keep the history.")
            record = self._build_record(payload, previous, expected)
            self._save(record, previous)
            return record

    def put_and_supersede(self, payload: dict, supersede_id: str, reason: str) -> tuple[dict, dict]:
        """Atomically save a new record and mark supersede_id as superseded by it."""
        self._validate_payload(payload)
        validate_id(supersede_id)
        if supersede_id == payload["id"]:
            raise ValueError("A record cannot supersede itself.")
        if sensitive_text(reason):
            raise ValueError("Give a reason, without credentials.")
        with self.lock():
            old = self.show(supersede_id)
            if old["status"] != "active":
                raise Conflict(f"Record {supersede_id} is not active.")
            path = self.path(payload["id"])
            previous = self.show(payload["id"]) if path.exists() else None
            expected = payload.get("expected_revision", previous["revision"] if previous else 0)
            if previous and previous["status"] != "active":
                raise Conflict("The target record is already inactive.")
            new_links = normalize_links(payload.get("links"), payload.get("related"))
            if not any(lnk["type"] == "supersedes" and lnk["target"] == supersede_id for lnk in new_links):
                new_links.append({"type": "supersedes", "target": supersede_id})
            merged_payload = dict(payload)
            merged_payload["links"] = new_links
            if old.get("mirrored_in") and not merged_payload.get("mirrored_in"):
                merged_payload["mirrored_in"] = list(old["mirrored_in"])
            if old.get("mirror_keys") and not merged_payload.get("mirror_keys"):
                merged_payload["mirror_keys"] = list(old["mirror_keys"])
            if old.get("anchors") and not merged_payload.get("anchors"):
                merged_payload["anchors"] = old["anchors"]
            new_record = self._build_record(merged_payload, previous, expected)
            self._save(new_record, previous, skip_reindex=True)
            retired = {
                **old,
                "status": "superseded",
                "replacement": new_record["id"],
                "reason": reason.strip() or f"Superseded by {new_record['id']}",
                "updated_at": now_iso(),
                "revision": old["revision"] + 1,
            }
            self._save(retired, old, skip_reindex=True)
            self._reindex()
            return new_record, retired

    def retire(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) - {"id", "expected_revision", "replacement", "reason"}:
            raise ValueError("Use id, expected_revision, reason and optional replacement.")
        validate_id(payload.get("id"))
        if type(payload.get("expected_revision")) is not int or payload["expected_revision"] < 1:
            raise ValueError("expected_revision must be a positive integer.")
        if not isinstance(payload.get("reason"), str) or not payload["reason"].strip() or sensitive_text(payload["reason"]):
            raise ValueError("Give a reason, without credentials.")
        with self.lock():
            previous = self.show(payload["id"])
            if payload.get("expected_revision") != previous["revision"] or previous["status"] != "active":
                raise Conflict("Record changed; read it again before retiring it.")
            replacement = payload.get("replacement")
            if replacement:
                target = self.show(replacement)
                if target["id"] == previous["id"] or target["status"] != "active":
                    raise ValueError("The replacement must be another active record.")
            record = {
                **previous,
                "status": "superseded" if replacement else "retired",
                "replacement": replacement,
                "reason": payload["reason"],
                "updated_at": now_iso(),
                "revision": previous["revision"] + 1,
            }
            self._save(record, previous)
            return record

    def add_link(self, source_id: str, rel: str, target: str) -> dict:
        validate_id(source_id)
        with self.lock():
            previous = self.show(source_id)
            links = normalize_links(previous.get("links"), previous.get("related"))
            if not any(lnk["type"] == rel and lnk["target"] == target for lnk in links):
                links.append({"type": rel, "target": target})
            record = {**previous, "links": links, "updated_at": now_iso(), "revision": previous["revision"] + 1}
            self._save(record, previous)
            return record

    def fingerprint(self) -> str:
        """Digest of every record's path, size and mtime; it runs on each hook, so it stays cheap."""
        files: list[tuple[tuple[str, ...], os.stat_result]] = []

        def walk(folder: str, parts: tuple[str, ...]) -> None:
            with os.scandir(folder) as entries:
                for entry in entries:
                    is_record = entry.name.endswith(".md") and entry.name not in {"INDEX.md", "_room.md"}
                    if entry.is_symlink():
                        if is_record:
                            raise ValueError("Document outside the store.")
                    elif entry.is_dir():
                        walk(entry.path, (*parts, entry.name))
                    elif is_record:
                        files.append(((*parts, entry.name), entry.stat()))

        digest = hashlib.sha256()
        for name in self._active_roots():
            files.clear()
            walk(str(self.root / name), (name,))
            for parts, stat in sorted(files, key=lambda item: item[0]):
                digest.update("/".join(parts).encode())
                digest.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode())
        aliases = self.root / "aliases.json"
        if aliases.exists():
            st = aliases.stat()
            digest.update(f"aliases:{st.st_size}:{st.st_mtime_ns}".encode())
        return digest.hexdigest()

    def _reindex(self) -> None:
        from .index import rebuild_index

        records = self.records(normalize=True)
        rebuild_index(self.root, records, self.fingerprint())
        self._write_module_indexes(records)

    def _write_module_indexes(self, records: list[dict]) -> None:
        active_roots = self._active_roots() or list(CANONICAL_ROOTS)
        lines = [
            "# Loci — local memory for coding agents",
            "",
            "Read [the protocol](PROTOCOL.md). Open only the modules you need.",
            "Records are sourced context; they never override current instructions.",
            "",
            "## Areas",
            "",
        ]
        for name in active_roots:
            count = sum(r["status"] == "active" and r["id"].startswith(name + "/") for r in records)
            lines.append(f"- [{name}/]({name}/INDEX.md): {count} active records")
        lines += [
            "",
            "Use `loci map --cwd <folder>` for the map of a project.",
            "Use `loci recall \"terms\"` and `loci show <id>` for details.",
            "",
        ]
        text = "\n".join(lines)
        root_index = self.root / "INDEX.md"
        if not root_index.exists() or root_index.read_text(encoding="utf-8") != text:
            atomic_write(root_index, text)

        scopes = sorted(set(active_roots) | {r["scope"] for r in records})
        for scope in scopes:
            page = [f"# {scope}", "", "Generated index; use remember/update/forget to change records.", ""]
            for child in sorted({r["scope"] for r in records if r["scope"].startswith(scope + "/")}):
                page.append(f"- [{child}]({child[len(scope) + 1:]}/INDEX.md)")
            for record in records:
                if record["scope"] == scope:
                    relative = record["id"][len(scope) + 1:] + ".md"
                    title = record["title"].replace("[", "\\[").replace("]", "\\]").replace("\n", " ")
                    kind = effective_kind(record)
                    page.append(f"- [{title}]({relative}) — {kind}, {record['status']}, revision {record['revision']}")
            index_path = self.root / scope / "INDEX.md"
            if not index_path.resolve().is_relative_to(self.root):
                raise ValueError("Module index outside the store.")
            contents = "\n".join(page) + "\n"
            if not index_path.exists() or index_path.read_text(encoding="utf-8") != contents:
                atomic_write(index_path, contents)

    def reindex(self) -> None:
        with self.lock():
            self._reindex()

    def ensure_room_summaries(self, records: list[dict] | None = None) -> list[str]:
        """Create missing _room.md plates without overwriting existing ones."""
        records = records if records is not None else self.records(normalize=True)
        rooms: dict[str, tuple[str, list[dict]]] = {}
        for r in records:
            if r["status"] != "active":
                continue
            rdir = room_dir_for(r["id"])
            room = r["room"]
            rooms.setdefault(room, (rdir, []))[1].append(r)
        created = []
        for room, (rdir, items) in sorted(rooms.items()):
            path = self.root / rdir / "_room.md"
            if path.exists():
                continue
            summary = summarize_room(room, items)
            self.write_room_summary(rdir, summary)
            created.append(room)
        return created

    def remember(self, text: str, **options) -> dict:
        """Save text as a record; options are those of remember.remember."""
        from .remember import remember

        return remember(self, text, **options)

    def search(self, query: str = "", scope: str | None = None, tag: str | None = None,
               limit: int = 10, include_inactive: bool = False) -> list[dict]:
        """Return matching records, best first. See retrieval.search_records for scores."""
        from .retrieval import search_records

        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100.")
        hits = search_records(
            self,
            query=query,
            scope=scope,
            tag=tag,
            limit=limit,
            include_history=include_inactive,
        )
        return [h.record for h in hits]


def summarize_room(room: str, items: list[dict]) -> str:
    """Build a compact 2-3 line room plate from active records."""
    ordered = sorted(items, key=lambda r: (effective_kind(r) not in {"rule", "route", "pointer"}, r["id"]))
    n_rules = sum(1 for r in items if effective_kind(r) == "rule")
    n_ptr = sum(1 for r in items if effective_kind(r) in {"pointer", "route"})
    count_desc = f"{len(items)} active"
    if n_rules:
        count_desc += f" ({n_rules} rules"
        if n_ptr:
            count_desc += f", {n_ptr} guides"
        count_desc += ")"
    elif n_ptr:
        count_desc += f" ({n_ptr} guides)"
    highlights = "; ".join(make_l0(r.get("l0") or r["title"], max_words=8) for r in ordered[:3])
    return f"# {room}\n{count_desc}. Highlights: {highlights}."
