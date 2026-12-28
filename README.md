# KiCad AI Workbench

**English** · [한국어](README.ko.md) · [CLI guide](docs/cli-first-workbench.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

`kai` is a local CLI for reviewing KiCad 10 schematics, comparing PCB layouts, and preparing manufacturing files. It runs KiCad checks on isolated copies. You can use the commands directly or give a coding agent the [English workbench skill](skills/kicad-verify-route/SKILL.md).

## Launchers and platform support

Download the `-portable.zip` asset from [GitHub Releases](https://github.com/eerraa/kicad-ai-workbench/releases). Use a separate Git checkout for [development](CONTRIBUTING.md). In the guides, `kai` means the launcher for the intended installation.

| From the workbench root | Windows portable | Windows Git checkout | Linux |
|---|---|---|---|
| Check the installed version | `.\kai.ps1 --version` | `.\kai.ps1 --version` | `./bin/kai --version` |
| Install or update | `pwsh -NoProfile -File setup.ps1` | `pwsh -NoProfile -File setup.ps1` | `sh setup.sh` |
| Skill links | Junctions | Junctions | Symbolic links |
| Workbench-managed user PATH | No | Optional | No |
| Job schema and request validation | Yes | Yes | Yes |
| Durable jobs, native kernels, source updates including dry runs | Yes | Yes | No |

Check `kai doctor --quick` for `install`, `data_root`, `skill.matches_cli` and host capabilities. Run `kai doctor` to check KiCad and, on Windows, native kernel registration. Linux lists its tested commands under `linux_baseline_commands`. For a first check, follow the [two-resistor example](examples/two-resistor/README.md).

## Portable releases on Linux and Windows

Extract the ZIP into a writable private directory. Keep the whole directory together. Each release uses its own `runs/<run-id>/`, `archive/` and `.kai-state/` (private caches, settings for child tools and temporary files). Run-specific temporary files stay in the run. The launcher ignores storage overrides including `KAI_DATA_ROOT` and old `data_root` settings. Unsafe paths or insufficient permissions stop the command. Check the absolute paths with `doctor --quick`.

On **Windows**, use the [Windows prerequisites](#install-on-windows) and run setup in the extracted folder. Use `.\kai.ps1` directly. If another checkout is on PATH, calling `kai` by name can select it instead.

On **Linux**, install Python 3, Git, uv 0.13.6 or newer, Cairo, and KiCad 10.0.x with matching system Python bindings. On Debian 13 with the official signed trixie-backports repository enabled, an administrator can install `kicad` from that suite with `apt install -t trixie-backports kicad`. Check the candidate version first. No desktop session is required for the checks.

```sh
kicad-cli version
/usr/bin/python3 -c 'import pcbnew; print(pcbnew.Version())'
sh setup.sh
./bin/kai doctor --quick
./bin/kai doctor
```

Use `--kicad-bin DIR` and `--kicad-python FILE` for custom paths, or set `KAI_KICAD_BIN` and `KAI_KICAD_PYTHON`. Keep pcbnew outside the workbench venv. Optional flags are `--with-analysis` for local PCB analysis and `--with-pymupdf` for the AGPL fallback for PNG rendering and PDF text extraction. Setup needs network access for pinned public inputs.

**Moving or upgrading.** Stop active commands and back up the entire private directory. Copy the contents of the new ZIP’s top-level folder into the existing root, including `.kai-portable`. Keep extra files, especially `runs/`, `archive/`, `.kai-state/` and private profiles. Rerun setup at the destination with the desired options. Keep Windows and Linux environments in separate directories, including under WSL. Setup rebuilds a moved virtual environment. No old runs are imported, moved or deleted. Keep old installations for their existing runs. Recheck paths, skill links and evidence after a move. Do not share an installed directory or logs.

## Install on Windows

Use Windows 10 or 11 x64, [KiCad 10.0.x](https://www.kicad.org/), PowerShell 7 (`pwsh`), [uv](https://docs.astral.sh/uv/) 0.13.6 or later, and Git. Choose a path without `'` or `#`. For a Git checkout, run these commands in PowerShell 7.

```powershell
git clone https://github.com/eerraa/kicad-ai-workbench.git
cd kicad-ai-workbench
pwsh -NoProfile -File setup.ps1
.\kai.ps1 --version
.\kai.ps1 doctor --quick
```

Keep the checkout in place. Setup installs the editable package in `.venv`, fetches the pinned `kicad-happy` analysis tools, installs CairoSVG for PNG output, and creates a [native launcher](bin/README.md). It leaves your user PATH and agent settings unchanged. For a custom KiCad installation, pass `-KiCadBin` with the path to its `bin` directory. Process supervision and source updates rely on Windows APIs.

## Manage host integration

From the installation you want to use, `kai integrate status` shows the launcher and skill destinations. With authorization, run `kai integrate install skill` to link `~/.agents/skills/` and `~/.claude/skills/` to its skill directory. Both hosts see updates to that directory. Restart an agent if it caches skills. Use `kai integrate uninstall skill` to remove the links. By default these commands refuse to replace or unlink another installation’s skill.

### Windows Git checkout only

To install the local PCB analysis tools, link the skill, and add the launcher to your Windows user PATH in one step, run the following from the checkout.

```powershell
pwsh -NoProfile -File setup.ps1 -WithAnalysis -GlobalSkill -AddToPath
```

For PATH alone, follow the [Windows launcher guide](bin/README.md). Open a new terminal and check `kai --version` and `kai doctor --quick`.

## Optional Windows setup switches

Combine switches as needed. Run `kai doctor` after installation. A detected dependency alone does not confirm that its operation works.

| Switch | Adds |
|---|---|
| `-WithAnalysis` | Local PCB diagnostics and single-net experiments using `kicad-tools==0.27.0` |
| `-WithFreerouting` | Experimental Freerouting 2.5.0 and portable Temurin JRE 25, both verified by SHA-256. Freerouting is optional and is the default engine for `kai route` when installed. |
| `-WithNative` | Native grid routing and geodesic kernels built with Visual Studio Build Tools for C++ x64. Use `-RequireNative` to fail setup if the build fails. |
| `-WithPyMuPDF` | Optional AGPL-3.0 fallback for PNG rendering and PDF text extraction. SVG export works without a rasterizer. |

## Reading datasheet PDFs

`kai pdftotext` uses pypdf. If pypdf reports a missing dependency, the optional PyMuPDF reader can extract plain text and count pages for PDFs that open without a password and permit copying. It skips the pypdf cache and does not support `-layout`. Use `kai doctor --quick` to check `capabilities.pdf_text_fallback.installed_version`. Test the file with `kai pdftotext -f 1 -l 1 part.pdf -` to confirm extraction.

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

**Review the evidence before approving a release.** Passing ERC and DRC cannot prove functional correctness. `kai review-merge` records hashes of the reviewed inputs. A schematic gate `PASS` requires matching evidence and references to confirmed error IDs in the reason. Changes to bound inputs invalidate the approval. Without a current, hash-bound pass, PCB outputs remain an `UNVERIFIED EXPERIMENT`. See [verification and export](skills/kicad-verify-route/references/release.md) and [archiving](skills/kicad-verify-route/references/runs.md#closing-and-retention).

## Protect your source files and data

Only [`kai source-apply`](skills/kicad-verify-route/references/source-apply.md) on Windows writes changes back to source. An explicit request to update specific source files already authorizes that scope. Record the request with `--approval`, review the `--dry-run` output, and use its SHA-256 with `--plan`. The command checks KiCad locks, pins directory handles, and creates backups. An agent with shell access can supply approval text. See [Security](SECURITY.md) for host controls and the limits of `--plan-only`.

Keep design copies, exports, downloaded PDFs, `profiles/local/`, settings and runtime data out of Git. Only development checkouts can use `KAI_DATA_ROOT` for test isolation.

## License

The workbench uses the [Apache License 2.0](LICENSE). [Third-party notices](THIRD_PARTY_NOTICES.md) cover external tools and dependencies.
