"""Thin, fail-open hook engine shared by every client, with a strict 1.5s budget."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import signal
import sys

from .clients import get_client
from .entities import ISSUE_RE, match_anchors
from .format import SessionState, format_header, index_budget, render_hits, render_index
from .lang import DURABLE_CUES, REPEATED_CUES
from .remember import _content_tokens, _jaccard, remember
from .retrieval import SearchHit, search_records
from .routes import match_active_route
from .schema import (
    DEFAULT_BUDGETS,
    effective_kind,
    is_volatile_stale,
    loci_state_dir,
    normalize_anchors,
    normalize_text,
    now_iso,
    project_identity,
)
from .stats import log_injection, log_signal, saved_since


HOOK_TIMEOUT_SECONDS = 1.5


def _log_error(message: str) -> None:
    try:
        state = loci_state_dir()
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        log_path = state / "hooks.log"
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {message}\n")
    except OSError:
        pass


def _extract_tool_anchors(payload: dict) -> dict:
    """Extract path, command and tool anchors from a tool call."""
    tool_name = str(payload.get("tool_name") or payload.get("tool") or "").strip()
    tool_input = payload.get("tool_input") or payload.get("input") or {}
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            tool_input = {"command": tool_input}
    if not isinstance(tool_input, dict):
        tool_input = {}

    paths: list[str] = []
    cmds: list[str] = []
    tools: list[str] = [tool_name] if tool_name else []

    for key in ("file_path", "path", "Path", "target_file", "notebook_path"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    # apply_patch payloads may reference "*** Update File: <path>"
    patch = tool_input.get("patch") or tool_input.get("input") or ""
    if isinstance(patch, str) and "File:" in patch:
        paths.extend(re.findall(r"\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(\S+)", patch))

    for key in ("command", "cmd", "CommandLine"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            cmds.append(val.strip())
        elif isinstance(val, list) and val:
            cmds.append(" ".join(str(x) for x in val))

    return normalize_anchors({
        "path": paths,
        "command": cmds,
        "tool": tools,
        "topic": [],
    })


def _extract_prompt_text(payload: dict) -> str:
    for key in ("prompt", "user_prompt", "message", "text"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


# People state a request at the start or the end; the middle of a long prompt is pasted material.
FOCUS_CHARS = 300
_PLACEHOLDERS = re.compile(r"\[(?:image|pasted)[^\]]*\]|```.*?```|</?[a-z][^>]*>", re.IGNORECASE | re.DOTALL)


INDEX_NOTE = (
    "Memory index (Loci). Follow the rules listed. Before acting on any other topic listed here, "
    "read its record: recall(\"<id>\")."
)

# Events that clients submit as if they were prompts. Nobody is asking anything.
_AUTOMATED = re.compile(
    r"\s*(?:<system-reminder[^>]*>\s*)?"
    r"(?:<task-notification>|\[SYSTEM NOTIFICATION|<agent-message|Another Claude session sent a message)"
)


def _focus(prompt: str) -> str:
    """The part of a prompt worth searching for: no attachments or code, only both ends if long."""
    text = _PLACEHOLDERS.sub(" ", prompt).strip()
    if len(text) <= 2 * FOCUS_CHARS:
        return text
    return text[:FOCUS_CHARS].rsplit(None, 1)[0] + " " + text[-FOCUS_CHARS:].split(None, 1)[-1]


def _branch_records(store, branch: str) -> list[SearchHit]:
    """Records about the exact issue or topic the branch is named after (globs do not count)."""
    hits = []
    for rec in store.records(normalize=True):
        topics = [t for t in (rec.get("anchors") or {}).get("topic") or [] if "*" not in t and len(t) >= 4]
        if rec["status"] == "active" and match_anchors({"topic": topics}, {"topic": [branch]}):
            hits.append(SearchHit(record=rec, score=1.0, reason="branch", stale_check=is_volatile_stale(rec), strong=True))
    hits.sort(key=lambda h: h.record.get("updated_at") or "", reverse=True)
    return hits[:BRANCH_LIMIT]


def _check_repeat_correction(store, prompt: str) -> str | None:
    """Detect if a user correction echoes an already-active rule (key Loci metric)."""
    p_toks = _content_tokens(prompt)
    if len(p_toks) < 3:
        return None
    for rec in store.records(normalize=True):
        if rec["status"] != "active" or effective_kind(rec) != "rule":
            continue
        r_toks = _content_tokens(f"{rec.get('title', '')} {rec.get('l0', '')} {rec.get('body', '')}")
        if _jaccard(p_toks, r_toks) >= 0.42:
            log_signal("repeat_correction", f"{rec['id']}")
            return rec["id"]
    return None


def _hook_response(event: str, text: str) -> dict:
    if not text:
        return {}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


# Automatic injection on every prompt: silence beats noise.
PROMPT_MIN_SCORE = 6.0
PROMPT_RELATIVE_FLOOR = 0.5
PROMPT_LIMIT = 4
BRANCH_LIMIT = 2
DEFAULT_BRANCHES = {"", "main", "master", "develop", "dev", "head"}


def process_hook(store, client: str, native_event: str, payload: dict) -> dict:
    """Handle one parsed hook payload and return the hook response object ({} = stay silent)."""
    event = get_client(client).canonical_event(native_event)
    if event is None:
        return {}
    cwd = str(payload.get("cwd") or os.getcwd())
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "") or None
    session = SessionState(store.root, session_id) if session_id else None
    if session and event == "SessionStart":
        session.prune_expired()

    project = None
    try:
        project = project_identity(cwd)
    except (OSError, ValueError):
        project = None

    if event == "SessionStart":
        if session and payload.get("source") in {"clear", "compact"}:
            session.reset()
        elif session and session.get_meta("indexed"):
            return {}  # resumed: the index is still in the conversation
        text, listed, tokens = render_index(store, project)
        if not listed or not index_budget():
            return {}
        if session:
            session.mark_listed(listed)
            session.set_meta("indexed", "1")
        log_injection("SessionStart", tokens, [rid for rid, _ in listed], client=client, session_id=session_id)
        return _hook_response(native_event, f"{INDEX_NOTE}\n{text}")

    if event == "UserPromptSubmit":
        prompt = _extract_prompt_text(payload)
        if not prompt or _AUTOMATED.match(prompt):
            return {}
        focus = _focus(prompt)
        issues = ISSUE_RE.findall(focus)
        anchors = normalize_anchors({"topic": list(dict.fromkeys(issues))})
        # Cues are read only in prompts short enough to be typed: long ones quote other people.
        norm_prompt = normalize_text(prompt) if len(prompt) <= 2 * FOCUS_CHARS else ""
        footer = ""
        if DURABLE_CUES.search(norm_prompt):
            footer = "↳ this looks like a lasting rule: consider remember"
            if REPEATED_CUES.search(norm_prompt):
                footer = "↳ the user is repeating themselves: recall what is known, then remember it"
            if session:
                session.set_meta("corrected_at", now_iso())
                _check_repeat_correction(store, prompt)

        hits = search_records(
            store,
            query=focus,
            cwd=cwd,
            anchors=anchors,
            limit=PROMPT_LIMIT,
            min_score=PROMPT_MIN_SCORE,
            require_strong=True,
            relative_floor=PROMPT_RELATIVE_FLOOR,
            local_only=True,
        ) if focus else []
        branch = (project or {}).get("branch") or ""
        if session and branch.lower() not in DEFAULT_BRANCHES and session.get_meta("branch") != branch:
            # What is known about the current issue: once per session, not on every prompt.
            session.set_meta("branch", branch)
            known = {h.record["id"] for h in hits}
            hits += [h for h in _branch_records(store, branch) if h.record["id"] not in known]
        if session:
            # The model already has these in the index and chooses better than a word match.
            hits = [h for h in hits if not session.already_listed(h.record["id"], h.record.get("revision", 1))]
        route = match_active_route(store, anchors=anchors, query=focus)
        header = format_header(project=project, issue=issues[0] if issues else None, route=route)
        text, delivered, tokens = render_hits(
            hits,
            level="L0",
            budget=DEFAULT_BUDGETS["prompt"],
            header=header,
            session=session,
            extra_footer=footer,
        )
        if delivered:
            log_injection("UserPromptSubmit", tokens, [rid for rid, _ in delivered], client=client, session_id=session_id)
        elif text:
            log_injection("UserPromptSubmit", tokens, [], client=client, session_id=session_id)
        return _hook_response(native_event, text)

    if event == "PreToolUse":
        anchors = _extract_tool_anchors(payload)
        if not any(anchors.values()):
            return {}
        # Only match records with explicit anchors to avoid noisy lexical hits on tool calls.
        hits = search_records(
            store,
            query="",
            cwd=cwd,
            anchors=anchors,
            limit=6,
            min_score=5.0,
            local_only=True,
        )
        route = match_active_route(store, anchors=anchors)
        header = format_header(project=project, route=route)
        text, delivered, tokens = render_hits(
            hits,
            level="L0",
            budget=DEFAULT_BUDGETS["tool"],
            header=header,
            session=session,
        )
        if delivered:
            log_injection("PreToolUse", tokens, [rid for rid, _ in delivered], client=client, session_id=session_id)
        return _hook_response(native_event, text)

    if event == "PreCompact":
        # Save an episode checkpoint preserving context before compaction.
        summary = str(payload.get("summary") or payload.get("trigger") or "automatic compaction").strip()
        branch = project.get("branch", "") if project else ""
        proj_name = project.get("name", "session") if project else "session"
        expires = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(timespec="seconds")
        text = f"Checkpoint before compaction ({proj_name}{'/' + branch if branch else ''}): {summary[:200]}"
        remember(
            store,
            text,
            kind="episode",
            provenance="observed",
            cwd=cwd,
            author=f"{client}:{session_id or 'local'}",
            sources=[f"{client} PreCompact"],
            expires_at=expires,
        )
        return {}

    if event == "Stop":
        # One reminder per session, only for a correction nobody saved.
        corrected_at = session.get_meta("corrected_at") if session else ""
        if not corrected_at or session.get_meta("stop_reminded") or saved_since(corrected_at):
            return {}
        session.set_meta("stop_reminded", "1")
        return _hook_response(native_event, "↳ the user corrected something in this session and nothing was saved: consider remember")

    return {}


def _timeout_handler(_signum, _frame):
    raise TimeoutError("hook timeout")


def handle_hook_cli(store, client: str, event: str) -> int:
    """Read stdin JSON, enforce 1.5s timeout, fail open with log."""
    old_handler = None
    try:
        old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
        signal.setitimer(signal.ITIMER_REAL, HOOK_TIMEOUT_SECONDS)
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        resp = process_hook(store, client, event, payload)
        if resp:
            if get_client(client).output == "text":
                sys.stdout.write(resp["hookSpecificOutput"]["additionalContext"] + "\n")
            else:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        return 0
    except Exception as exc:  # noqa: BLE001 - hooks must never block agents
        _log_error(f"{client}:{event} {type(exc).__name__}: {exc}")
        return 0
    finally:
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
            if old_handler is not None:
                signal.signal(signal.SIGALRM, old_handler)
        except (ValueError, OSError):
            pass
