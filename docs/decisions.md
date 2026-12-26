# Tool selection and design decisions

[한국어](decisions.ko.md) · [CLI review workflow](cli-first-workbench.md) · [Installation](../README.md) · [Changelog](../CHANGELOG.md)

The first trials took place on October 10–11, 2026, on Windows 11 with KiCad 10.0.1. Later sections identify their own conditions. These measurements describe individual fixtures. They cannot predict performance on another board. See [run operations](../skills/kicad-verify-route/references/runs.md) and [PCB layout](../skills/kicad-verify-route/references/pcb-layout.md) for the current procedures and acceptance requirements.

## Why these tools

| Task | Selection | Rationale |
|---|---|---|
| Rule checks and board data | KiCad CLI and matching `pcbnew` bindings | KiCad supplies authoritative ERC, netlists and DRC with schematic parity. Its board model supports DSN export, SES import and geometry extraction. |
| Schematic review | kicad-happy v2.3.2 | The verifier checks quotations against PDF pages and quarantines unsupported findings. |
| Local PCB diagnostics | Optional kicad-tools 0.27.0 | A separate process invokes selected functions. Reports distinguish coverage from findings. |
| Routing | Optional Freerouting 2.5.0 JAR with portable Temurin JRE 25, plus the MSVC x64 grid router | Bulk routing and constrained local routing use different engines with shared acceptance checks. |
| Coordination | `kai` and the entry skill | The CLI records evidence, manages candidates and supports rollback. The skill guides interpretation and handoff. |

The [pinned tools](../tools/lock.json) and [package dependencies](../pyproject.toml) define the installation. [Installation type and host capabilities](../README.md#launchers-and-platform-support) determine which integrations are available. The host controls shell access. `kai job schema` lists the restricted operations. The job interface excludes arbitrary commands and approvals. See the [security guide](../SECURITY.md).

The default workflow leaves out optional simulation tools and distributor integrations that require API keys and transmit the BOM. On request, `kai datasheets` retrieves public documents directly from manufacturers. Freerouting's embedded servers and analytics stay disabled. A startup version query can still contact the GitHub releases API without sending design data. The portable JRE avoids a system Java installation and the serialization failures observed with the native Freerouting CLI.

### Local analysis limits

The pinned analyzer may assign 100 points to disabled placement checks or report a pass for an unknown clearance requirement. The workbench retains raw findings and reports uncertainty separately. It checks sheet instances and board layers for images exported through KiCad and rendered with CairoSVG.

A save failure may surface only as a warning. The single-net experiment runs on a private copy and verifies the reloaded output. It has no direct adoption path. Recheck writes and coverage whenever the analyzer changes. Windows process supervision and Python API restrictions cannot guarantee OS-level network isolation.

## Bulk router comparisons

Each trial used the same board and rules for both engines. KiCad CLI DRC evaluated the results.

| Board | kct route 0.22.0, C++ backend | Freerouting 2.5.0 |
|---|---|---|
| Two-layer board, 139 footprints | Could not parse a custom circular pad | Unconnected items fell from 226 to 119. No new errors after cleanup. |
| KiCad demo `pic_programmer`, 63 footprints | Could not parse a custom pad | 4.1 s, unconnected items 86 → 2, no vias, 2 DRC errors |
| KiCad demo `interf_u`, 25 footprints | No result within 1,200 s | 31.4 s, unconnected items 164 → 13, 45 vias, 5 DRC errors |

Freerouting became the default bulk router. Repeat trials with the other engine still failed on custom pads or changed protected copper. Those results concern the bulk router version tested. The optional analyzer has a different version and scope.

### Repeat comparison, October 28–29, 2026

The trial removed existing routing from a two-layer board with 152 footprints and targeted 71 nets, excluding 30 critical nets and ground. KiCad 10.0.7 evaluated one run per configuration. The figures include corrections from independent review.

| Metric | Freerouting 2.5.0 | KiCadRoutingTools, no via in pad | TraceMaker, no via in pad |
|---|---|---|---|
| Completion excluding off-board copper | 98.3% | 98.3% | 100% |
| Directions | 0°/90° only | Eight | Eight, about 70 off-grid deviations |
| Vias | 111 | 190 | 146 |
| Additional errors after enabling disabled DRC checks | 5 hole clearance errors | 67 tracks off-center on vias | 0 |
| Other defects | 7 off-board copper items, 12 nets with undersized segments | 140 short jogs | — |
| Elapsed time | 251 s | 460 s | 1,702 s, using the full 1,700 s budget |

Freerouting remained the default. Only Freerouting directly produced orthogonal routing in this trial. The DSN must specify `snap_angle ninety_degree`. Otherwise it uses 45° routing. All candidates require acceptance checks.

### Freerouting limitations

- Fanout ignored net-class exclusions and added copper to critical nets. The workbench removes excluded nets from the DSN net list and strips newly added copper on those nets during import. KiCad exports arcs as straight chords, so this adapter also excludes nets containing arcs.
- The defaults reduced edge clearance to zero. The workbench supplies the project value explicitly and disables neck-down, which produced width violations. Segments measuring 0.12–0.19 mm fell below net-class widths only in the fanout-enabled run. One paired trial cannot establish causation.
- An SES round trip displaced 88 of 152 footprints by up to 26 nm and reactivated 40 position-based DRC exclusions. Import restores the position, rotation and side of every footprint, including copies that share a UUID.
- Even with a valid DSN boundary and 150 µm edge clearance, traces and vias appeared 1.85 mm outside the outline. Acceptance checks block off-board copper. Strict checks enable disabled DRC tests on a copy to detect new violations.

### Hole clearance and timeouts, November 4, 2026

KiCad 10 exports a circular hole without copper as a per-layer keepout with diameter `drill + 2 × board hole clearance`. This calculation omits pad and footprint overrides. On a two-layer copy, eight holes with 0.7 mm local clearance had DSN diameters of 4.3878 or 3.448 mm. Required envelopes were 5.3878 or 4.448 mm. The board minimum was 0.2 mm.

The workbench gets actual positions and rotated slot envelopes from KiCad. It adds keepouts for non-plated holes and assigns conservative classes to individual plated pins. Shared pad copper retains its original dimensions. Plated holes without surrounding copper fail explicitly. Pad overrides take precedence over footprint overrides. Board minimums always apply. Net-class minimums also apply without local overrides. Existing keepouts may leave excess clearance. Conditional rules still require strict KiCad DRC.

| Disposable copy trial | Observations |
|---|---|
| Bulk routing with a 240 s process deadline | The router reported `TIMED_OUT` after 195.1 s with exit code 0. A partial SES file imported successfully. An indefinite hang was not reproduced. |
| Revised routing on 14 nets | A partial result after 191.9 s used 260 per-layer envelopes for 130 non-plated holes and classes for 95 plated pins. Integrity passed with zero hole or copper clearance errors. Opens, hole-spacing, silkscreen and courtyard issues remained. |
| `route` and `optimize` on the same nets | With a 60 s router budget and 120 s process deadline, partial SES files arrived after 75.3 and 72.5 s. Integrity passed. Strict DRC found no errors in either clearance category and no ignored checks. Optimization rolled back because opens rose from 24 to 29, width violations from 16 to 19, two angle violations appeared and dangling warnings increased. The PCB hash in `work/` matched the starting copy. |

**Upstream references**

[KiCad DSN](https://github.com/KiCad/kicad-source-mirror/blob/10.0/pcbnew/specctra_import_export/specctra_export.cpp) · [KiCad DRC](https://github.com/KiCad/kicad-source-mirror/blob/10.0/pcbnew/drc/drc_engine.cpp) · [Freerouting Structure](https://github.com/freerouting/freerouting/blob/v2.5.0/src/main/java/app/freerouting/io/specctra/parser/Structure.java) · [Component](https://github.com/freerouting/freerouting/blob/v2.5.0/src/main/java/app/freerouting/io/specctra/parser/Component.java) · [HeadlessBoardManager](https://github.com/freerouting/freerouting/blob/v2.5.0/src/main/java/app/freerouting/management/HeadlessBoardManager.java) · [ShapeSearchTree](https://github.com/freerouting/freerouting/blob/v2.5.0/src/main/java/app/freerouting/board/searchtree/ShapeSearchTree.java)

## Local grid routing, November 4, 2026

Two trials compared a grid prototype with the other routers using disposable copies and KiCad 10.0.7. The table lists completed connections and elapsed time.

| Task | Grid prototype, MSVC x64 | Freerouting 2.5.0 | kicad-tools 0.24.0 |
|---|---|---|---|
| Connect two pins without new sensitive-signal crossings, 300 s per engine | 0/2 in 6.53 s | 0/2 in 216.10 s, timed out | 0/2 in 33.64 s |
| Three known-solvable reroutes with identical pin assignments, 154 fixed parts, F.Cu only, no vias and 14 keepouts | 3/3 in 1.65 s | 1/3 in 201.9 s | 0/3 in 38.4 s, copper placed in a restricted area |

The first task could not distinguish the engines. The starting board had a power short and 240 strict errors. In the second trial the prototype added no strict DRC errors, opens or crossings. Integrity passed. The worst ground-return increase was 0 mm and minimum measured clearance was 0.510 mm. It added 32.659 mm of copper and eight bends with no vias.

The second task favored the prototype because it reproduced a previous success. The starting copy still had 41 strict errors, including a short. Neither trial tested unavoidable crossings. The evidence supports a specialized local router. It does not establish general superiority.

### Implementation choices

- **Geometry.** Directional grid A* operates within a small region. The router preserves arcs, slots and polygon holes. It checks the full swept copper against effective KiCad clearances without reducing clearance to fit the grid.
- **Candidates.** `kai route --engine grid --jobs FILE` uses the same locks, critical-net controls, comparison and acceptance checks as other routing candidates. It leaves placement and pin assignment unchanged.
- **Routing files.** `kai.route-jobs/1` binds ordered routing tasks to the board, project, rules and policy. It records resolved endpoints, permitted geometry, costs and explicit UUIDs for removals. Naming a net grants no permission to delete its copper. A task may tighten the profile policy.
- **Order.** Version 1 follows the declared order once. `kai.route-jobs/2` accepts one or two explicit permutations. Only a constrained-grid `no_path` or `no_endpoint` permits the second order. The second attempt discards earlier tentative copper.
- **Native kernel.** The MSVC x64 kernel uses `kai.pcb-native-build/2` provenance and the `kai.route-wire/2` protocol. It checks indices, limits allocations, queues and output, uses a common deadline and breaks ties deterministically. Independent path verification follows the search.

## Sensitive signals and return paths

Automatic routing must introduce no new crossings of declared sensitive groups such as USB or RF. The workbench checks projected copper in both layer directions, excluding the group and its declared reference net. A USB controller supporting both high speed and full speed is treated as high speed until full-speed-only operation is established.

For each group, layer and unrelated net, let `O` be the intersection of that net's copper with group copper projected from other layers. Include all copper types and refilled zones. With extraction tolerance `t`, require `area(O_candidate − buffer(O_work, t)) = 0`. Positive-area differences block automatic adoption. Unchanged or smaller overlaps remain visible. This test catches overlaps from vias, pads, copper graphics and zones while allowing identical geometry with new UUIDs.

Angles, counts and rail measurements are diagnostic. Angles apply only to track pairs. Ground-return checks flag disconnection or increases beyond one grid cell of model resolution. An incomplete mandatory check blocks adoption. An unavoidable crossing requires a user decision. Present supporting evidence and mitigations such as stitching vias or bridging capacitors. Record approval through the [manual edit procedure](../skills/kicad-verify-route/references/pcb-layout.md).

### Literature reviewed

| Source | Guidance used |
|---|---|
| SMSC AN17.19 rev 1.0, p. 2 | Avoid routing other signals over DP/DM without an intervening reference plane. |
| Intel High Speed USB Platform Design Guidelines r1.0, pp. 6, 8 | Keep the reference plane continuous, avoid voids and place a bridging capacitor of at most 1 µF near an unavoidable split. |
| TI SPRAAR7J, pp. 8, 14 | Put stitching vias within 200 mil of layer transitions. Cross adjacent signal layers at 90° on multilayer boards. |
| Silicon Labs AN0046 rev 1.02, p. 11 §3.3.2 | Cross an unavoidable reference-plane split at 90°. |
| Henry Ott, PCB Stack-Up Part 6 | Bridge unavoidable slots with 1–10 nF capacitors within 0.1 in on each side. |
| Microchip AN26.2 (DS00001876C), p. 9 | Stitch copper pours. |
| TI TPD4E05U06 (SLVSBO7O), p. 16 | Keep protected signal lines straight. |

The sources reviewed established no crossing count limit, angular tolerance or rail width. The PCB diagnostics cannot verify the cited 200 mil stitching distance or bridging capacitors.

## Evidence freshness and geometry checks, December 2026

- **Input manifests.** A saved DRC, ERC or netlist result counts as current only while every file it reads is unchanged: board, sheets, project, custom rules, drawing sheet and the libraries in use. A `.pretty` folder is bound as a whole because one malformed neighbor makes the entire library unavailable in KiCad 10. Paths `kai` must not open are reported as reduced coverage. The installed KiCad is an input too, identified by the SHA-256 of `kicad-cli`. After a KiCad update these results are stale and `kai status --next` asks for them again. The file is read, not started, so status stays cheap. Without `kicad-cli` no saved result counts as current.
- **Library changes after final.** A library change inside `work/` removes `VERIFIED`. A changed library outside the run is only noted, because KiCad stock updates would otherwise invalidate finished boards.
- **Named approval.** Relaxed rule areas, cut pad lands and changed violations under an existing DRC exclusion need explicit approval for each item. KiCad matches an exclusion by its items, not by the geometry it was given for, so a violation could get worse unnoticed. An outright refusal would block intended castellated and edge pads.
- **Analyzer findings.** Exact geometry can contradict a finding that relied on bounding boxes. A contradiction disputed by strict DRC remains unresolved. The pinned analyzer is not patched, and rules without a reliable geometric test stay open.
- **Strict DRC baseline.** The result on the unmodified copy is kept for comparison. It blocks nothing, because existing findings are often intended and fixing them first would widen the task. Custom rules with `severity ignore` are listed but not overridden: they are the owner's decision.
- **Decisions on findings.** A recorded decision covers one finding and the inputs it rests on. Where the scope of an analyzer rule is unknown, it rests on every work file and expires too early rather than too late. It never changes a DRC result, gate or verdict.
- **Shared sources.** A run never accepts another run's publication as its own. `kai` explains the change through the last validated record, and a successor run starts without inherited evidence.
- **Lengths.** `kai pcb path` measures track centerlines between pad positions and reports travel inside pads and vias separately. Copper areas get no length because they have no single path.
- **Pin assignment.** The estimator stops at unranked proposals. `hold` has no default because the firmware owner decides whether logical cells or GPIOs stay fixed. Reusing a routed block on another board is not implemented. It first needs a study of net, reference and layer mapping and of KiCad's own tools.

## KiCad 10 execution and copy verification

- **Process isolation.** KiCad can update user settings and caches on each invocation. The workbench redirects configuration, cache and temporary files under the data root or current run. Windows Job Objects supervise child processes, deadlines and cancellation. Linux uses a separate process group for each supervised command and kills remaining group members on exit, cancellation or timeout. This does not provide the Windows containment needed for durable jobs. For non-ASCII paths, KiCad receives ASCII aliases under `/proc` pointing to open private directories for the duration of the command.
- **Headless Python.** Reading via width without a layer can open a modal assertion. The adapter supplies a copper layer explicitly. It uses `board.Delete` to avoid wrapper ownership problems and saves boards with `aSkipSettings=True` to preserve the neighboring project file.
- **Schematic synchronization.** XML netlist export can unescape net names. `kai pcb sync` reads `kicadsexpr` for escaped names, pin attributes and hierarchy, plus `kicadxml` for parts excluded from the PCB. It loads verified footprint bytes from a staged library. Unsupported changes block synchronization. KiCad 10 writes `exclude_from_pos_files` to the netlist only when it is set, and its parity check does not compare it. Absence is therefore unknown, and the board or library footprint keeps its setting. DNP and the BOM exclusion are compared in both directions and follow the schematic.
- **Unused pins with several pads.** KiCad's parity check accepts any suffix on the name of an NC net, and its DRC does not report touching pads of one number that carry different NC nets. It reports separate pads that share a name as unconnected, and touching pads of different numbers with different names as a short. KiCad's own board update names every pad separately, also across pins that one no-connect flag puts into one netlist net. The workbench gives each connected copper land of such a net one name of its own. Names on routed copper never change: touching pads may keep several, with a warning that names the short if their numbers differ, and stacked pins may keep a shared one. Extracted pad outlines lay up to 5.32 µm inside the pad at the 5 µm tolerance, and up to 5.61 µm for custom pads with a stroked polygon, so two pads up to 12 µm apart count as possibly touching. Custom pads with a Bezier curve can exceed that. Synchronization asks for a review there unless the present nets already answer it.
- **Lost schematic links.** Synchronization matches parts by KIID_PATH and never falls back to the reference, because a renumbered part could silently take over the copper of another. `kai pcb relink` repairs footprints without a link in a separate step after a preview, and never replaces a link that is present. KiCad names a net without a label after one of its pins, so two equal parts that swapped numbers still show matching net names. On such a net the command therefore compares pins: another part must be on it on both sides, and linked parts are the fixed points where there are any. One shared pin identifies the net. Asking for all of them would reject right parts after every edit elsewhere in the schematic. A candidate is marked if another instance fits its footprint, or another footprint its instance, and only the reference tells them apart. It is not rejected, because that would exclude most resistors and capacitors. On 20,000 generated boards every wrong candidate of a renumbered board was marked. After further edits in the schematic, above all new or dropped parts, a few stay unmarked, so every candidate needs a review. A rejected footprint also names the parts it may be under an old reference, because synchronization would add those a second time. KiCad's netlist keeps only one of several multi-unit parts with the same reference, so the command reads the sheets themselves to find such duplicates. It refuses projects with several top-level sheets.
- **Footprint aliases.** `--allow-alias-fpid` changes the identifier in place only after KiCad verifies placement equivalence. Matching pad sizes and positions alone can miss drill, mask, clearance, zone and courtyard changes. In-place updates preserve pad UUIDs.
- **Routing intent.** `--connect` and `--intent` identify endpoints by `REF.PAD` and compile a checked routing file. Compile and validate each board variant separately.
- **Schematic changes.** When a sheet changes, `kai edit --check` runs ERC and compares the XML netlists of `work/` and the edit. A gate `PASS` binds the sheets and review evidence by SHA-256. Relevant changes can invalidate the gate.
- **JLCPCB export.** `kai export jlcpcb` aligns Gerber, drill and component placement origins. KiCad 10 measurements gave the bottom rotation formula `(180 - raw_rot) + bottom_offset_deg`. Review `unverified_rotations` for unmatched parts and bottom parts using built-in rules. Standard JEDEC WSON has a default rule. Manufacturer-specific packages may use different pin orientations and require explicit `--rotations` or profile `jlcpcb.rotations` rules.
