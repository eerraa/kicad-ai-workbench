# Two-resistor example for KiCad 10

**English** · [한국어](README.ko.md) · [Installation](../../README.md)

This project connects two 10 kΩ resistors in parallel between A and GND. Their nominal equivalent resistance is 5 kΩ. The [sample review](review-parts/passives.json) applies only to this example.

## Linux headless checks

After [setup](../../README.md#portable-releases-on-linux-and-windows), run this from the workbench root to create a fresh run of the public example. The commands print the run path and stop at the first failure.

```sh
run=$(./bin/kai start "$PWD/examples/two-resistor/two_resistor.kicad_pro" --new --name demo |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["run"])') &&
printf '%s\n' "$run" &&
./bin/kai verify-source "$run" &&
./bin/kai erc "$run" &&
./bin/kai netlist "$run" &&
./bin/kai drc "$run" &&
./bin/kai status "$run" --next
```

Inspect the saved results in that run. This Linux example ends here and leaves the run open. The remaining sections use a separate Windows run.

## Windows checks and review

Run each command from the workbench root in PowerShell 7. Keep the same terminal open for all steps. Stop and investigate any failed command before continuing.

```powershell
$demo = .\kai.ps1 start examples/two-resistor/two_resistor.kicad_pro --new --name demo | ConvertFrom-Json
$run = $demo.run
.\kai.ps1 verify-source $run
.\kai.ps1 erc $run
.\kai.ps1 netlist $run
.\kai.ps1 drc $run
.\kai.ps1 happy $run
```

## Review the evidence

Check `reports/netlist-work.parsed.json` under `$run` against the sample. Both R1 and R2 should be 10 kΩ, and both should connect to A and GND. If they match, copy the sample into this run and merge it.

```powershell
$parts = Join-Path $run 'analysis\deep_review.parts'
New-Item -ItemType Directory -Force -Path $parts | Out-Null
Copy-Item -LiteralPath examples/two-resistor/review-parts/passives.json -Destination $parts
.\kai.ps1 review-merge $run
```

## Check the release flow

Only after you have checked the results and confirmed a complete merge, record the schematic approval for this example. Inspect the final verdict and report before exporting.

```powershell
.\kai.ps1 gate $run --status PASS --reason "Checked both 10k branches against the netlist and reviewed the KiCad checks"
.\kai.ps1 final $run
.\kai.ps1 report $run
```

With a passing verdict, generate a local JLCPCB package. Check `release_status` and `verified_scope` in `exports/demo-release/manifest.json` under `$run`. Expect `VERIFIED` for this example. This records the scope of the checks and provides no guarantee of hardware performance.

```powershell
.\kai.ps1 export $run jlcpcb --label demo-release
```

After inspecting the package, archive the run. Closing removes the active copy.

```powershell
.\kai.ps1 close $run --status done --reason "Example verification complete"
```
