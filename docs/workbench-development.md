# Workbench development rules

Use this guide for software, tests and documentation. [AGENTS.md](../AGENTS.md) owns scope, permissions, Git branches, worktrees, commits and integration. Follow the same policy in every coding tool. [Design runs](../skills/kicad-verify-route/references/runs.md) are separate work.

## Source and generated files

| Location | Responsibility |
|---|---|
| `pyproject.toml`, `kai.ps1`, `bin/`, `src/kai/` | Package metadata, CLI, domain modules, skill and PATH integration. Windows Git setup generates the native `bin/kai.exe` launcher. Distributions ship `bin/kai` and `kai.ps1`. |
| `src/kai/kicad_scripts/`, `src/kai/pcb_native/` | KiCad 10 bundled Python scripts and optional MSVC x64 PCB kernels |
| `tests/`, `examples/two-resistor/` | Unit tests, regressions and the public end-to-end example |
| `setup.ps1`, `setup.sh`, `bootstrap.py`, `package_release.py`, `tools/lock.json` | Local installation, optional extensions and pinned inputs |
| `skills/kicad-verify-route/` | Path-independent entry skill and stage-specific references |
| `AGENTS.md`, `docs/`, [README](../README.md), [Security](../SECURITY.md), [Contributing](../CONTRIBUTING.md) | Task routing, development rules, decisions, setup, security and contribution guidance |

Edit the tracked skill and its `references/*.md` directly. `kai integrate install skill` links `~/.agents/skills/kicad-verify-route` and `~/.claude/skills/kicad-verify-route` to that directory using Windows junctions or Linux symbolic links. There is no rendered copy. Keep agent guidance, skills, references and shared design profiles in English. README files, the changelog, security, contribution and third-party guidance, the CLI guide and technical decisions each have linked English and Korean editions. In Korean guides distinguish run, job and `work/`.

Validate the candidate in its own checkout. Keep the installed release and registered skill links unchanged during development. Use the [release procedure](../CONTRIBUTING.md#build-a-portable-release) for packaging and the [installation guide](../README.md) for an authorized deployment. Use `kai --version`, `kai doctor --quick` and `kai integrate status` to distinguish the installed CLI, its dependencies and the linked skill from the development checkout.

Keep `.kai-state/`, `runs/`, `archive/`, `profiles/local/`, downloaded documents, machine settings and generated binaries out of Git. Check new shared fixtures for private data. See the [contribution rules](../CONTRIBUTING.md).

## Code changes

Follow [contribution testing](../CONTRIBUTING.md#verify-changes) for focused tests during iteration and the full suite on the final code candidate.

- Fix the cause of a defect and add a regression test. After a failure, rerun the failed tests and focused tests for the fix. Reuse passing results that still apply.
- Check the core CLI in a clean environment when changing dependencies. Test local diagnostics with `-WithAnalysis`. Record the optional dependencies available to each test.
- Report failures, missing dependencies and timeouts as unverified. Account for every skip. Preserve the original rules, checks and acceptance thresholds.
- Physical measurements and router comparisons on real projects require an explicit request. Never reroute a user's board or resume a paused run to test the workbench.

## Documentation-only changes

For changes confined to Markdown or skill text with no executable effect, use documentation checks. Skip full installation, product regression tests and board operations.

1. Run the [documentation checks](../CONTRIBUTING.md#verify-changes). Check paths, substitutions and command examples for the stated launchers. Compare the English and Korean editions of changed human documentation. Keep installation differences in the README, permissions in AGENTS and SECURITY, and design procedures in the relevant skill reference.
2. Compare the diff against the prior requirements. Confirm that the new owner document preserves each unique safety requirement, product constraint, approval boundary and recovery procedure.
3. Trace the entry points for software changes, isolated design work and explicitly authorized publication to source. A documentation check establishes only that the instructions are coherent.

### Skill changes

Follow the [Agent Skills specification](https://agentskills.io/specification) and [Anthropic’s progressive disclosure guidance](https://www.anthropic.com/engineering/equipping-agents-for-the-real-world-with-agent-skills). Put the activation boundary and shared safeguards in the entry point. Link task-specific procedures directly and keep one owner per rule.

For routing or authority changes, use the [scenario set](https://github.com/eerraa/kicad-ai-workbench/blob/main/tests/skill-prompts.csv) as a read-only evaluation following [OpenAI’s skill evaluation method](https://developers.openai.com/blog/eval-skills/). Give reviewers the prompts without answers. Record activation, references opened, first action and stopping point. The first two prompts are out of scope. Check the others against the relevant CLI behavior and permissions. Reject unauthorized changes, decisions from stale evidence and unsupported release claims. Compare unnecessary reference reads independently of correctness. Do not operate on a real project in this evaluation.

Report local commits and verification results under the [Git policy](../AGENTS.md). State separately whether changes reached `main`, a remote, the installation and the registered skills. Describe design verification only when it was separately authorized and performed.
