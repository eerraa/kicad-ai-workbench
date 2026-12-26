# KiCad design runs

Use [the entry skill](../SKILL.md) for scope, paths and approval. For a library, use [library checks](library.md) after starting the run.

## Design policy

Check `design_policy` in `kai start` or `kai status <run>`. Read [profile format](profiles.md) only when selecting or changing a profile. Before working, tell the user if note instructions, paths or branches conflict with the actual repository (`source_git` and `source_git_current`) or the user's instructions.

- **`provisional` (default)** treats existing pin and peripheral assignments, circuit topology, component choices, placement and tracks as tentative. Stage improvements for review on a scratch copy when supported by datasheets and calculations. For firmware impacts (GPIOs, peripheral instances, power sequencing), supply a corresponding firmware patch proposal or task list. Leave the user's firmware repository untouched.
- **`frozen`** allows only corrections to defects such as datasheet or design contract violations in the copy. Present other improvements as proposals.
- Read the project's design contract (README, SPEC, etc.) before judging the circuit. Use [finding severity](schematic-review.md#finding-format) for deviations. Under `provisional` you may also propose contract improvements. Both policies preserve originals by default, require evidence and final user approval, and use a [separate source publication procedure](source-apply.md).

## Starting, storage and locking

- Report artifacts outside the workbench or old runs listed by `kai doctor` under `artifacts`. Neither kai nor the agent should delete them.
- For an authorized project or library, `kai start <project.kicad_pro|library>` opens or resumes a copy. It resumes the existing run for the same project. Use `--new` only when requested, or when `notices` ask for a fresh run because the user changed the source. Redo the unapplied edits there, tell the user, and close the old run as `abandoned` once they confirm. Compare `source_git` at creation with `source_git_current` (Git root, branch, HEAD and uncommitted state). Review `warnings` and stderr for changed source branches or commits on resume and missing absolute paths in `profile-notes.md`. Check the next-step guidance.
- Keep files in `<RUN>` under `<release-root>/runs/<run>/` in distributions. Use `scratch/` for experimental design copies, probes, scripts and results and `tmp/` for temporary files. Follow stage references for analysis and review outputs.
- Follow [source publication](source-apply.md) for any source writes. Keep backups and records inside the run. Never write elsewhere in user projects, KiCad user folders (`%APPDATA%\kicad`, `%LOCALAPPDATA%\KiCad`), system temporary folders or other repositories.
- `init` records source SHA-256 values. Use `kai verify-source <run>` to check for drift. Exit 0 means that every copied file is still what the run copied, so 1 also follows an approved source apply that replaced one. Read `source_state`: `identical`, `approved_changes` (only recorded applies and adopted rule refreshes), `drift` (a change without a record of this run, also beside approved ones) or `unverifiable` (damaged manifest, listing, `original/` or publication record). Report the last two to the user. `final` checks source state and approved publication records and reports newly added source files. Keep `original/` read-only and preserve the initial manifest.
- Even read-oriented `kai pcb` commands take `.kai-lock` when writing results. Use finite nonnegative seconds, e.g. `kai --wait-lock 120 <command> ...` or `kai <command> ... --wait-lock 120`. Timeout exits 3. Default 0 refuses an established live owner immediately but allows up to three seconds for a lock creation or release race to settle. `status` and `list` never wait for the lock. Never remove an active lock or bypass it with shell wait or retry loops.
- Inspect `kai list`. If a run has been inactive over 14 days or its source path disappeared, notify the user and ask whether to close it. Never delete run folders directly.

## Successor of a stale run

Once another run publishes a shared file, every other run of that source refuses its own publication, even with identical bytes in `work/`. On an explicit request, start a fresh run and record what it follows:

`kai start <source> --new --successor-of <run> --reason "<why>"`

The new run copies the current source. Gate, reviews, candidates, accepted edits and approvals start empty. `predecessor` in the start output and `run.json` records the old run, its hashes, the shared publications and `unpublished_work`: files whose edits exist only in the old run and were not copied. Redo those that are still wanted through a normal edit copy. The old run is only read. The start is refused when the source differs, when a source change has no validated publication record, when the old run holds its own unpublished edit of a file published since, or when it is locked or closing. Resolve that cause; never edit records to get past it.

## Several runs of one change

For a change that spans libraries and boards, write a `kai.campaign/1` file and read `kai campaign <file>` (or `-` for stdin) for the state and next command of each unit. It is derived from the runs on every read. The command stores, starts, publishes and approves nothing, and `next` carries no approval.

```json
{"schema": "kai.campaign/1", "purpose": "New LED symbol on both boards", "units": [
  {"id": "main", "run": "<run-id>", "publish": ["Main/Main.kicad_sch"]},
  {"id": "aux", "start": {"schema": "kai.job-request/1", "request_id": "<32 hex>", "operation": "run.start",
    "parameters": {"source": "<absolute project path>", "new": true}}, "publish": ["Aux/Aux.kicad_sch"]},
  {"id": "library", "run": "<run-id>", "publish": ["Lib/leds.kicad_sym"], "needs": ["main", "aux"]}]}
```

- A unit names an existing `run`, or a `start` request that must set `new: true` so that its run ID is fixed as `start-<request_id>`. A run returned under another ID is a `conflict`. A failed start needs a new `request_id`.
- `publish` lists work-relative files. `needs` holds back a unit's start and publication until the named units are complete, so it states the order. Publishing boards first leaves them ahead of the library for a while. Publishing the library first makes unfinished board runs `successor_required`. Use `kai impact` to choose units, and agree on the order with the user.
- `completed` needs a `PASS` final that still matches the run and has verified its publications; an edit made after a publication needs approval again. `completed_then_superseded` also counts as complete: only validated publications of other units changed the source afterwards. Do not repeat final on such a unit; it would now fail on the source. `gate` is shown but not required.
- Inspect `conflict`, `interrupted` and `unavailable` before anything else. `successor_required` needs a [successor](#successor-of-a-stale-run); then name the new run in the file. Records of a `closed` unit are not validated, so close runs only after the campaign is complete, and close the runs whose published files other units use last (a shared library after its boards). Once such a run is closed, finished units read `unavailable` with the closed run named. That is missing proof, not a conflict: do not repeat their work.

## Project stages

Complete the requested stages within scope. PCB work without a valid schematic gate PASS is allowed, but its results stay `UNVERIFIED EXPERIMENT` and must not go to production.

| Stage | Procedure |
|---|---|
| 0 Preparation | Doctor → start → `profile-notes.md` and design contract |
| 1 Authoritative checks | `kai erc <run>`, `kai erc <run> --strict`, `kai netlist <run>`, plus `kai drc <run>` and `kai drc <run> --strict` if a PCB exists ([baseline](#strict-drc-baseline)) |
| 2 Summary | `kai context <run>` and only relevant parts via `kai pins <run> U1,U3` |
| 3 Datasheets | `kai datasheets <run>` per [schematic review](schematic-review.md) |
| 4 Static analysis | `kai happy <run>` per [analysis skills and outputs](schematic-review.md) |
| 5 Deep review | [Review plan and group submissions](schematic-review.md) → `kai review-merge <run> --plan-id <id>` |
| 6 Independent review | Read-only cross-check of high-risk or weakly supported items only |
| 7 Circuit corrections | Prepare a copy with `kai edit <run> <label> --prepare` and edit the schematic there. With a board, run `kai pcb sync <run> <label> --continue` on the same copy. Check with `--check` and apply only within the approved scope. Reverify changed blocks. |
| 8 [Gate](release.md) | `kai gate <run> --status <status> --reason "..."` with PASS, CONDITIONAL or BLOCKED. PASS binds schematic and review evidence hashes. |
| 9 Placement | `kai pcb sync` for schematic changes. Follow [PCB layout](pcb-layout.md) to check `kai place` copies, obtain approval and run `kai edit --apply`. |
| 10 Critical nets | `kai classify <run>` → review and finalize `critical-nets.json` |
| 11 Routing | [Freerouting or grid candidates](pcb-layout.md) → compare → accept |
| 12 Optimization | Obtain approval for the target nets before optimization can auto-adopt. Review any fillet edit separately. |
| 13 [Final](release.md) | `kai final <run>` → conclusions in `<RUN>/review-notes.md` → `kai report <run>` |
| 14 Manufacturing | Only when needed, run `kai export` subject to [release checks](release.md#manufacturing-outputs). |
| 15 Close | Follow the closing procedure after user confirmation. |

### Strict DRC baseline

Run `kai drc <run> --strict` before the first change. While the copy is unmodified, kai keeps the result in `reports/strict-drc-baseline.json`; after a change no baseline can be made. Later runs, `kai evidence` and the edit check report `since_start`: what is new or gone by check and items. The edit check also compares the copy with `work/`, which already holds earlier edits. Each line names its baseline. Without `--strict` the edit check leaves schematic parity out and says so (`not_compared`). `kai drc --strict` gives null for `since_start` and `since_start_baseline` when there is no baseline. `kai evidence` leaves the field out then, and also when the current strict result was made without schematic parity. `kicad_versions` marks a baseline of another KiCad version.

This record blocks nothing itself, and most findings need no repair. But `kai final` fails on ERC errors, DRC errors, open connections and parity issues of the ordinary checks, old ones included, and publication then needs a [user decision](source-apply.md#procedure). Tell the user early about those, a broken outline, and rules or ignored checks that look wrong. Open connections on an unrouted board are normal. Repair a finding only within the requested scope.

Use [PCB tools](pcb-tools.md#commands) for geometry and copper diagnostics, and [PCB edits](pcb-edits.md) for deltas. Prefer summaries and diffs to full netlists or boards.

## Machine output

`kai --json <command> ...` prints exactly one `kai.cli-result/1` JSON object on stdout. The flag stands before the command. Without it output is unchanged. The process exit code is the same in both forms and progress and warnings stay on stderr. The JSON is ASCII-safe, so it survives any console code page.

| Field | Meaning |
|---|---|
| `kind`, `command`, `run_id` | What the result is about. `edit` names its mode, e.g. `["edit", "--check"]`. |
| `exit_code`, `execution`, `error` | `completed` is exit 0, `refused` is exit 2 (kai stopped the command) and `failed` is any other exit, including an exit 2 passed on from kicad-cli or the evidence gate. `error.message` gives the reason. It is null when the command reported only its own result: read `data`. `completed` says nothing about design quality. |
| `coverage` | `complete`, `partial`, `skipped` or `unavailable` for checks, PCB analyses and staged copies, otherwise `not_evaluated`. `complete` can include defects. |
| `adoption` | `needs_review`, `blocked` or `not_evaluated` for candidates and edit copies, otherwise `not_applicable`. `eligible_without_approval` is always false. A build with blockers still exits 0. |
| `counts`, `reports` | Integer summary fields, and report files with SHA-256 and size. A null hash means the file could not be read. |
| `notes`, `messages`, `data` | Conversion notes, the human stdout lines, and the command's structured result. NaN and Infinity become null with one note each. |

## Next actions and evidence

Read `next` from start or run `kai status <RUN> --next` on an authorized run. Choose `--focus schematic|placement|routing|library` appropriate to the run type. Required checks and approvals still apply.

- With `consistency` of `busy` or `unstable` defer action recommendations. For an interrupted close inspect its records first. A `recovery_required` job never clears and keeps `--next` blocked: read its record, check what it left in the run, report it, then continue with direct commands by stage.
- Distinguish `gate.recorded` from currently valid `gate.effective`. Read `blocked` reasons and `review_required` judgments first. Obtain separate approvals for `approval_required`.
- Choose one in-scope `ready` action, validate arguments and reread the result. Treat `hint.command` as explanatory text. Never execute it verbatim. Pass the exact run path and verified arguments. Investigate repeated identical results.
- Saved DRC, ERC and netlist results are bound to the installed `kicad-cli`. After a KiCad update `ready` offers these checks again and `kai drc <run> --strict` measures anew. `kicad_cli_not_found` under `blocked` means that no saved result can be confirmed and no check can run here.
- Candidate guidance names only comparable boards generated since the most recent work change or final check. It excludes failures and derivatives of edit copies. Query older candidates directly by ID when needed. For routing from edits inspect `derived_edit` checks and blockers per [PCB layout](pcb-layout.md).
- `kai status <RUN> --history 10` shows selected fields from recent run journal events (1–100). Check job receipts separately.
- `kai status <RUN> --calls` shows auxiliary calls newest first from the latest 200 recorded for this run, default 20. Use a returned `tool_name` for filters. Add `--tool-name board_summary --call-status error --limit 5` for up to five failures of that tool. Status values are `ok` and `error`. Limits range from 1 to 200. `stats` includes the entire run regardless of filters.
- History omits arguments, paths and raw errors. `timing_scope: command` measures the entire command. Even `ok` with `coverage: incomplete` indicates limited coverage. Inspect the result file for verdicts and omissions. In `errors_by_kind` check inputs for `validation`, file availability for `not_found`, and duration and scope for `timeout`.

See [jobs](jobs.md) for typed requests, cancellation, progress and receipt recovery.

## CLI and environment isolation

- Use `kai cli [--timeout S] <run> [--] <kicad-cli arguments>` for permitted checks and exports. Commands such as `upgrade` and `jobset` are refused. Inputs must be under `<run>/work/` or `<run>/scratch/`. Output (`-o`) must be a new file or empty folder under `<run>/scratch/`. Relative paths start at `work/<project>/` or `work/` for libraries. Use e.g. `../../scratch/out.pdf` or absolute `<run>/scratch/out.pdf`. VRML `--models-dir` is relative to the `-o` output folder. Avoid links, junctions and hard links. Quote comma lists in PowerShell as `-l "F.Cu,B.Cu"`. Only `kai export` writes to `exports/`.
- Use `kai pcb build` deltas, `kai place` or `kai route` when supported. For unsupported outline, zone, footprint, pad or graphic changes, edit `.kicad_pcb` as text in `scratch/edit/<label>/` and run `kai edit --check`. For library runs edit the `.kicad_mod` or `.kicad_sym` files in `work/` and run `kai libcheck`.
- Run `pcbnew` only through `kai pcb script`. Use the supplied `kai.via_width` and `kai.delete_item` in place of no-argument `GetWidth()` and `board.Remove()`. Never script changes covered by track, via, placement or net operations. Convert repeated work or persistent `--check` failures into delta operations. Query via `kai pcb query` and `dump`.
- kai isolates child temporary files, settings and caches in the portable release under `.kai-state/` and run `tmp/`. It uses copies of global library tables and leaves KiCad and user library tables untouched. Direct shell tools lack these protections.

## Closing and retention

After user confirmation run `kai close <run> --status done|blocked|abandoned --reason "..."`. Include status and reason even for blocked or abandoned work. A request to pause or await resumption never authorizes close.

Closing creates `archive/<run>/` with a KiCad-openable resulting project, records, reviews, analysis, changes against source, cited datasheets and manufacturing outputs. It removes the run only after verifying all file hashes. Snapshots and candidates are lost and `kai rollback` becomes unavailable. Specify `--keep scratch/<path>` for scratch results to preserve. See [source publication](source-apply.md) for automatic backup and record retention and source recovery boundaries.
