# Contributing to KiCad AI Workbench

**English** · [한국어](CONTRIBUTING.ko.md) · [Installation](README.md) · [Security](SECURITY.md)

## Prepare a development checkout

Use a feature branch or separate worktree. Follow the [Windows installation guide](README.md) in your development checkout, leaving the installed checkout and global skill links unchanged. Add `-WithAnalysis` for local PCB diagnostics, `-WithNative` for C11 kernels, or `-WithFreerouting` for router tests. See [Windows CI](.github/workflows/ci.yml) for clean installation checks.

On Linux run `sh setup.sh --with-analysis` in the checkout. Use `.venv/bin/python -X utf8 -m unittest discover -s tests -v`. Keep test sources outside the test data root. See [Linux CI](.github/workflows/linux.yml). Build a fresh ZIP from committed HEAD with `python3 package_release.py --output release.zip` using a new output path outside the checkout.

## Verify changes

Add a regression test that reproduces each bug before fixing it. Use synthetic fixtures or the [public example](examples/two-resistor/README.md). Keep ERC, DRC, acceptance checks, and the evidence requirements for `VERIFIED` intact.

While iterating, run the affected tests. Replace `test_cli.py` with the relevant filename.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -p "test_cli.py"
```

Run the full suite once on the final code candidate.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests
```

For documentation-only changes, check links, paths, and command examples and run `git diff --check`. Keep English and Korean user guides in sync. Write agent instructions, skills, and their references in English. See the [development rules](docs/workbench-development.md) for file ownership and verification details.

## Submit a change

- Use your configured Git identity and [Conventional Commits](https://www.conventionalcommits.org/).
- Exclude private designs, personal paths and contact details, generated binaries, downloaded PDFs, and local data such as `runs/`, `archive/`, and `profiles/local/`.
- Describe the change, the checks you ran, and any failures or skips with their reasons.

Section 5 of the [Apache License 2.0](LICENSE) covers contributions intentionally submitted for inclusion. No separate contributor license agreement is required.
