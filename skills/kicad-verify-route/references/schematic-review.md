# Schematic verification (Stages 3–6)

Follow the [project stages](runs.md). Locate vendor references and caches through the quick doctor's paths.

ERC cannot establish correct operation. Support judgments with physical datasheet page citations and calculations. Never invent specifications or recommended connections. Mark missing evidence or requirements `UNVERIFIABLE`.

## Datasheets (Stage 3)

- Run `kai datasheets <run>` for requested manufacturer PDFs. Cite only verified run copies under `work/<proj>/datasheets/`.
- Distributor skills (digikey, mouser, lcsc, element14) are disconnected because they require API keys and send the BOM externally.
- Read [datasheet cache](datasheets.md) only to add sources or manually obtained PDFs.

## Static analysis and skill boundaries (Stage 4)

Run `kai happy <run>`. Avoid global junctions for vendor skills `kicad` and `datasheets` because generic names cause trigger collisions. Open only required sections through `paths.kicad_happy_*` from `kai doctor --quick` as described in Stage 5. Workbench instructions take precedence over vendor paths and procedures. With a board, run [`kai advisory <run>`](pcb-tools.md#analyzer-findings-against-geometry) before reporting its keepout, courtyard or unrouted-net findings.

`spice` and `emc` are optional. When needed, read `skills/<name>/SKILL.md` under `paths.kicad_happy_root`. State whether each analysis was performed or skipped under policy. Keep analysis outputs under the run's `analysis/` as `kai happy` does.

For visual review run `kai review images <RUN>`. The default exports SVG and PNG. Use `--formats svg` for SVG only. Compare `instances` with `rendered`, check errors and inspect the file identified by `manifest` for sheet instance paths and image hashes. Disclose partial sheet coverage.

`--max-size-px 1568` caps the longer PNG edge (range 1–4096). Use `--black-and-white` for monochrome and `--theme <name>` for a KiCad color theme. These options also apply to [PCB layer images](pcb-tools.md#local-diagnostics-and-copy-comparisons).

## Deep review (Stage 5)

- Read “Deep Review Pass” in `paths.kicad_happy_skill` and the document at `paths.kicad_happy_deep_review` first. When creating or reading the extraction cache (`work/<proj>/datasheets/extracted/`), also read `paths.kicad_happy_datasheets_skill`.
- Group by risk in order of power ICs, MCUs, USB/high speed, RF and protection circuits. Write human-readable results to `review/<group>.md`.

### Review plan and group submissions

1. One coordinator runs `kai happy <RUN>` against current work, then `kai review plan <RUN>`. To specify requirements and independent groups, add `--spec review/scope.json` with run-local JSON like this. Unspecified netlist components stay in the default `schematic` group.

```json
{"items":[{"ref":"C1","pin":"1","requirement":"Connection to U1 supply pin","source":"SPEC v1 section 2","groups":["power","independent"],"required":true}]}
```

2. `basis` defaults to `schematic`. For `pcb` items check footprint paths and, for specified pins, pad-to-net correspondence. They bind the board: any later board change makes the plan stale and invalidates PASS. Inspect `unresolved` and the actual plan targets. Put multiple reviewers of the same requirement and target in the same item's `groups`.
3. Reviewers read copies in `scratch/review/<id>/inputs/` and return results in the format of `scratch/review/<id>/templates/<group>.json`. Independent reviewers must not read other conclusions beforehand. Only the coordinator runs commands on the original run and writes submissions. Use the same forms for individual reviews.
4. Keep `plan_id`, `input_sha256` and `group`. For each assigned `item_id` in `results` fill `outcome`, `reason` and `findings`. `confirmed` requires info evidence. `defect` requires error or warning evidence. Cite the component or designated pin (e.g. `C1.1`) as below. `components`, `pins` and `nets` are arrays of exact names in the bound netlist. Validate calculations and prose claims separately from name checks. Both `unverifiable` and `not_applicable` require reasons and block PASS on required items.
5. The coordinator stores one result per group in `review/plans/<id>/submissions/<group>.json` and merges with `kai review-merge <RUN> --plan-id <id>`. Resolve and recheck missing, duplicate, conflicting or wrong-plan submissions. For input changes, replan as below. Independent review and gate decisions remain separate after merge.

For existing runs without a plan, `kai review-merge <RUN>` can merge `analysis/deep_review.parts/<group>.json` files containing `{"findings": [...]}` or finding arrays. Never mix submission formats on planned runs.

Only `kai review-merge` may generate `analysis/deep_review.json` and `reports/deep-review-summary.json`. Verify [gate evidence](release.md) before recording a verdict.
- Keep one-off calculation scripts under `analysis/helpers/`.

### Reassessing groups after changes

Rerunning `kai happy` may change timestamps and storage folders. The existing plan remains valid if fresh analysis of the current design succeeds and relevant analysis contents and all other inputs match. Merge still verifies the original review copies' hashes.

After correcting citations in quarantined or partially verified submissions, check `kai status <RUN> --next`. If `ready`, merge again with the same plan ID. A changed or missing calculation script on a merged plan makes it `stale`. Reassess affected groups as follows.

1. Check the active plan ID and evidence with `kai status <RUN> --next`. Refresh authoritative checks and `kai happy <RUN>` after design changes. If the previous merge was complete and the active plan, review engine and journal hashes are verifiable, run `kai review plan <RUN> --reuse-from <current-plan-id>`. This rereads the previous scope file by default. To reduce required items or assigned groups, verify authorization and scope and create a fresh plan without reuse.
2. Base reuse on cited evidence. Recheck relevant groups after PDF replacements, script changes, requirement, target or assignment changes, or PCB changes. Recheck everything after shared changes to ERC, netlist, schematic static analysis, project settings or profile. Even with identical shared evidence, changed subsheets require fresh reviews of groups containing electrically connected components and of the PCB. Recheck all groups if sheet mapping is unclear.
3. Verify that all dependencies are recorded. For untracked inputs such as files read separately by scripts or external specifications mentioned only in prose, repeat `--recheck <group>` while planning or start fresh. Assess the validity and independence of carried evidence separately.
4. Compare `reused_groups`, `pending_groups` and `recheck_reasons`. Reused submissions are copied into the new plan with originals preserved. Only pending groups get new forms. After collecting pending submissions the coordinator merges the full set under the **new plan ID**. Replan if reused submissions or scripts change mid-review. Even full reuse never carries forward PASS.

### Finding format

| Field | Content |
|---|---|
| `category` | Category name |
| `severity` | `error` for nonoperation, damage, absolute maximum violations or breaches of mandatory datasheet or design contract requirements. `warning` for departures from recommendations or insufficient margin. `info` for evidence of completed checks. |
| `confidence` | `high`, `medium` or `low` |
| `summary` | One line. `description` and `recommendation` are optional. |
| `evidence.components` / `nets` / `pins` | Target components, nets or pins. At least one required. |
| `evidence.datasheet` | `[{mpn, page, quote}]`. Use a PDF filename or stem under `work/<proj>/datasheets/`, physical PDF page number and verbatim text from that page. Mark omissions with `...`. |
| `evidence.computation` | `{description, result, script}`. Optional `script` is the run-relative helper path. |

Provide at least one of `evidence.datasheet` and `evidence.computation`. `kai` fills `detector`.

- `review-merge` strips only the final `.pdf` before passing stems to the validator, preserving dots and suffixes such as `device.rev1`. It leaves group files and PDF names unchanged.
- Verify quotes with `kai pdftotext -f <p> -l <p> <pdf> -`.
- Findings the gate cannot verify become `quarantined`. Never use them as verification evidence.
- Preserve confirmed `severity`. Document exceptions or acceptance decisions by `finding_id` in `kai gate --reason`.
- For HTML-only documentation (e.g. Nordic), record the URL and exact quote. The evidence gate marks these `partial`, and any `partial` finding blocks PASS on a run with a review plan. There, base the finding on a PDF or a calculation and put the URL and quote in `reason`.

## Independent review (Stage 6)

- Assign read-only cross-review to another agent only for high-risk or poorly supported items. Store results in `review/independent-*.md`.
- Datasheet evidence and calculations take precedence over model consensus.
- Instruct the reviewer to operate read-only except for the single assigned output file.
