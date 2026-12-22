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
from .entities import ISSUE_RE
from .format import SessionState, format_header, render_hits, render_session_map
from .lang import DURABLE_CUES
from .remember import _content_tokens, _jaccard, remember
from .retrieval import search_records
from .routes import match_active_route
from .schema import (
    DEFAULT_BUDGETS,
    effective_kind,
    loci_state_dir,
    normalize_anchors,
    normalize_text,
    project_identity,
)
from .stats import log_injection, log_signal


HOOK_TIMEOUT_SECONDS = 1.5

EDIT_TOOLS = {
    "Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "edit_file", "write_file", "replace",
}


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


def _extract_tool_anchors(payload: dict) -> tuple[dict, bool]:
    """Extract path/command/tool anchors and whether the tool edits files."""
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

    anchors = normalize_anchors({
        "path": paths,
        "command": cmds,
        "tool": tools,
        "topic": [],
    })
    is_edit = tool_name in EDIT_TOOLS
    return anchors, is_edit


def _extract_prompt_text(payload: dict) -> str:
    for key in ("prompt", "user_prompt", "message", "text"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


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
PROMPT_RELATIVE_FLOOR = 0.35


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
        text, delivered, tokens = render_session_map(
            store,
            project,
            budget=DEFAULT_BUDGETS["session_start"],
            session=session,
        )
        if delivered:
            log_injection("SessionStart", tokens, [rid for rid, _ in delivered], client=client, session_id=session_id)
        return _hook_response(native_event, text)

    if event == "UserPromptSubmit":
        prompt = _extract_prompt_text(payload)
        if not prompt:
            return {}
        norm_prompt = normalize_text(prompt)
        issues = ISSUE_RE.findall(prompt)
        anchors = normalize_anchors({"topic": list(dict.fromkeys(issues))})
        branch = project.get("branch") if project else None
        context_anchors = {"topic": [branch]} if branch else None
        is_correction = bool(DURABLE_CUES.search(norm_prompt))
        footer = "↳ this looks like a lasting rule: consider remember" if is_correction else ""
        if is_correction and session:
            session.set_meta("user_corrected", "1")
            _check_repeat_correction(store, prompt)

        hits = search_records(
            store,
            query=prompt,
            cwd=cwd,
            anchors=anchors,
            limit=8,
            min_score=PROMPT_MIN_SCORE,
            require_strong=True,
            relative_floor=PROMPT_RELATIVE_FLOOR,
            context_anchors=context_anchors,
        )
        route = match_active_route(store, anchors=anchors, query=prompt)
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
        anchors, is_edit = _extract_tool_anchors(payload)
        if is_edit and session:
            session.set_meta("edited", "1")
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
        if not session:
            return {}
        if session.get_meta("stop_reminded") == "1":
            return {}
        edited = session.get_meta("edited") == "1"
        corrected = session.get_meta("user_corrected") == "1"
        if not (edited or corrected):
            return {}
        session.set_meta("stop_reminded", "1")
        msg = "↳ this task had edits or a correction: consider saving lasting lessons with remember"
        return _hook_response(native_event, msg)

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
