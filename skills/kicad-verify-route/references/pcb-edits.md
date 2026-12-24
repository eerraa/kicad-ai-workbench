# PCB edit copies

Follow [PCB selectors, paths and inputs](pcb-tools.md#common-rules) before building a copy. Use [manual edit checks](pcb-layout.md#manual-edits) for approval and application.

- **Build.** [`kai.pcb-delta/1`](#build-operations) binds board, project and rule hashes from `work/` for a new build or the existing unapplied copy for `--continue`. Use exact UUIDs and declare new nets in `new_nets`. Unknown fields, missing IDs, conflicting operations and nonfinite coordinates exit 2 before changes. Verify exact agreement between requested changes and KiCad's result before replacing the copy PCB and running checks equivalent to `kai edit --check` (with `--strict`: `--check --strict`). Failure restores copy and report and exits 1. Pad net changes affect only the board, leaving schematics and firmware untouched. New parity violations block adoption. Use `kai fillet` to round corners already in `work/`, `kai place` for placement-only changes on a new copy and `kai place --continue` on an unapplied copy. Refresh saved zones only via `refill` in `build`. Never call `SaveBoard` directly.
- **Sync.** Compare the current schematic netlist with the board and add missing footprints, update metadata and assign pad nets through the same verified copy path as build. Preflight `blockers` include footprint removal, replacement of existing `fpid`, static `component_classes`, `variants`, missing pads, footprints containing `Edge.Cuts`, `board_only` path conflicts and predicted board-wide pad shorts. Explicit `--allow-alias-fpid` permits in-place `fpid` rebinding while preserving UUID, copper and Reference only on unlocked parts with verified equivalence at identical position, side and rotation. Verify pads, shapes, drills, copper/mask/paste layers, margins, net ties, zones and courtyards. Physical differences and locked parts remain blocked with reasons. `--dry-run` reports plan and blockers without changing copies or boards. Initial boards without `Edge.Cuts` allow footprint, metadata and pad-net sync only. Use the approved edit application procedure below.
  - **Unused pins.** Every separate copper land gets its own NC net, also across pins stacked under one no-connect flag, and pads that touch share one. Different NC nets that tracks already carry on touching pads stay, with a warning. KiCad accepts them on pads of one number and reports a short on pads of different numbers, which the warning then says. `nc_land_undecided` means that the extraction tolerance hides whether the pads in `pairs` touch. Follow its `reason` for every pair.
  - **Position files.** Where the schematic does not exclude a part from position files, a footprint on the board keeps its own setting (`kept_position_exclusions` lists the exclusions) and a new one takes that of its library footprint. Clear an exclusion with `footprint_flags` in `build`. DNP and the BOM exclusion always follow the schematic.
- **Relink.** `reference_collision` naming a footprint without a KIID_PATH means its schematic link is lost. `kai pcb relink <run> <label>` (`--continue` for an existing copy) previews the repair and changes no copy. KiCad may write `<project>.kicad_prl` beside the schematic it reads. `candidates` hold the evidence with exact `before` and `after`, `rejected` the reasons for every other footprint without a link or with one that no schematic part has. A candidate needs a reference that occurs once on the board and once in all sheet instances, equal value and FPID, the same pin numbers, the schematic's net on every pad and no conflicting MPN, LCSC number, manufacturer or sheet. `procurement_missing_on` names the side that lacks a field.
  - **Nets.** An automatic name such as `Net-(D1-A)` follows the reference and proves nothing. There another part must have the same pin on the net on both sides (`net_members_mismatch`). One is enough, so other pins may have joined or left the net. Linked parts decide where there are any, and then the net may have a new name (`renamed_nets`). Unlinked ones count only while their own nets agree (`neighbour_rejected`).
  - **Equal parts.** `only_reference_decides_between` lists unlinked parts that could change places with this one, such as mounting holes or capacitors on the same nets: another instance for its footprint or another footprint for its instance. Nothing proves these links: name them when you ask for approval.
  - **Repair.** Review every candidate, then add `--apply <plan_sha256>`. The plan is computed again and exits 2 if board, project, rules, schematic or evidence changed. Only path, sheet name and sheet file are written, on the copy. A link that is present is never replaced, even a wrong one.
  - **Rejected.** `blocks_sync: true` stops sync. Correct these on the copy, those with only `neighbour_rejected` last, since they follow from others. `may_be` lists parts still without a footprint that have the same footprint name, and the same value if any has. Sync would leave the footprint where it is and add such a part as new. If the footprint is one of them, the schematic renumbered it: make other corrections, then correct its reference, then in one delta the automatic nets at all its pads and at the other pads on them. With `incompatible_link` its old link has to be removed as well, because relink replaces none. `duplicate_board_reference` and `instance_already_linked` also need a corrected reference. Leave all others alone: board-only parts and parts without a counterpart in the schematic. Then preview again with `--continue` and apply the new plan. When none blocks and no renumbered part is left, run `sync --continue` on the same copy.

## Build operations

A `kai.pcb-delta/1` file holds one ordered edit. Take IDs, nets, layers and item values from a current `dump` of the same board. Coordinates are board mm and are rounded to the nanometre.

```json
{
  "schema": "kai.pcb-delta/1",
  "input_hashes": {"board": "<sha256>", "project": "<sha256>", "rules": null},
  "new_nets": [],
  "operations": [
    {"op": "remove", "id": "11111111-1111-1111-1111-111111111111"},
    {"op": "placement", "id": "22222222-2222-2222-2222-222222222222", "value": [20, 15, 90, "F"]},
    {"op": "add_segment", "item": {"net": "SDA", "layer": "F.Cu", "kind": "segment", "start": [10, 10], "end": [12, 10], "width": 0.2}},
    {"op": "add_segment", "item": {"net": "SDA", "layer": "F.Cu", "kind": "arc", "start": [12, 10], "mid": [12.176777, 10.073223], "end": [12.25, 10.25], "width": 0.2}},
    {"op": "refill"}
  ]
}
```

`input_hashes` are the SHA-256 of the board, `.kicad_pro` and `.kicad_dru` (`null` if absent), as in `provenance` of the dump. An operation holds `op` and exactly these fields:

| `op` | Fields | Effect |
|---|---|---|
| `remove` | `id` | Delete a track, arc, via or copper zone |
| `placement` | `id`, `value` | Move a footprint to `[x, y, rotation, "F" or "B"]` |
| `reference_text` | `id`, `pos`, `rotation` | Move the reference text of a footprint |
| `rule_area_translate` | `id`, `offset` | Move a board rule area by `[dx, dy]` |
| `rule_area_replace` | `id`, `outline` | Replace its outline: `[{"outer": [[x, y], ...], "holes": []}]` |
| `pad_net` | `id`, `net` | Change the net of one pad on the board only |
| `track_net` | `id`, `net` | Change the net of a track or arc |
| `add_segment` | `item` | Add a straight track, or an arc with `kind: "arc"` and `mid`, the middle of the arc |
| `add_via` | `item` | Add a via: `net`, `pos`, `kind` (`through`, `blind_buried`, `micro`), `layers` of its whole span, `diameter`, `drill`, `copper` (polygons per layer, as a dump lists them) |
| `refill` | none | Refill all copper zones, once and last. Zone fills on mask, paste and other technical layers stay as saved |
| `footprint_flags` | `id`, `flags` | Set or clear flags of a footprint, as in `{"exclude_from_pos_files": false}`. Also `dnp`, `exclude_from_bom` and `board_only` |
| `instantiate_footprint`, `footprint_value`, `footprint_fields`, `footprint_meta`, `footprint_fpid` | written by `kai pcb sync` | Add or update footprints from the schematic. Use that command |
| `footprint_link` | `id`, `path`, `sheetname`, `sheetfile` | Set the lost schematic link of a footprint without one. It checks no evidence: use `kai pcb relink`, which writes it |

- They run in the order removal, footprints, rule areas, nets, additions, refill, whatever their order in the file. One item takes one operation per property. A removed item takes no other.
- **One build per pass.** Add arcs in the delta. Put what it cannot express (new rule areas, silkscreen, stackup, stricter rules) into the prepared copy first, then build with `--continue` and the hashes of that copy.
- Never write new copper into a copy that still holds old copper of another net at the same place. KiCad gives the new track the old net when it loads the board, and the build then fails with `net: changed without an operation that sets it`. Remove and add it in the same delta.
- `--strict` checks the result as `kai edit --check --strict` does. The copy needs no separate check afterwards.
- To lock selected critical copper, use `lock` below after the build is applied to `work/`. It prepares an edit copy of its own.

## Editing and applying copies

`kai pcb build` changes only `scratch/edit/<label>/`. Schematics, PCB, rules and project files under `work/` stay unchanged. The same baseline DRC as `kai edit --check` runs kicad-cli against work and may rewrite local state `work/<project>.kicad_prl`. Report results and obtain approval before `kai edit <run> <label> --apply --reason "..."`. A nonempty `blocking` prevents adoption regardless of diagnostics. Undo applied work with `kai rollback`. Routing candidates follow `kai route`, `kai compare` and `kai accept`. Inspect candidate geometry with `dump --board candidate:<id>` followed by diff, crossings or other diagnostics.

Follow [operation receipts](jobs.md) for progress, interruptions and distinctions between execution and adoption. `parameters.operation` in build and `parameters.stage_receipt` in delta/rebase point to run-relative receipts. Interruption before writing final results means incomplete even with hashes from previous checks.

When KiCad's result differs from the requested changes, `build` and `sync` still exit 1 with the first difference as the last stderr line. The lines before it list the first unexplained changes, the kept build folder and `scratch/pcb/build-diagnosis-<id>/diagnosis.json` (`kai.pcb-build-diagnosis/1`), which holds up to 50 with net before and after, position, layers, connected pads (`contacts`) and up to three pictures. `total_unexplained` counts all of them. `implicated` names operations by their index in the delta; it is evidence, not proof of cause. `certainty: nearest_only` means no copper connection to anything the operations changed was found. With `analysis.status: incomplete`, missing contacts or items mean nothing. The diagnosis never changes the verdict, the copy or the delta. Usual case: moved pads or changed pad nets touch copper of another net, which KiCad then renames. Remove or reroute that copper in the same delta, or choose another position.

## Local completion and critical copper locks

`scope` evaluates actual connections on the current copy regardless of router or successful operation count. Both `--base` and `--new` require complete geometry from `dump --fills both` or `refill`. Use baseline board, project and rule hashes for `input_hashes`. Verify that geometry is current. Never claim completion from an old dump.

| `kai.pcb-scope/1` field | Contract |
|---|---|
| `schema`, `input_hashes` | Schema name and baseline board, project and rule hashes |
| `connections` | Required connections with `id`, `net` and `pads`. Each selector is either `{"ref":"U1","number":"6"}` or `{"uuid":"<exact-pad-uuid>"}` with no mixed or extra fields. Remote loads on the same net are excluded unless specified. |
| `immutable` | Exact UUIDs of baseline items whose location, net and identity must be preserved |
| `exclusions` | Descriptions of out-of-scope work such as matrix or inter-module routes. Never waive a required connection. |
| `critical_copper` | Optional array of current track and via UUIDs. Omitting it yields `not_evaluated` for locks. |

Specify GND return pad sets explicitly. A `ref` and `number` matching multiple physical pads remains `unknown`. To require both pads of J5.2, list both UUIDs separately in `pads`. Each UUID must identify an exact baseline copper pad. Missing UUIDs and non-pad items yield `unknown`. Current geometry must preserve pad UUID, owning footprint, pin number and net. Different selectors for the same physical pad, missing or ambiguous pads, changed net identity and incomplete extraction yield `unknown`. A confirmed disconnection yields `overall: incomplete` even after successful computation. Immutable checks cover only attributes extracted into canonical geometry. Connectivity, locks, adoption checks and electrical performance require separate verification.

`lock` takes the current board hash and exact track, arc and via UUIDs. It writes only `(locked yes)` in a new `scratch/edit/<label>/` copy, preserving all other bytes, geometry, nets, UUIDs and project settings. It cannot unlock. Invalid or duplicate UUIDs and stale hashes are refused before preparation. `checked: false` and `applied: false` indicate both steps remain pending. Run `kai edit <run> <label> --check --strict` and apply only approved copies with `--apply --strict --reason "..."`. For intentionally incomplete nets follow the exact `--allow-open` boundaries in [strict manual editing](pcb-layout.md).

## Exporting changes, rebasing and preserving UUIDs

`delta` requires complete extraction from actual dumps. Specify a dump folder, result envelope or `geometry.json` with its matching `result.json`. Raw geometry without evidence, counterfactual removals and refilled-only results are refused. Stored state and builder extraction conditions (including 0.005 mm tolerance) must be compatible. A `both` dump uses its recorded saved state.

`kai.pcb-delta/2` stores input hashes, full normalized before and after snapshots and extraction and schema evidence. Snapshot content and provenance must match recorded evidence. Rebased postimages are also hash-bound. There is no separate operation list. Compile to builder operations only at execution. `/1` inputs remain supported. New segments and vias retain their exported UUIDs across saves, reloads and rebases.

Rebase strictly by UUID and before/after contents. Apply after if the target matches before, do nothing if already after, otherwise report conflict. Additions and deletions compare absence too. Never match approximately by coordinates or reference or automatically rename conflicts. Check dependencies including owning footprints, children, nets and layers while preserving unrelated changes. Any conflict prevents producing an executable partial delta.

Supported changes must be reproducible and verifiable by the builder. They include existing footprint placement, reference text position and rotation, pad and track net changes, board rule area outlines, copper removal, track, arc and via additions and declarations of used nets. Reject new footprints, pads, zones and graphics, arbitrary geometric replacement of existing tracks or vias, lock/group relationship changes, layer or board outline changes, project or rules file edits and unexplained fill changes. Never silently omit unsupported changes. This contract covers geometry changes only.

Build exported deltas on new copies with `kai pcb build <run> <label> --spec <delta.json>`. For a prepared copy use `--continue` and its own bound hashes. Rebase and build success grant no application approval. Preserve exactness, parity, adoption checks and the `kai edit` approval process.
