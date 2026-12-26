# Grid routing and sensitive-net policy

Check [critical nets, board selection and adoption](pcb-layout.md#critical-nets-stage-10) and [native kernel availability](pcb-tools.md#native-kernels) before routing. The grid engine requires the Windows route kernel. On Linux, report that grid routing is unavailable.

Use the grid engine for bounded routing such as fine-pitch fanout or rerouting a blocked section. Supply one of these inputs inside the run under the [PCB path rules](pcb-tools.md#common-rules).

```powershell
kai route <run> --engine grid --jobs <file> [--board work|edit:<label>] [--label L]
kai route <run> --engine grid --connect START GOAL [--connect START GOAL] [--margin M] [--pitch P] [--layers F.Cu,B.Cu] [--via N] [--width W]
kai route <run> --engine grid --intent scratch/recipe.json
```

Jobs define the nets. Omit `--nets`, `--exclude`, `--angle` and `--no-fanout`. Margin, pitch, layers, via and width flags are intent options. Never combine explicit jobs with intent inputs. Optimization uses Freerouting only.

**Intent.** Use `REF.PAD` endpoints or structured pad/item endpoints in `kai.route-intent/1` JSON. The compiler resolves the selected board's pad UUIDs, net, bounding box with margin, grid, layers and rules. It writes validated `kai.route-jobs/1` to `scratch/pcb/route-intent-<id>/jobs.json` and uses normal routing and acceptance. For variants, reuse reference-based recipes without board hashes, UUIDs or coordinates. Copy the recipe to each variant's scratch directory and compile, route and assess independently in separate project runs.

**Job files.** Use KiCad coordinates in mm, x right and y down, representable in integer nm.

- `input_hashes` binds the selected board, project and rules via SHA-256 (null for absent files). `policy_sha256` binds the active run routing policy. Regenerate after any mismatch.
- Optional `sensitive` adds groups. Never replace policy groups or designate undeclared reference nets.
- Each entry in `jobs` supplies `id`, `net`, `start`, `goal`, rectangular `region` [x0, y0, x1, y1], `grid` (pitch and optional origin) and `layers` in board order. Endpoints identify an item UUID or a pad by ref and number, with optional `exit` in E, NE, N, NW, W, SW, S, SE. Optional fields include `width`, `via` (diameter, drill, first and last layers, max), `keepouts`, `costs` and `remove`. Omitting via forbids vias.
- Only list UUIDs of unlocked tracks or vias of this job's net in `remove`. Naming a net never authorizes removing unlisted copper.
- Version 1 runs once in declaration order. `kai.route-jobs/2` requires one or two explicit `orders`, e.g. `[["power","control"],["control","power"]]`. Each order must include every ID exactly once. Only `no_path` or `no_endpoint` permits a second try. Both attempts start clean from identical hashes and removal lists and share a deadline and expansion budget. Review each outcome and the selected order in the candidate.
- `via.max` limits physical vias during search. Consecutive layer changes at one point count as one via. Search considers cost and via usage, followed by independent count and geometry checks. Rebuild old native binaries for wire format and provenance version 2.

**Constraints.** Netclass widths and via dimensions are preferences. An omitted width uses the netclass. Check explicit widths against board and custom minima, maxima and connection width. Review `preferred_width_deviations` in light of current, impedance and fabrication requirements. Mark unknowns explicitly. Reevaluate old `netclass_width_violations` evidence. For multiple widths within a job, combine a local manual delta with routing from the resulting edit.

Preflight rejects stale hashes, unknown fields/nets/layers, ambiguous or wrong-net endpoints, invalid widths or vias, unsupported custom rules, grids exceeding kernel limits and weakened policies. Critical nets require `--allow-critical` with reviewed rationale. Nets with off-board pads require `--allow-offboard`.

**Results and failures.** Only a fully routed attempt writes copper. Failed attempts retain diagnostics and the initial copy with `route.ok` false. Subsequent version 1 results after a failure are provisional because missing paths cannot obstruct later jobs. Inspect resolved endpoint UUIDs and defaults in `candidates/<id>/route-jobs.json`.

- For `no_endpoint`, distinguish `no_grid_nodes` (unsampled) from `blocked_grid_nodes` (conservative obstruction). Inspect blocking UUIDs where supported. Edge, keepout and projection attribution can be incomplete. Consider finer pitch or shifted origin while retaining guards.
- `declared_net_tie` indicates that a pad belongs to `net_tie_pad_groups` and the footprint itself obstructs access. Check actual local contact and propose a manual landing delta with strict acceptance. Avoid net merging or blanket exemptions for unassigned graphics. General net-tie routing is unsupported.
- `no_path` applies only to this grid, layer set, region and constraints. Neither endpoint nor search failure proves physical impossibility or fault by an earlier job.
- For `budget_exceeded`, inspect job `reason` and `bounds`. Narrow the region or layers, coarsen pitch within constraints, or increase `--grid-effort` and, if necessary, `--timeout` for the larger shared budget.

## Routing policy

The [profile](profiles.md) key `routing` supplies `kai.route-policy/1`, empty by default. It covers `via_in_pad`, named `keepouts`, default `costs`, `sensitive` groups, optional `ground_returns` and `rails`. The policy hash includes style angle (90 means orthogonal steps only). Jobs can tighten constraints, never restore turns forbidden by a null cost. Rebuild job files and grid candidates after policy changes.

- A sensitive group specifies `id`, `nets` and `reference_nets`, e.g. a USB pair and its ground reference. A crossing is positive-area overlap between group copper projected from another layer and copper outside the group and references. Same-layer spacing follows board rules. The grid engine checks both directions including pads, tracks, arcs, vias, graphics, fills, unassigned copper and earlier jobs.
- `ground_returns` uses one [geodesic query specification](pcb-tools.md#command-details) with model, resolution, window, net, layers, transition cost and queries. Use only `"fills": "refilled"` and stay within the default five-million-cell budget. Stored candidate fills may be inherited. Compare diagnostic grid distances for regressions only. They do not measure electrical return current.
- `rails` takes a `kai pcb rails --spec` specification with refilled zones and reports rails at crossings.
- Verify registered route and geodesic kernels using [native kernel setup](pcb-tools.md#native-kernels).

**Independent checks.** For sensitive groups, ground returns or grid candidates, kai independently extracts saved and refilled work and proposed boards with KiCad. Inspect refilled comparisons in `reports/acceptance-<candidate>/route-checks.json` or `reports/edit-<label>/route-checks.json`. Incomplete checks block acceptance. Diagnose retained files in `tmp/route-checks-*`.

1. For each group, non-group/non-reference net and layer, subtract the work overlap buffered by extraction tolerance from the proposed overlap. Every positive-area remainder is new. Inspect touching item type, UUID, net and layer on both sides. Equivalent reroutes, reduced areas and movement within tolerance remain existing deviations.
2. A previously reachable return becoming unreachable or increasing by more than one grid cell is a regression.
3. Use region counts and areas, track-pair angles and optional rails as diagnostics only. Angles apply only to track pairs. Rails at newly enlarged overlaps are flagged.
4. Require current input and policy hashes in the resolved grid jobs. Every removed, modified or metadata-only change to existing copper needs an explicit removal entry. Additions must be job-net tracks or vias. Refills and resulting pad/via flash changes are incidental.

Seek crossing-free alternatives first. For unavoidable crossings, present the design decision and evidence for continuous reference planes, suitable bridging or stitching capacitors near splits and stitching vias near transitions. Avoid arbitrary limits on crossing count, angle or rail width. Follow the approved [manual edit procedure](pcb-layout.md#manual-edits).
