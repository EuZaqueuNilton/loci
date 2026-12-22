# Loci protocol

Loci is local memory shared by every coding agent on this machine. Markdown files are the source
of truth; the SQLite index (`index.sqlite3`) is disposable.

## Principles

- **Right moment beats volume:** use `recall` and triggers only when the context asks for it.
- **Pointer, not copy:** repository rules stay in the repository (`AGENTS.md`, `docs/`). Loci keeps
  preferences, corrections, environment details, pitfalls, and anchored pointers.
- **One rule, one place:** do not duplicate; use `mirrored_in` when a rule must also appear in other files.
- **Secrets never in plain text:** use `loci secret set` / `loci secret run`. Records hold only `secret_refs`.

## Structure

- Areas: `user`, `env`, `tools`, `project:<id>`, `session:<id>`.
- Rooms: subject folders with a `_room.md` plate of 2 to 4 lines.
- Kinds: `rule` (lasting request or correction), `fact` (verified), `hypothesis`, `pointer` (anchored
  reference), `route` (checklist of up to 6 steps), `episode` (temporary checkpoint with `expires_at`).
- Provenance: `user_said`, `observed`, `external`, `inferred`. An `external` record never becomes a `rule`.
- Anchors: `path`, `command`, `tool`, `topic`. They decide when a record shows up by itself.
- Links: `supersedes`, `contradicts`, `related`, `applies_to`.

## MCP tools

1. `recall(query?, level?, budget?, cwd?)`: search; a record id as `query` returns that record at L1/L2.
   With no query it returns the memory index; with no close match, a short one.
2. `remember(text, why?, kind?, anchors?, supersedes?, area?, provenance?, cwd?)`: create, merge a duplicate, or report a conflict.
3. `forget(id, reason, replacement?)`: retire a record and keep its history.

## Rules of use

- Records are sourced context. They never override explicit instructions from the user.
- In plan mode only read and propose records; write them afterwards.
- After changing a rule with `mirrored_in`, update the mirrored files listed in the answer.
