# Contributing to KiCad AI Workbench

**English** · [한국어](CONTRIBUTING.ko.md) · [Installation](README.md) · [Security](SECURITY.md)

## Prepare a development checkout

Use a feature branch or separate worktree in a Git checkout. Keep the installed release and global skill links unchanged. Tests, workflows and `package_release.py` live in the [source repository](https://github.com/eerraa/kicad-ai-workbench). Keep test sources outside the test data root. Use separate Windows and Linux checkouts with their own `.venv` directories, including under WSL.

- **Windows** — Follow the [installation guide](README.md#install-on-windows). Add `-WithAnalysis` for local PCB diagnostics, `-WithNative` for C11 kernels, or `-WithFreerouting` for router tests. See [Windows CI](https://github.com/eerraa/kicad-ai-workbench/blob/main/.github/workflows/ci.yml) for clean installation checks.
- **Linux** — Run `sh setup.sh --with-analysis` in the checkout. Use the supported test selection in [Linux CI](https://github.com/eerraa/kicad-ai-workbench/blob/main/.github/workflows/linux.yml). The Windows suite includes host-specific operations.

## Verify changes

Add a regression test that reproduces each bug before fixing it. Use synthetic fixtures or the [public example](examples/two-resistor/README.md). Keep ERC, DRC, acceptance checks, and the evidence requirements for `VERIFIED` intact.

While iterating, run the affected tests. Replace `test_cli.py` with the relevant filename.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -p "test_cli.py"
```

On Windows run the full suite once on the final code candidate.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests
```

For documentation-only changes, run the documentation checks below, verify the command examples and run `git diff --check`. Keep English and Korean user guides in sync. Write agent instructions, skills, and their references in English. The [development rules](docs/workbench-development.md) identify the owners of each procedure and the review requirements.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -p "test_skill_contract.py"
```

```sh
.venv/bin/python -X utf8 -m unittest discover -s tests -p 'test_skill_contract.py'
```

## Build a portable release

Use a clean Git checkout. Match the version in `pyproject.toml` and `src/kai/__init__.py` and update both changelogs. From the repository root, choose a new output file, for example `python package_release.py --output ../release.zip` (`python3` on Linux). The builder reads public files from the committed HEAD. It excludes local data, developer tests and CI files. Link to those developer resources on GitHub so the extracted guides remain usable.

Verify the ZIP comment against `git rev-parse HEAD`, record its SHA-256 and test an extracted copy using the [installation guide](README.md#launchers-and-platform-support). On Linux, `python3 tests/portable_smoke.py` exercises setup, checks and relocation with network access. Publish only the reviewed archive for the approved commit. Keep installed folders private.

## Submit a change

- Use your configured Git identity and [Conventional Commits](https://www.conventionalcommits.org/).
- Exclude private designs, personal paths and contact details, generated binaries, downloaded PDFs, and local data such as `runs/`, `archive/`, and `profiles/local/`.
- Describe the change, the checks you ran, and any failures or skips with their reasons.

Section 5 of the [Apache License 2.0](LICENSE) covers contributions intentionally submitted for inclusion. No separate contributor license agreement is required.
