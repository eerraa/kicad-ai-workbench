# KiCad AI Workbench 0.0.1

**English** · [한국어](README.ko.md) · [CLI guide](docs/cli-first-workbench.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

`kai` is a local CLI for reviewing KiCad 10 schematics, comparing PCB layouts, and preparing manufacturing files. It runs KiCad checks on isolated copies. You can use the commands directly or give a coding agent the [English workbench skill](skills/kicad-verify-route/SKILL.md).

## Install on Windows

Use Windows 10 or 11 x64, [KiCad 10.0.x](https://www.kicad.org/), PowerShell 7 (`pwsh`), [uv](https://docs.astral.sh/uv/) 0.13.6 or later, and Git. Run these commands in PowerShell 7 in a path without `'` or `#`.

```powershell
git clone https://github.com/eerraa/kicad-ai-workbench.git
cd kicad-ai-workbench
pwsh -NoProfile -File setup.ps1
.\kai.ps1 --version
.\kai.ps1 doctor --quick
```

Keep the checkout in place. Setup installs the editable package in `.venv`, fetches the pinned `kicad-happy` analysis tools, installs CairoSVG for PNG output, and creates a [native launcher](bin/README.md). It leaves your user PATH and agent settings unchanged. For a custom KiCad installation, pass `-KiCadBin` with the path to its `bin` directory. Process supervision and source updates rely on Windows APIs.

### Try the bundled project

Follow the [two-resistor example](examples/two-resistor/README.md) to check an isolated copy, review the evidence, and inspect a local export without touching your own designs.

## Use `kai` from a project directory

To install the local PCB analysis tools, link the skill, and add the launcher to your Windows user PATH in one step, run the following from the checkout.

```powershell
pwsh -NoProfile -File setup.ps1 -WithAnalysis -GlobalSkill -AddToPath
```

Open a new terminal and run `kai --version` and `kai doctor --quick`. The skill links in `~/.agents/skills/` and `~/.claude/skills/` point to the same tracked directory. Updates to that directory take effect at both locations. Restart the agent if it caches skills.

You can also manage each integration separately from the checkout.

```powershell
.\kai.ps1 integrate status
.\kai.ps1 integrate install skill
.\kai.ps1 integrate install path
```

To undo those changes, run `.\kai.ps1 integrate uninstall skill` and `.\kai.ps1 integrate uninstall path`. By default, the commands refuse to replace or unlink another checkout’s skill.

### Optional setup switches

Combine switches as needed. Run `kai doctor` after installation. A detected dependency alone does not confirm that its operation works.

| Switch | Adds |
|---|---|
| `-WithAnalysis` | Local PCB diagnostics and single-net experiments using `kicad-tools==0.27.0` |
| `-WithFreerouting` | Experimental Freerouting 2.5.0 and portable Temurin JRE 25, both verified by SHA-256. Freerouting is optional and is the default engine for `kai route` when installed. |
| `-WithNative` | Native grid routing and geodesic kernels built with Visual Studio Build Tools for C++ x64. Use `-RequireNative` to fail setup if the build fails. |
| `-WithPyMuPDF` | Optional AGPL-3.0 PNG fallback. SVG export works without a rasterizer. |

## Review a design

`kai start <project.kicad_pro>` resumes the most recent active run for the project or creates one. Each run has a read-only `original/` and a mutable `work/`. Use the returned run path in place of `<RUN>`. A job is an individual operation submitted to the CLI using a structured request.

| Task | Command or guide |
|---|---|
| Check progress, approvals and recent activity | `kai status <RUN> --next`, `--history 10`, or `--calls` |
| List supported job operations and validate a request | `kai job schema` and `kai job validate --request request.json` |
| Review sheets and evidence | [Schematic review](skills/kicad-verify-route/references/schematic-review.md). After a complete merge, `kai review plan <RUN> --reuse-from <PLAN_ID>` identifies groups to revisit. |
| Inspect layer images and compare prepared edits | [PCB diagnostics](skills/kicad-verify-route/references/pcb-tools.md) and `kai compare <RUN> --explain --edit A --edit B` for overlays and [Pareto rankings](skills/kicad-verify-route/references/pcb-layout.md). Comparison leaves the board in `work/` unchanged. |
| See the saved evidence of one or more boards | `kai evidence <RUN>`. See the [guide](docs/cli-first-workbench.md#6-track-evidence-across-boards-and-runs) for `kai advisory`, `kai impact` and `kai campaign`. |
| Configure a project or collect evidence | [Project profiles](profiles/README.md) and [datasheet cache](datasheets/README.md) |

**Review the evidence before approving a release.** Passing ERC and DRC cannot prove functional correctness. `kai review-merge` records hashes of the reviewed inputs. A schematic gate `PASS` requires matching evidence and references to confirmed error IDs in the reason. Changes to bound inputs invalidate the approval. Without a current, hash-bound pass, PCB outputs remain an `UNVERIFIED EXPERIMENT`. See [run operations](skills/kicad-verify-route/references/runs.md) for final checks, export, and archiving.

## Protect your source files and data

Only [`kai source-apply`](skills/kicad-verify-route/references/source-apply.md) writes changes back to source. An explicit request to update specific source files already authorizes that scope. Record the request with `--approval`, review the `--dry-run` output, and use its SHA-256 with `--plan`. The command checks KiCad locks, pins directory handles, and creates backups. An agent with shell access can supply approval text. See [Security](SECURITY.md) for host controls and the limits of `--plan-only`.

Runs, archives, cached PDFs, isolated KiCad settings, and temporary files default to `%LOCALAPPDATA%\kicad-ai-workbench`. Set `KAI_DATA_ROOT` to choose another location. Check `kai doctor --quick` before switching locations, especially if an older checkout contains `runs/` or `archive/`. Keep design copies, manufacturing outputs, downloaded PDFs, `profiles/local/`, and machine-specific settings out of version control.

## License

The workbench uses the [Apache License 2.0](LICENSE). [Third-party notices](THIRD_PARTY_NOTICES.md) cover external tools and dependencies.
