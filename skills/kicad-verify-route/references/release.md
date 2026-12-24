# Verification and export

Start with `kai status <RUN> --next`. Inspect `gate.recorded` and `gate.effective` separately. Recheck `release_reasons` before preparing production output.

## Schematic gate

After [schematic review](schematic-review.md), record PASS only with explicit authority using `kai gate <run> --status PASS --reason "<decision and finding IDs>"`. Address every confirmed error by `finding_id` in the reason. Require a complete active plan when one exists and current review-merge provenance. If an existing local PDF citation remains partial, check text extraction, verify the quote and merge again.

PASS binds all schematic sheets, project ERC settings, `reports/erc-work.json`, `analysis/deep_review.json` and `reports/deep-review-summary.json` by hash. Missing or external sheets and absent evidence block PASS. Treat `LEGACY_UNBOUND` and `INVALIDATED` as unusable. When inputs or evidence change, [reassess affected groups](schematic-review.md#reassessing-groups-after-changes) before a new gate decision and final check.

For a changed `.kicad_sch`, `kai edit <run> <label> --check` automatically summarizes work and copy ERC and XML netlist differences (`schematic-diff.json`). `--strict` also blocks new ERC errors and warning increases. References to missing sheets or sheets outside `copied_dirs` block execution before any KiCad checks. Warn that applying schematic edits (`--apply`) invalidates any existing PASS gate.

`kai report <run>` generates `reports/REPORT.md`. `Tools at run creation` preserves historical versions and `Tools at report generation` shows freshly checked versions. Include both timestamps and preserve `run.json`. If a current executable is missing or inaccessible, explain the gap and continue reporting stored evidence.

For automation use `kai diff <run> --json` for schematic comparisons. JSON includes `ok` and result paths. `old` or `new` of a reconnected pin is a list where pins that share its number are on several nets. Text remains the default. `schematic_changes` in `kai final` (`kai.final/2`) does the same in `pins_changed`, retains four-element `components_changed` entries and reports `mpn`, `lcsc` and `manufacturer` changes separately in `procurement_changed`. `kai doctor` includes an overall `ok` alongside diagnostics.

## Final report

`kai final <run>` writes `PASS` or `FAIL` with reasons to `reports/final.json`. FAIL exits 1. For a project run stdout has the whole verdict but gives each list of more than 20 entries as `count` and `first` entries and `schematic_changes` as counts. Read the details from the file it names as `report`. See [PCB layout](pcb-layout.md) for rule relaxation and adoption criteria and [libraries](library.md) for library verdicts.

## Evidence view and labels

A clean `kai drc` says nothing about excluded violations, ignored checks, custom rules that ignore, cut lands or analyzer findings. `kai evidence <run> [<run> ...]` shows them side by side from saved results only. It starts no KiCad, writes nothing and needs no lock. Each source is `current`, `stale`, `not_run`, `incomplete` or `unreadable`. Only the first and `incomplete` show counts, and `refresh` names the command that renews the others. Totals over several runs (severities, item states, advisory labels, cut lands) list the runs that are not current instead of a sum. `kai report` puts the same line first.

Refresh the sources with `kai drc <run>`, `kai drc <run> --strict` (every check the project ignores raised, on a scratch copy), `kai erc <run>` with and without `--strict`, `kai facts <run>` (cut lands), and `kai happy <run>` followed by [`kai advisory <run>`](pcb-tools.md#analyzer-findings-against-geometry).

A `.kicad_dru` rule with `(severity ignore)` silences its own checks in strict DRC too, and KiCad does not say what it dropped. `ignoring_custom_rules` names these rules with their constraints in `kai drc`, `kai drc --strict`, both evidence rows and `final.json` → `drc_final`. The report and the edit summary list them as well. Tell the user when the list is not empty: the number of dropped violations is unknown. It is disclosure only and changes no verdict.

`kai evidence <run> --items` lists strict DRC and strict ERC items, cut lands and advisory findings, including overlaps only kai found, each with an `id`, `state`, `source`, `rule`, `label`, `reason`, `severity`, `objects`, `position` (mm, on the board or on `sheet`; null where unknown) and `positions` (for DRC and ERC of every item in the order of `text`, otherwise the one known place). Order: expired, unresolved, confirmed, open, labelled, and by severity in each group. `not_listed` counts what the list leaves out: contradicted findings and analyzer info entries nobody judged. Show them with `--only contradicted`, `--only info` or `--only all`. `--only` also takes a state (`open`, `expired`, `retained`, `explained`, `to-measure`) or `confirmed` or `unresolved`, and can be repeated.

When the user has decided on an item, record it with `kai disposition <run> <id> --as <category> --reason "<decision>" --author "<who decided>"`. Never label a finding on your own judgement.

- `retained`: a real condition the owner keeps, such as the cutouts of alternate switch options.
- `explained`: the context shows that it is no problem.
- `to-measure`: undecided until it is measured. The item still counts as open.

For decisions on many items use one file, a `kai.disposition-batch/1` document with a row for each item.

1. `kai evidence <run> --template` prints it for every item of `--items` without a current label. `--only` selects others. Save the output inside the run, for example under `scratch/`. Each row has `run`, `id`, `evidence_sha256` (the hash of what the item is and rests on, also in `--items`), `text` and `detail` (measured value and the place of every item). Rows can still read the same when KiCad reports one violation several times or an analyzer finding has no place. Only the `id` tells those apart. Non-ASCII text is escaped so that a PowerShell pipeline keeps it. Stderr names every source that is not current or is incomplete, because its items may be missing, and says when the recorded decisions cannot be read: every item then counts as undecided.
2. Fill in `category`, `author` and `reason` from the user's decision on that item. Delete rows without a decision. Never derive decisions from a rule name.
3. `kai disposition <run> --batch <file>` checks every row and shows what would be recorded. It writes nothing. A relative path is looked up in the current directory, then in the run. A bad row refuses the whole file: exit 2, with every bad row and its reason in `errors`. When another decision is already recorded, also an expired one, the refusal shows it, and the row needs its hash as `replaces`.
4. `kai disposition <run> --batch <file> --record <batch_sha256>` with the hash from the preview records all rows in one write and gives a receipt for each: `new`, `replaced` or `already recorded`, with `entry_sha256`.

The same command can be repeated. After success it changes nothing. After an interruption it completes the record. If the evidence of an item changed in between, the batch is refused and names the rows.

The entry in `review/dispositions.json` covers that one finding and expires when any input it rests on changes: the item is shown again as `expired` with `changed_inputs`, and only a new decision labels it. Do not edit the file by hand. Labels change no DRC result, gate, final verdict or `release_status`.

- A strict DRC item, a cut land or a judged advisory finding rests on its objects, its measured values and the rules.
- A strict ERC item rests on every sheet. Checks of the drawn item itself (single global label, off-grid end, four-way junction, footprint and symbol library checks) rest on the sheet file that holds it.
- An advisory finding kai does not judge keeps its `id` when its values change. It rests on the board, or on the sheets for a schematic finding. `PM-002` rests on its part and the outline, `CC-002` on its net, `TV-001` on both part and net. Cross-analysis findings and an unknown analyzer version rest on every work file.
- Every label rests on the [`assembly_layout`](profiles.md) of the run profile. Declare it when findings depend on which option is fitted. Another name expires all labels.

`kai evidence <run> --since <run>` compares the saved strict DRC of two runs of the same board: `new` and `gone` findings by check and items, open connections only as counts. Exit 1 with `state: not_compared` means that one of the results is not current or not complete. To compare two report files use [`kai pcb drc-diff`](pcb-tools.md#commands).

## Manufacturing outputs

When requested use `kai export <run> <gerbers|pos|bom|sch-pdf|pcb-pdf|step|jlcpcb>`. `exports/<label>/manifest.json` records output and underlying work file hashes, gate, final verdict and `release_status`. `VERIFIED` requires a valid hash-bound gate PASS, latest final PASS, unchanged work hashes, no invalidating events since final (including gate, profile or rollback changes) and success at every export stage. Rerun final after invalidating events even when file hashes match. A symbol, footprint, library table or drawing sheet of `work/` that changed since the latest final also removes `VERIFIED`. A changed library outside the run (KiCad's own or a shared one) is only listed in `release_notes`; report it. Never deliver `UNVERIFIED EXPERIMENT` output for production. Gerbers and PCB PDFs refill zones. Drills and position files use the Gerber origin.

For `jlcpcb` check the following.

- The export includes a ZIP of required fabrication Gerbers and drills, JLCPCB BOM CSV and SMT-only CPL CSV. Gerbers, drills and CPL share the board's `useauxorigin` setting.
- Exclusions combine schematic and board `dnp`, `exclude_from_bom`, `exclude_from_pos_files`, `exclude_from_board` and `board_only` flags. `manifest.jlcpcb` records exclusions, BOM/CPL mismatches and missing LCSC codes by SMT/THT. Use `--smd-only-bom` to restrict the default BOM to components in the SMT CPL.
- Rotation and center corrections take precedence in order of `--rotations`, profile `jlcpcb.rotations` and built-in table. Manufacturer-prefixed packages do not automatically match. `unverified_rotations` includes unmatched parts and bottom-side parts using only built-in defaults. `unverified_positions` includes SMT parts without explicit XY offsets whose copper pad bounding-box center differs from the footprint origin by more than `0.5 mm` or whose copper bounds are empty. These trigger stderr warnings and force `UNVERIFIED EXPERIMENT`. Inspect them in the JLCPCB 3D viewer or set corrections with `--rotations`. Changing `jlcpcb.rotations` in the profile instead invalidates the final and a planned review with its gate.

## User report

Include ERC, deep review evidence and status, schematic and placement changes in copies, remaining risks and `UNVERIFIABLE` items, gate, routing comparisons, adopted or reverted optimizations, final ERC/DRC and final verdict, and items needing user inspection. Distinguish manufacturing paths and `release_status`, [source publication records](source-apply.md) and archive location as applicable. Never claim unverified designs are verified.
