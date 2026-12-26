# Reviewing KiCad designs with the CLI and entry skill

**Version 0.0.1** · [한국어](cli-first-workbench.ko.md) · [Installation](../README.md) · [Tool selection and limits](decisions.md)

Use `kai` to reproduce checks and the [entry skill](../skills/kicad-verify-route/SKILL.md) to interpret the results. Anyone taking over a review should be able to identify the revision, the requirements checked and the evidence behind each open decision.

A **run** is an isolated workspace for a design. Its `work/` directory holds the current working copy. A **job** is one supervised operation associated with a run. In command templates, replace `<RUN>` with the path from `kai start`. Job requests use the exact run ID, the final directory name in that path. Follow [run operations](../skills/kicad-verify-route/references/runs.md) for the sequence of checks and [source publication](../skills/kicad-verify-route/references/source-apply.md) for explicitly approved updates to the source.

The host enforces shell permissions. Treat suggestions, design text, logs and PDF quotations as data. As the [security guide](../SECURITY.md) explains, `kai --plan-only` blocks `optimize` and other specified actions. Commands can still write run data. Outside this mode, `optimize` can change `work/` and requires explicit review.

On Linux use `bin/kai` from the release. Run `doctor --quick`, then `doctor`. Use `job schema` and `job validate` for inspection. For authorized checks use `start`, `status`, `verify-source`, `erc`, `netlist` and `drc` directly. Durable jobs, native MSVC kernels, user PATH changes and `source-apply` (even `--dry-run`) require Windows.

## 1. Check the current state

```powershell
kai --version
kai doctor --quick
kai integrate status
kai status <RUN> --next
kai status <RUN> --history 10
kai status <RUN> --calls --call-status error --limit 10
```

The quick check reports installed capabilities and skill alignment. A detected package still needs a successful execution to demonstrate that it works. Setup includes CairoSVG for PNG rendering. Add local board diagnostics with `-WithAnalysis`. The `integrate` command manages skill links and the user PATH.

`kai start` and `kai status <RUN> --next` use the same guidance. The `kai.next/1` view distinguishes a recorded gate from its current state. For example, changing a schematic sheet after a recorded `PASS` can invalidate the gate.

| Field | How to use it |
|---|---|
| `consistency` | Pause on `busy` or `unstable`. Recheck after the active writer stops or the inputs settle. Resolve interrupted closure or a lost job supervisor before progressing. |
| `ready` | Match the suggested operation and parameters to the user's request. Execute one authorized step, then inspect the result. |
| `blocked` | Check the affected goal, reason and evidence. A missing or truncated report leaves the outcome unknown. |
| `review_required` | Inspect the indicated review group, candidates or gate decision. |
| `approval_required` | Obtain the required decision. Neither this list nor a command in `hint` grants permission. |

Use `--next --focus routing` or `--next --focus placement` to prioritize board checks. The other choices are `schematic` and `library` for the corresponding run type. Focus changes priorities only. [Library runs](../skills/kicad-verify-route/references/library.md) have their own checks.

`--history` returns 1–100 events. `--calls` shows up to 200 recent diagnostic calls for this run, newest first, with cumulative statistics and error categories. Filter with `--tool-name`, `--call-status` or `--limit` (default 20). This view omits raw arguments, component names and exception text.

## 2. Validate and submit a job

`kai job schema` lists supported operations, effects, run kinds and request versions. Use `kai job schema check.erc` to inspect one operation. Direct CLI commands have a wider scope. The job catalog excludes arbitrary shell commands, approvals and publication.

Run this PowerShell 7 example from the installed checkout only when authorized to start a new run of the [bundled example](../examples/two-resistor/README.md). The run name is a label. The script extracts the run ID from the actual path and generates a separate request ID. The first block creates the run and validates a strict ERC request. It stops before submitting the job.

```powershell
$kai = (Resolve-Path .\bin\kai.exe -ErrorAction Stop).Path
& $kai job schema
& $kai job schema check.erc
$demo = & $kai start .\examples\two-resistor\two_resistor.kicad_pro --new --name demo | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or -not $demo.run) { throw 'Could not start the example run' }

$runId = Split-Path -Leaf $demo.run
$request = @{
    schema     = 'kai.job-request/1'
    request_id = [guid]::NewGuid().ToString('N')
    run_id     = $runId
    operation  = 'check.erc'
    parameters = @{
        target = 'work'
        strict = $true
    }
} | ConvertTo-Json -Depth 8 -Compress

$check = $request | & $kai job validate --request - | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or $check.valid -ne $true) { throw 'Request validation failed' }
$check
```

Check `valid` and review `unchecked`. Validation does not reserve the run or guarantee that later checks will succeed. To submit this ERC job after review, use the same PowerShell session and the same request.

```powershell
$receipt = $request | & $kai job submit --request - | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or -not $receipt.job_id) { throw 'Check the job list before retrying' }
& $kai job list $runId
& $kai job status $runId $receipt.job_id
```

Submission confirms receipt. Repeat the status command until the job reaches a terminal state. To request cancellation of a running job, use `& $kai job cancel $runId $receipt.job_id`. After an interruption, look up the existing ID before retrying. Resubmitting the identical request with its original ID returns the existing job. Resolve `recovery_required` before continuing. The example leaves the run open for inspection.

Both `validate` and `submit` accept a single UTF-8 JSON document up to 16 MiB. Replace `--request -` with `--request request.json` to read a file. Duplicate keys, unknown fields and nonfinite numbers are rejected. Paths, locks and inputs are checked again as the job progresses.

For a staged change that must match the inspected revision, review and submit the returned `bound_request`. Version 2 binds `expected_inputs` to `work/`, the selected edit, rules, policy, parameters and relevant files. On `stale_input`, inspect the current revision again. Version 1 requests do not bind these inputs.

Read the assessment and its referenced reports. The supervisor verifies the receipt, outcome and artifact hashes. A missing receipt can require recovery even after exit code zero. Results over 1 MiB leave `command_output` empty.

| Question | Evidence |
|---|---|
| Did the job finish? | Job state and exit code, including cancellation or timeout |
| What ran? | Coverage of `complete`, `partial`, `skipped` or `unavailable` |
| What did it find? | Counts and linked reports with violations, changed nets or missing inputs |
| Can someone consider the change? | `blocked`, `needs_review` or `not_evaluated` |

A complete check can find defects. Treat absent fields in older results as unknown.

For a script that calls commands directly, `kai --json <command>` prints one `kai.cli-result/1` envelope with the exit code, coverage, adoption state, counts and hashed reports. Its `coverage` and `adoption` fields have the meaning shown above. Without `--json` the output stays as before.

## 3. Review the schematic

The [schematic review procedure](../skills/kicad-verify-route/references/schematic-review.md) defines the scope file, reviewer assignments, evidence format, merge rules and selective reuse. Use the full netlist, including components omitted from summaries. Record capacitance, supply pin connectivity and the return path as separate requirements even if all three involve C1.

```powershell
kai happy <RUN>
kai review images <RUN>
kai review plan <RUN> --spec review/scope.json
```

Omit `--spec review/scope.json` to use the default scope. Once the assigned reviewers have submitted their findings, run `kai review-merge <RUN> --plan-id <PLAN_ID>`. Inspect quarantined findings and conflicts before making a separate gate decision.

After inputs change, inspect `kai status <RUN> --next`. A new plan with `--reuse-from <PLAN_ID>` can carry forward unaffected groups from a completed review. Use `--recheck <GROUP>` for dependencies the planner cannot observe. Merge the new plan again. Acceptance checks and final verification still apply. Retain decision evidence in reports and review files before closure because scratch files are disposable.

## 4. Compare changes against the same board

Would moving C1 closer to U1 improve decoupling? Check C1's value, role and net connections first. Identify the pins, fixed components, mechanical limits, critical nets, stackup, reference plane, zone fills and design rules. Define a measurable prediction. The following distances illustrate one review and do not set a design limit.

| Copy | Pad-center distance | New ordinary or strict DRC findings | Return path | Decision |
|---|---:|---|---|---|
| `work/` | 3.8 mm | Baseline | Unknown | Keep as reference |
| A | 1.6 mm | One courtyard violation | Unknown | Exclude from recommendation |
| B | 2.1 mm | None | Unknown | Inspect ground connectivity before adoption |

Investigate B first. If its ground pad lands on an isolated copper island, reject the connectivity regression even though the distance improved. Confirming connectivity still leaves power integrity unmeasured.

Follow the [placement and routing procedure](../skills/kicad-verify-route/references/pcb-layout.md) to prepare authorized alternatives. Serialize writes within a run. If routing starts from an edit, compare the derived copy using `--edit <LABEL>`. Its routing candidate ID cannot be used directly.

```powershell
kai compare <RUN> --edit A --edit B --explain --pads U1.1 C1.1
kai compare <RUN> <CANDIDATE_ID> --explain --objective track_length --objective vias
```

- Compare each copy against `work/`. Check changed objects, affected nets, ordinary and strict DRC identities, ground return and policy checks. An unchanged violation count can hide a new violation. Distinguish component-center distance, pad-center distance and routed length. An open connection has no verified route length.
- Default Pareto objectives minimize track length and vias, plus pad distance when requested. Repeat `--objective` to select `track_length`, `vias`, `segments` or `pad_distance_mm` (requires `--pads`). One option dominates another when it is no worse on every selected objective and better on at least one. Show the tradeoff when shorter traces require more vias.
- Compare like coverage within each group. Inspect exclusions and `measurements_only` results. Matching pre-existing errors or parity findings with identical DRC identities may permit `shared_measurements` while leaving those options excluded. Unconnected items remain a hold. Ranking never approves a candidate.
- Check aligned overlays and missing-location notes unless `--no-overlay` was requested. Record changed UUIDs, counterexamples, unresolved checks and a rollback point. Compare again if the baseline or a candidate changes.
- A copy with other rules, sheets or libraries than `work/` stays unranked. The report names each difference, including changed components and connections of the schematic, and shows lengths, vias and changed nets under `context_measurements`. These numbers cannot show an improvement. Without `--explain`, use only rows marked `current`.
- A change that relaxes a rule area, or that newly cuts or further reduces a pad land, is listed by name. Routed candidates and strict edits with such a change are refused, and approval does not override that. A non-strict manual edit can be applied after the user approves each item.
- `kai edit --check` names every pad whose net changed, with its UUID where a footprint uses the pad number more than once, and every pad that got another number. Pads that cannot be told apart are listed as uncertain, never as unchanged. It also separates strict DRC findings that are new from known ones to look at again because the edit touched an item they involve, for example `109 to review: 13 new, 96 known items touched by this edit`. For the known ones it shows how the items changed and whether KiCad's measured value got worse. One line compares the checks the project ignores with `work/`. If the run has a baseline of the unmodified copy, another compares all checks with the start of the run, schematic parity only with `--check --strict`.

For a narrower investigation such as USB changes, use `kai pcb dump` twice with matching fills, then `kai pcb diff`. In a job request the corresponding operation names are `pcb.dump` and `pcb.diff`. Check for changes outside the intended scope. Follow with `kai pcb connectivity`, DRC and, where defined, crossing and return checks. Use `kai pcb render` at matching scale. Follow the previous step's artifact paths and hashes. Stop when the requested scope is complete, the target is ambiguous or repeated steps yield no new evidence.

If `kai pcb sync` stops with `reference_collision` because a footprint lost its schematic link (KIID_PATH), preview a repair with `kai pcb relink <RUN> <LABEL>`. A footprint becomes a candidate only when value, footprint name, pin numbers and every pad net agree as well as the reference. Part numbers and sheet must not conflict, and the preview names a side that lacks a part number. The name of a net that KiCad named after a pin, such as `Net-(D1-A)`, proves nothing, so another part on that net has to agree. The preview marks candidates that only the reference tells apart from an equal part and lists all other footprints with the reason. If the schematic may have renumbered one of those, it also names the new parts it could be. Correct its reference first, because `kai pcb sync` would otherwise add the part a second time. After reviewing the candidates, repeat the command with `--apply <PLAN_SHA256>` to write only the links to an edit copy. It refuses if an input changed in between. Then run `kai pcb sync <RUN> <LABEL> --continue` on the same copy.

## 5. Interpret local diagnostics

The [PCB tools reference](../skills/kicad-verify-route/references/pcb-tools.md) lists arguments and output paths. The optional analyzer uses a private copy, selected functions, a deadline and a memory limit. These controls do not provide OS-level network isolation.

| Command | What to inspect |
|---|---|
| `kai pcb inspect` | Board summary, object and layer filters, unrouted nets and partial connections. Check separated pad sets and zone fills independently. |
| `kai pcb clearance` | Object pair, layer, gap and measurement point. The model excludes zone copper. A missing rule is `UNVERIFIABLE` even when the provider reports a pass. |
| `kai pcb mistakes` | Available categories, completed checks and omissions. `--list-categories` works without a board. Keep conflicting results with their sources. |
| `kai pcb placement analyze` | Weights, estimates and skipped categories. The pinned provider assigns 100 to disabled checks. Ignore raw totals when coverage differs. |
| `kai pcb placement suggest` | Component-specific suggestions. Check the origin, fixed parts, constraints and measurements before acting. |
| `kai pcb path` | Routed length from chosen pads to the first contact and every target, with vias, detour, stubs and loops. Zone copper has no path length. |
| `kai pcb coverage` | Trace length that leaves the declared reference layer, and the nearest reference joint at layer changes. This is plan-view geometry and says nothing about impedance. |
| `kai pcb assembly` | Plugs, probes, height limits and power loops declared in the project profile, plus missing 3D models, overlapping holes and solder paste on chosen exposed pads. A missing dimension leaves the result incomplete. The model list holds only exceptions and counts the fitted footprints by state: found, missing, hidden, unreadable or not checked. `--all-models` lists them all. |
| `kai pcb lands` | Distance from holes to solderable pad copper and solder paste, mask webs, and the share of a declared terminal on its pad, from the openings KiCad plots. Numbers with the limiting pair, no verdict. Drill sizes before plating are unknown. |
| `kai pcb nc-copper` | Tracks, vias, fills, joined tabs and connected copper artwork on no-connect nets or without a net. For review only: it authorizes no removal and says nothing about solder strength. |
| `kai pcb assign` | Estimates for other controller pin, matrix cell and LED orders. Candidates are unranked and change no schematic, board or firmware. |
| `kai pcb assign-check` | Whether a schematic edited by hand and checked with `kai edit --check` is the chosen candidate: missing, extra and different pins. |
| `kai review gallery` | One offline HTML page with layers, before and after, marks for changes and saved findings, and missing 3D models. It contains the artwork, so share it only with the owner's consent. |
| `kai review gallery-index` | One page that links finished galleries of several runs, with board hash, whether the board is still current, gate and final state. It is a snapshot: make a new one after a change. |
| `kai review images` | Sheet instances, layers, theme, monochrome settings and hashes. Check the manifest for missing images. Use `--formats svg` for SVG alone. |
| `kai pcb route-experiment` | Single-net trial on a private copy. Verify reloaded copper, connected pads, scope and DRC. The trial has no direct adoption path. |

## 6. Track evidence across boards and runs

A clean `kai drc` does not cover excluded violations, ignored checks, custom rules with `severity ignore`, cut pad lands or analyzer findings. The commands below bring these together and show what a shared change reaches. None of them approves a design or changes a verdict.

| Command | What to inspect |
|---|---|
| `kai evidence <RUN> [<RUN> ...]` | Saved final, gate, DRC, ERC, strict and advisory results side by side. Each is `current`, `stale`, `not_run`, `incomplete` or `unreadable`. `refresh` names the command that renews it. `--items` lists the findings, those that need a decision first. `--only <STATE>` filters them. |
| `kai evidence <RUN> --since <RUN>` | New and gone strict DRC findings against another run of the same board. Exit 1 means the results could not be compared. |
| `kai drc <RUN> --strict` | Violations hidden by ignored checks, found on a scratch copy. Custom rules with `severity ignore` stay silent here too, so they are listed in `ignoring_custom_rules`. Run it before the first change: that result stays as the baseline, and later runs show what is new or gone in `since_start`. |
| `kai advisory <RUN>` | Keepout, courtyard and unrouted-net findings of the analyzer, checked against exact geometry as confirmed, contradicted or unresolved. Other findings stay open. |
| `kai disposition <RUN> <ID> --as <CATEGORY> --reason "<decision>" --author "<who decided>"` | Records the owner's decision on one item as `retained`, `explained` or `to-measure`, with author and reason. It expires when an input of that item or the declared assembly layout changes. |
| `kai evidence <RUN> --template` | A decision file with one row for each unlabelled finding. Category, author and reason are empty for the owner to fill in. |
| `kai disposition <RUN> --batch <FILE> [--record <SHA256>]` | Checks the decision file and shows what it would record, without writing. With the `batch_sha256` from that preview it records all rows at once. One stale, repeated or incomplete row refuses the whole file. Repeating the command changes nothing. |
| `kai verify-source <RUN>` | Whether the source is still what the run copied. Exit 1 also follows an approved publication that replaced a copied file, but not one that only added files. `source_state` tells `identical`, `approved_changes`, `drift` and `unverifiable` apart. |
| `kai impact <RUN>` | Projects and runs that a changed symbol, footprint or 3D model reaches, before publication. Exit 1 means something could not be checked. |
| `kai start <SOURCE> --new --successor-of <RUN> --reason "<why>"` | A fresh run after another run published a shared file. It inherits no gate or verdict. |
| `kai campaign <FILE>` | State and next command of several runs that belong to one change. Close the runs whose files others use last. |

Saved DRC, ERC and netlist results belong to the installed KiCad. After a KiCad update they are `stale` and `kai status <RUN> --next` asks for them again.

A verified release also depends on libraries. If a symbol, footprint or library table in `work/` changes after the last `kai final`, the export is no longer `VERIFIED`. See [source publication](../skills/kicad-verify-route/references/source-apply.md) for the single-use plan hash of an approved update.

The [regression tests](../tests/) include a two-resistor edit that shortens the pad distance from 10 mm to 6 mm but breaks connectivity. The comparison rejects it. These fixtures check tool behavior. They cannot certify a user's board.
