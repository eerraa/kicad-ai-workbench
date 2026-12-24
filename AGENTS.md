# KiCad AI Workbench — Agent Entry Point

Common instruction router for AI coding agents (Claude Code, Codex CLI, Pi, Antigravity, etc.). Paths are relative to the workbench root. This file owns task routing and safety/approval boundaries; detailed procedures live in the owner documents below.

## Task Classification & Minimal Reading

Read only the row matching the current request, and open stage documents only when entering that stage.

| Request | Owner Document | Scope |
|---|---|---|
| Workbench software, tests, docs changes | [Development Rules](docs/workbench-development.md) & [CONTRIBUTING.md](CONTRIBUTING.md) | Code targets, testing, contribution workflow |
| Any KiCad design, library, routing, export or publication task | [Entry Skill](skills/kicad-verify-route/SKILL.md) | Session start, authority, choice of the procedure |
| Installation, host integration & security model | [README](README.md) / [SECURITY.md](SECURITY.md) / [Decisions](docs/decisions.md) | Setup, opt-in host integration, threat model |

## Approval & Scope Boundaries

- Workbench software development and KiCad design runs are strictly separate tasks. Approval to develop the workbench does **not** authorize creating design runs, modifying user boards, applying to source files, or exporting manufacturing packages. Never resume a paused design run without explicit instruction.
- Keep `main` clean; implement workbench code changes on a feature branch or dedicated worktree, committing verified logical units with the contributor's configured Git identity. Never push, merge into `main`, rewrite history, or discard/overwrite another contributor's or user's changes without explicit authorization.

## Design Safety Boundaries

Follow the [entry skill](skills/kicad-verify-route/SKILL.md#authority) for authorization, privacy, evidence and design safety. Use only the stage owner for operational details. Preserve these boundaries in workbench changes.
