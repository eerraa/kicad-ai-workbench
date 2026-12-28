# Changelog

**English** · [한국어](CHANGELOG.ko.md)

## 0.0.3 · 2026-12-28

**Fixed**

- Cached PDF text now preserves carriage returns and CRLF line endings. Repeated reads match the first extraction in both plain text and `-layout` mode. The first read after upgrading rebuilds the cache for the requested pages.
- When pypdf reports a missing dependency, the [optional PyMuPDF reader](README.md#reading-datasheet-pdfs) can count pages and extract plain text from PDFs that open without a password and permit copying. It reads the entire requested range and leaves its text out of the pypdf cache. Layout extraction still requires pypdf.
- `kai doctor --quick` reports the optional reader version. If the reader is missing, the extraction error includes setup instructions.

## 0.0.2 · 2026-12-26

**New**

- Check KiCad 10.0.x projects headlessly on Linux. Windows and Linux releases keep runs, archives and private files beside the launcher tree. Rerun setup after moving a release.
- Choose the [launcher for your platform](README.md#launchers-and-platform-support) and try the [bundled example](examples/two-resistor/README.md). Windows supports durable jobs, native kernels and source publication. Linux supports job inspection and direct checks.
- See saved evidence for one or more boards with `kai evidence`, check analyzer findings against exact geometry with `kai advisory`, and record the owner's decision on one finding with `kai disposition` as `retained`, `explained` or `to-measure`. `kai evidence --since` compares the strict DRC of two runs. `kai drc --strict` shows violations hidden by ignored checks. Its result on the unmodified copy is kept as a baseline for later runs.
- Measure routed length with `kai pcb path`, reference-layer coverage with `kai pcb coverage`, and declared plugs, probes, heights, power loops and exposed-pad paste with `kai pcb assembly`. `kai pcb assign` estimates pin and LED orders without changing any file, and `kai pcb assign-check` compares an edited schematic with the chosen candidate.
- Browse a board with its open findings and missing 3D models offline with `kai review gallery`, and link several boards with `kai review gallery-index`.
- Preview what a shared library change reaches with `kai impact`, start a successor run after another run's publication, and follow several runs with `kai campaign`.
- Add arcs with `kai pcb build` and in exported deltas, and check the built copy strictly in the same run with `kai pcb build --strict`. The [edit reference](skills/kicad-verify-route/references/pcb-edits.md#build-operations) now lists every build operation with an example.
- Get one JSON envelope from any command with `kai --json`. Job operations `pcb.path` and `check.final` bring the catalog to 27.
- Repair footprints that lost their schematic link with `kai pcb relink`. It previews every candidate with its evidence and writes to an edit copy only with the hash of that preview. `kai pcb sync` still refuses such parts and now names the command.
- Record the owner's decisions on many findings from one file: `kai evidence --template` prints the rows, `kai disposition --batch` previews them and `--record` writes all or none.
- Measure distances from holes to solderable copper and paste, mask webs and the share of a terminal on its pad with `kai pcb lands`, from the openings KiCad plots. List copper on no-connect nets with `kai pcb nc-copper`. Both give numbers for review and no verdict.

**Changed**

- Fixed links in extracted guides and the Windows job example. Documentation checks cover release contents, section links, translated destinations and navigation from the main entry points.
- Clarified which operations `--plan-only` blocks and which objects `kai bench-prep` removes. The commands and approval requirements are unchanged.
- Relaxed rule areas, new or changed cuts in pad lands and changed violations under an existing DRC exclusion are listed by name. Routed candidates and strict edits with such a change are refused. A non-strict manual edit needs approval of each item.
- `kai compare` marks each stored candidate result as current, historical, stale or unknown. It measures copies with other project files without ranking them and names changed settings, components and connections.
- Failed scratch builds report the conflicting items with pictures. Scope and diff results separate a pure move from other changes.
- A library, library table or drawing sheet changed in `work/` after the last `kai final` removes `VERIFIED` from new exports.
- `kai erc --strict` also raises the four checks that KiCad 10 ignores by default, such as `single_global_label`. It can report more warnings than before.
- After a KiCad update, saved check results are stale and `kai status --next` asks for them again.
- DRC, evidence and final output list custom rules with `severity ignore`. Edit checks, `kai final` and `kai status` say when critical nets were never classified.
- `kai edit --apply` refuses a copy when its last check now shows a finding that the reviewed one did not.
- `kai pcb` commands are much faster on boards with large copper fills. Validating a 28 MB geometry takes about one second instead of 22.
- `kai pcb build`, `kai pcb sync` and `kai place` round coordinates to the nanometre. Before, a value such as 257.08 mm was stored 1 nm too small.
- Checks that hash many library files use less processor time, and a strict edit check no longer repeats the DRC of an unchanged `work/`.
- `kai pcb build`, `sync`, `lock`, `kai final` and `kai source-apply` print long lists as a count with the first entries and name the file with the full list, also with `--json`.
- `kai start` and `kai status --next` say when a changed source keeps a run from publishing and name edit copies that were never applied. Next-step hints lead back to `kai final` after a repair, and a stale edit copy is kept instead of discarded.
- A straight track replaced by an arc with the same ends counts as changed copper, also on critical nets. Schematic sheets with an embedded bitmap export to PNG.
- A source publication plan can be used once, and its hash covers the approval text.
- Edit and integrity checks compare every pad by itself. Before, a changed or missing pad could stay hidden when a footprint uses its number more than once, and another pad order looked like a change. Such pads are listed with their UUID, and `kai accept` and `kai optimize` refuse a candidate whose pads cannot be told apart.
- `kai pcb sync` gives touching pads of an unused pin one net and separate pads their own. It keeps a position-file exclusion the schematic does not mention, and `new_nets` lists only nets that remaining operations use.
- Strict edit checks separate new findings from known ones that the edit touched, and say whether KiCad's measured value got worse. What blocks an edit is unchanged.
- `kai verify-source` tells an approved publication from unexpected drift in `source_state`. `kai pcb assembly` says that its model list holds exceptions only, and `--all-models` lists every fitted part.

**For existing runs**

- Saved DRC, ERC and netlist results and board facts are refreshed once. Run `kai happy` again before `kai advisory`.
- Completed schematic reviews cannot be reused with `--reuse-from` across this update.
- Saved exact patches and deltas cannot be combined with new geometry. Create them again.
- Request a new source publication plan with `--dry-run`. Earlier plan hashes are refused.
- In edit reports, pads whose number occurs more than once are listed as `number [UUID]`.

## 0.0.1 · 2026-12-16

First CLI-only release for Windows and KiCad 10.

- Review isolated project copies with schematic evidence, rendered sheets, selective reassessment and hash-bound gates.
- Compare placement and routing candidates using DRC changes, aligned overlays and Pareto rankings. Keep diagnostic trials separate from adoption.
- Automate through 25 typed job operations, durable status and cancellation. Inspect the next step and redacted call history per run.
- Install the CLI and optional English skill with [setup](README.md). The workbench no longer ships the `kai-mcp` server, SDK extras, server policy or host registration commands. Remove any old workbench server entries from the hosts where you configured them.
