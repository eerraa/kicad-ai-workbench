# Library runs

Use [run operations](runs.md) for start, storage and locking. Apply the [entry skill](../SKILL.md) approval rules to library changes.

When explicitly asked to update the source library, complete [source publication](source-apply.md) yourself. Do not leave manual replacement to the user. Updating footprints on existing boards is a separate change requiring its own instruction.

## Run and verdict

Run `kai start <library-folder|.kicad_sym|.pretty>` and edit only `work/`. `kai libcheck <run>` checks that every library loads, checks footprint and 3D model references and file formats, and lists symbols and footprints changed from the original. By default the original models are read-only and never copied. Start with `--with-3d` to edit model copies.

`kai final` requires acceptable sources (unchanged or verified by [approved publication records](source-apply.md)), successful loading of all libraries and no newly broken references for `PASS`. Report pre-existing issues for information. Library runs refuse project commands such as ERC, DRC and routing. Closing retains results under `archive/<run>/library/`.

## Resolving references in consumers

`libcheck` resolves each footprint and 3D reference independently in the library and each consumer project. It searches below the parent of `source_root` for `sym-lib-table` and `fp-lib-table` pointing to the original library. It skips links, backups, `runs`, `archive` and `.venv`. Repeat `--project <.kicad_pro|folder>` for consumers elsewhere. Explicit projects persist for subsequent `libcheck` and library `final` calls. Project tables override global ones. Resolve `${KIPRJMOD}` and project variables in each project's context.

- Resolution in all consumers passes. Resolution in only some consumers or in the library alone yields a portability warning naming affected projects.
- Only a new reference unresolved everywhere fails the reference check. An identical unresolved reference on the same item in `original/` is pre-existing. Paths that cannot be checked safely remain unchecked.
- See `references.all` in `reports/libcheck.json` and `reports/libcheck.md` for scopes and paths.

## What a change reaches

`kai impact <run> [<work-file> ...] [--project <path>]` previews a publication without a lock or a written file. It works in library runs and in project runs that copied a shared folder. The default is every work file that differs from the source. It prints one `kai.impact/1` JSON value.

- `changes` lists the files with the added, removed or changed symbols and footprints. A symbol whose parent changed is `parent_changed`.
- `projects` lists, per consumer, where changed items are used (`sch` or `pcb`) and how often. Libraries are matched by the canonical file that the project's own or the global table leads to, so nicknames may differ. Projects are searched below `consumer_search_root`: the parent of `source_root` for a library run, `allowed_root` (the Git root) for a project run. Name others with `--project`. `erc` points to the comparison below when it covers the current work files.
- `runs` lists other runs that copied a changed file. `work_relation` says whether their work copy holds the `old`, the `same` new or a `third` version. `will_refuse_after_publication` is true even for `same`: those runs then need a new start.
- `complete: false` (exit 1) means `unchecked` names something that could not be read, such as a locked run, an unsupported file, a link below the search root or a changed shared sheet (only library and model use is searched). Never read it as unaffected.

Counts are occurrences in saved files, not an electrical or mechanical assessment. The preview approves nothing.

## Comparing consumer impact

Use `kai libcheck <run> --erc [--project <path>]`. This copies each consumer's project file and hierarchical schematics under `scratch/library-impact/` within the library run, without creating project runs. For the two ERC passes it replaces only the source library path in the tables with `original/` and `work/` respectively.

`reports/library-impact.json` and `reports/library-impact.md` compare missing symbols, library symbol mismatches, footprint association problems and total ERC counts per project. Scratch retains raw ERC and execution results. Consumer projects and libraries remain read-only and project rules stay intact. A failed comparison exits 1. Ordinary ERC violation counts do not change the library verdict. This comparison cannot certify a project design and does not see pad geometry. Existing boards keep their own copy of a changed footprint, and their DRC reports `lib_footprint_mismatch` until it is updated.
