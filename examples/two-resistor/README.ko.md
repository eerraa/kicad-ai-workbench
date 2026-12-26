# KiCad 10 저항 두 개 예제

[English](README.md) · **한국어** · [설치 안내](../../README.ko.md)

이 예제에서는 A와 GND 사이에 10 kΩ 저항 두 개가 병렬로 연결되어 있습니다. 공칭 합성 저항은 5 kΩ입니다. [검토 예시](review-parts/passives.json)는 이 프로젝트에만 사용합니다.

## Linux에서 화면 없이 검사하기

[설치](../../README.ko.md#linux와-windows-포터블-배포판) 후 워크벤치 최상위 폴더에서 다음 명령을 실행해 공개 예제의 새 run을 만듭니다. run 경로를 표시하고 검사 중 실패가 발생하면 그 단계에서 멈춥니다.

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

해당 run에 저장된 결과를 확인합니다. Linux 예제는 여기서 끝나며 run을 열어 둡니다. 이후 절은 별도 Windows run을 사용합니다.

## Windows에서 사본 검사와 검토하기

워크벤치 최상위 폴더에서 PowerShell 7을 열고 명령을 하나씩 실행합니다. 모든 단계에서 같은 터미널을 사용합니다. `$run`은 예제용으로 새로 만든 `run`의 경로입니다. 명령이 실패하면 먼저 원인을 확인한 뒤 진행합니다.

```powershell
$demo = .\kai.ps1 start examples/two-resistor/two_resistor.kicad_pro --new --name demo | ConvertFrom-Json
$run = $demo.run
.\kai.ps1 verify-source $run
.\kai.ps1 erc $run
.\kai.ps1 netlist $run
.\kai.ps1 drc $run
.\kai.ps1 happy $run
```

## 근거 검토하기

`$run` 아래의 `reports/netlist-work.parsed.json`을 검토 예시와 대조합니다. R1과 R2 모두 10 kΩ이고 양쪽 모두 A와 GND에 연결되어 있어야 합니다. 일치하면 예시를 `run`의 `analysis/deep_review.parts/`에 복사한 뒤 병합합니다.

```powershell
$parts = Join-Path $run 'analysis\deep_review.parts'
New-Item -ItemType Directory -Force -Path $parts | Out-Null
Copy-Item -LiteralPath examples/two-resistor/review-parts/passives.json -Destination $parts
.\kai.ps1 review-merge $run
```

## 릴리스 절차 확인하기

검사 결과를 검토하고 병합이 완료됐는지 확인한 뒤에만 예제의 회로도 승인을 기록합니다. 내보내기 전에 최종 판정과 보고서를 확인합니다.

```powershell
.\kai.ps1 gate $run --status PASS --reason "10k 저항 두 갈래를 넷리스트와 대조하고 KiCad 검사 결과를 검토함"
.\kai.ps1 final $run
.\kai.ps1 report $run
```

최종 판정을 통과했다면 로컬에 JLCPCB 패키지를 만듭니다. `$run` 아래의 `exports/demo-release/manifest.json`에서 `release_status`와 `verified_scope`를 확인합니다. 이 예제의 예상 상태는 `VERIFIED`입니다. 이 상태는 검증 범위를 기록하며 실제 하드웨어 성능까지 보장하지 않습니다.

```powershell
.\kai.ps1 export $run jlcpcb --label demo-release
```

패키지를 확인한 뒤 `run`을 종료해 보관합니다. 종료 시 활성 `run` 폴더는 삭제됩니다.

```powershell
.\kai.ps1 close $run --status done --reason "예제 검증 완료"
```
