# CLI와 진입 스킬을 이용한 KiCad 설계 검토

[English](cli-first-workbench.md) · [설치](../README.ko.md) · [도구 선정과 한계](decisions.ko.md) · [변경 기록](../CHANGELOG.ko.md)

`kai`로 검사를 재현하고 [진입 스킬](../skills/kicad-verify-route/SKILL.md)을 참고해 결과를 해석합니다. 검토를 인계받은 사람이 설계 버전과 확인한 요구사항, 남은 결정에 필요한 근거를 추적할 수 있도록 기록합니다.

**run**은 설계별로 격리된 작업 공간입니다. 그 안의 `work/` 디렉터리에 현재 작업 사본을 둡니다. **job**은 run에 연결되어 감독 프로세스가 관리하는 개별 작업입니다. 명령 예시의 `<RUN>`에는 `kai start`가 반환한 경로를 넣습니다. job 요청에는 그 경로의 마지막 디렉터리 이름인 정확한 run ID를 사용합니다. 검사 순서는 [run 운영](../skills/kicad-verify-route/references/runs.md)을, 명시적 승인을 받은 원본 변경은 [원본 반영 절차](../skills/kicad-verify-route/references/source-apply.md)를 따릅니다.

셸 권한은 호스트에서 관리합니다. 제안 문구, 설계 텍스트, 로그와 PDF 인용은 데이터로 취급합니다. [보안 안내](../SECURITY.ko.md)에 설명된 대로 `kai --plan-only`는 `optimize` 등 지정된 동작을 차단합니다. 이 모드에서도 run 데이터는 기록할 수 있습니다. 이 모드를 끄면 `optimize`가 `work/`를 변경할 수 있으므로 실행 전에 명시적인 검토가 필요합니다.

명령 예시의 `kai`를 [현재 설치 방식에 맞는 실행기](../README.ko.md#실행기와-운영체제별-지원-범위)로 바꿉니다. 압축을 푼 폴더에서 Windows는 `.\kai.ps1`, Linux는 `./bin/kai`를 사용합니다. 꺾쇠괄호로 표시한 자리에는 실제 값을 넣습니다.

## 1. 현재 상태 확인

```powershell
kai --version
kai doctor --quick
kai integrate status
kai status <RUN> --next
kai status <RUN> --history 10
kai status <RUN> --calls --call-status error --limit 10
```

`install`, `data_root`, `platform`, `skill.matches_cli`를 확인합니다. 다른 설치 경로가 나오면 run을 시작하기 전에 원하는 실행기로 바꿉니다. 설치가 감지된 패키지도 실제로 실행해야 동작을 확인할 수 있습니다. 기본 설치에는 PNG 렌더링용 CairoSVG가 포함됩니다. 로컬 보드 진단은 Windows에서 `-WithAnalysis`, Linux에서 `--with-analysis`로 추가합니다.

`kai start`와 `kai status <RUN> --next`는 같은 기준으로 다음 단계를 안내합니다. `kai.next/1`에서는 기록된 게이트 판정과 현재 상태를 구분합니다. 예를 들어 `PASS`를 기록한 뒤 회로도 시트를 변경하면 게이트가 무효화될 수 있습니다.

| 필드 | 확인 방법 |
|---|---|
| `consistency` | `busy`나 `unstable`이면 쓰기 작업이 끝나거나 입력이 안정된 뒤 다시 확인합니다. run을 닫다가 중단됐거나 job 감독 프로세스가 사라졌다면 먼저 복구합니다. |
| `ready` | 제안된 작업과 인자가 사용자 요청에 맞는지 확인합니다. 허용된 단계 하나를 실행한 뒤 결과를 읽습니다. |
| `blocked` | 차단된 목표와 이유, 필요한 근거를 확인합니다. 보고서가 없거나 잘렸다면 결과를 확정할 수 없습니다. |
| `review_required` | 표시된 검토 그룹, 후보 또는 게이트 판정을 확인합니다. |
| `approval_required` | 필요한 결정을 받습니다. 이 목록이나 `hint`에 표시된 명령 자체는 권한을 부여하지 않습니다. |

보드 검사를 우선하려면 `--next --focus routing` 또는 `--next --focus placement`를 사용합니다. run 종류에 따라 `schematic`이나 `library`도 선택할 수 있습니다. 이 옵션은 우선순위만 바꿉니다. [라이브러리 run](../skills/kicad-verify-route/references/library.md)은 별도 검사를 따릅니다.

`--history`는 이벤트 1~100건을 반환합니다. `--calls`는 해당 run의 최근 진단 호출 최대 200건을 최신순으로 보여 주며 누계와 오류 분류도 제공합니다. `--tool-name`, `--call-status`, `--limit`(기본 20건)으로 필터링합니다. 원문 인자와 부품명, 예외 메시지는 표시하지 않습니다.

## 2. job 검증과 제출

`kai job schema`로 지원하는 작업, 작업의 영향, 대상 run 종류와 요청 버전을 확인합니다. 개별 작업은 `kai job schema check.erc`처럼 조회합니다. CLI에서 직접 실행할 수 있는 명령의 범위가 더 넓습니다. job 목록에는 임의 셸 명령, 승인과 원본 반영이 포함되지 않습니다.

Linux에서는 `job schema`와 `job validate`로 요청을 검토한 뒤 `./bin/kai erc <RUN> --strict`처럼 승인된 검사를 직접 실행합니다. job 제출과 실행 관리에는 `platform.durable_jobs=true`가 필요합니다.

다음 Windows용 PowerShell 7 예시는 [기본 제공 프로젝트](../examples/two-resistor/README.ko.md)의 새 run을 시작할 권한이 있을 때만 워크벤치 최상위 폴더에서 실행합니다. 이름은 표시용입니다. 첫 번째 명령 묶음은 실제 run ID와 새 요청 ID로 엄격 ERC 요청을 검증한 뒤 job 제출 전에 멈춥니다.

```powershell
$kai = (Resolve-Path -LiteralPath .\kai.ps1 -ErrorAction Stop).Path
& $kai job schema
& $kai job schema check.erc
$demo = & $kai start .\examples\two-resistor\two_resistor.kicad_pro --new --name demo | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or -not $demo.run) { throw 'Could not start the example run' }

$runId = Split-Path -Leaf $demo.run
$request = @{
    schema     = 'kai.job-request/1'
    request_id = [guid]::NewGuid().ToString('N')
    run_id     = $runId
    operation  = 'check.erc'
    parameters = @{
        target = 'work'
        strict = $true
    }
} | ConvertTo-Json -Depth 8 -Compress

$requestFile = Join-Path $demo.run 'scratch/check-erc.json'
Set-Content -LiteralPath $requestFile -Value $request -Encoding utf8NoBOM -ErrorAction Stop
$check = & $kai job validate --request $requestFile | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or $check.valid -ne $true) { throw 'Request validation failed' }
$check
```

`valid` 값과 `unchecked` 목록을 확인합니다. 검증은 run을 예약하지 않으며 후속 검사의 성공을 보장하지 않습니다. 검토 후 이 ERC job을 제출하려면 같은 PowerShell 세션에서 같은 요청을 사용합니다.

```powershell
$receipt = & $kai job submit --request $requestFile | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or -not $receipt.job_id) { throw 'Check the job list before retrying' }
& $kai job list $runId
& $kai job status $runId $receipt.job_id
```

제출 결과는 접수 여부를 알려 줍니다. job이 종료 상태에 도달할 때까지 상태 조회 명령을 반복합니다. 실행 중인 job을 취소하려면 `& $kai job cancel $runId $receipt.job_id`를 사용합니다. 작업이 중단되면 재시도하기 전에 기존 ID로 조회합니다. 원래 ID로 같은 요청을 다시 제출하면 기존 job으로 연결됩니다. `recovery_required`가 표시되면 먼저 복구합니다. 예시를 실행한 뒤에도 결과를 살펴볼 수 있도록 run은 열린 상태로 남습니다.

`validate`와 `submit`은 최대 16 MiB의 UTF-8 JSON 문서 한 건을 받습니다. `kai.ps1`에서는 두 명령에 같은 요청 파일을 지정합니다. 표준 입력을 전달하는 실행기에서는 `--request -`도 사용할 수 있습니다. 중복 키, 알 수 없는 필드와 비유한 수는 거부합니다. job이 진행되는 동안 경로와 잠금, 입력을 다시 확인합니다.

사본 변경을 검토 당시의 입력에 고정하려면 검증 결과의 `bound_request`를 확인한 뒤 그 객체를 제출합니다. 버전 2는 `expected_inputs`에 `work/`, 선택한 편집 사본, 규칙, 정책, 인자와 관련 파일의 정보를 결합합니다. `stale_input`이 표시되면 현재 버전을 다시 확인합니다. 버전 1 요청에는 이 입력 고정 기능이 없습니다.

판정 요약과 연결된 보고서를 읽습니다. 감독 프로세스는 영수증과 종료 결과, 산출물 해시를 검증합니다. 영수증이 없으면 종료 코드가 0이어도 복구가 필요할 수 있습니다. 결과가 1 MiB를 넘으면 `command_output`이 비어 있습니다.

| 확인할 질문 | 근거 |
|---|---|
| job이 끝났나요? | 취소와 시간 초과를 포함한 job 상태와 종료 코드 |
| 어떤 검사를 실행했나요? | `complete`, `partial`, `skipped`, `unavailable`로 표시한 검사 범위 |
| 무엇을 발견했나요? | 위반, 변경된 넷, 누락된 입력에 대한 집계와 상세 보고서 |
| 변경을 채택할 수 있는지 검토해도 되나요? | `blocked`, `needs_review`, `not_evaluated` |

전체 검사를 완료하고도 결함을 발견할 수 있습니다. 이전 결과에 없는 필드는 미확인으로 취급합니다.

스크립트에서 명령을 직접 호출한다면 `kai --json <명령>`을 사용합니다. 종료 코드, 검사 범위, 채택 상태, 집계와 보고서 해시를 담은 `kai.cli-result/1` 문서 한 건을 출력합니다. `coverage`와 `adoption` 필드의 뜻은 위 표와 같습니다. `--json`을 붙이지 않으면 기존 출력이 유지됩니다.

## 3. 회로도 검토

[회로도 검토 절차](../skills/kicad-verify-route/references/schematic-review.md)에서 범위 파일, 검토자 배정, 근거 형식, 병합과 선택적 재사용 규칙을 확인합니다. 요약에서 생략된 부품까지 전체 넷리스트를 사용합니다. 같은 C1에 관한 검토라도 정전용량, 전원 핀 연결, 귀환 경로는 별도 요구사항으로 기록합니다.

```powershell
kai happy <RUN>
kai review images <RUN>
kai review plan <RUN> --spec review/scope.json
```

기본 범위를 사용하려면 `--spec review/scope.json`을 생략합니다. 담당 검토자들이 결과를 제출한 뒤 `kai review-merge <RUN> --plan-id <PLAN_ID>`를 실행합니다. 격리된 검토 항목과 의견이 엇갈린 내용을 확인한 후 게이트를 별도로 판정합니다.

입력이 바뀌면 `kai status <RUN> --next`를 확인합니다. 새 계획을 만들 때 `--reuse-from <PLAN_ID>`를 지정하면 이전에 완료한 검토 중 영향을 받지 않은 그룹을 이월할 수 있습니다. 계획 생성기가 알 수 없는 의존성은 `--recheck <GROUP>`으로 지정합니다. 새 계획은 다시 병합합니다. 채택 검사와 최종 검증은 그대로 적용합니다. 임시 파일은 삭제될 수 있으므로 run을 닫기 전에 판단 근거를 보고서와 검토 파일에 남깁니다.

## 4. 같은 보드를 기준으로 변경 비교

C1을 U1에 더 가깝게 옮기면 디커플링이 개선될까요? 먼저 C1의 값과 역할, 넷 연결을 확인합니다. 관련 핀과 고정 부품, 기구 조건, 중요 넷, 적층, 기준면, 영역 채움과 설계 규칙을 파악합니다. 측정으로 확인할 가설을 정합니다. 다음 거리는 검토 방법을 보여 주기 위한 예시이며 설계 한계값으로 쓸 수 없습니다.

| 사본 | 패드 중심 간 거리 | 새 일반·엄격 DRC 항목 | 귀환 경로 | 판단 |
|---|---:|---|---|---|
| `work/` | 3.8 mm | 기준 | 미확인 | 비교 기준 유지 |
| A | 1.6 mm | 코트야드 위반 1건 | 미확인 | 개선 추천에서 제외 |
| B | 2.1 mm | 없음 | 미확인 | 채택 전 접지 연결 확인 |

B안을 우선 조사합니다. 접지 패드가 고립된 구리 섬에 놓였다면 거리가 짧아졌어도 연결성이 나빠졌으므로 제외합니다. 연결성을 확인해도 실제 전원 무결성은 별도 측정이 필요합니다.

허가된 대안은 [배치·배선 절차](../skills/kicad-verify-route/references/pcb-layout.md)에 따라 준비합니다. 같은 run 안의 쓰기 작업은 순서대로 처리합니다. 편집 사본에서 배선을 시작했다면 파생 사본을 `--edit <LABEL>`로 지정합니다. 이 경우에는 배선 후보 ID를 직접 사용할 수 없습니다.

```powershell
kai compare <RUN> --edit A --edit B --explain --pads U1.1 C1.1
kai compare <RUN> <CANDIDATE_ID> --explain --objective track_length --objective vias
```

- 각 사본을 `work/`와 비교합니다. 변경 객체와 영향 넷, 일반·엄격 DRC 항목 식별자, 접지 귀환과 정책 검사를 확인합니다. 위반 수가 그대로여도 새 위반이 있을 수 있습니다. 부품 중심 거리, 패드 중심 거리, 실제 배선 길이를 구분합니다. 미연결 상태에서는 연결 경로 길이를 확인할 수 없습니다.
- 기본 파레토 목표는 배선 길이와 비아 수, 요청한 경우 패드 거리의 최소화입니다. `--objective`를 반복해 `track_length`, `vias`, `segments`, `pad_distance_mm`(`--pads` 필요)을 선택합니다. 모든 선택 목표에서 같거나 낫고 하나 이상에서 더 나은 안이 상대 안보다 우위에 있습니다. 길이는 줄고 비아는 늘었다면 두 값의 상충 관계를 제시합니다.
- 그룹마다 검사 범위가 같은 안끼리 비교합니다. 제외 사유와 `measurements_only` 결과를 확인합니다. 기존 오류나 패리티 항목의 DRC 식별자가 같으면 순위에서 제외된 상태로 `shared_measurements`에서 측정값만 비교할 수 있습니다. 미연결 항목은 계속 보류 사유입니다. 순위로 후보를 승인하지 않습니다.
- `--no-overlay`를 지정하지 않았다면 좌표를 맞춘 전후 중첩 그림과 위치 누락 표시를 확인합니다. 변경 UUID와 반례, 미확인 검사, 복구 기준점을 기록합니다. 기준이나 후보가 바뀌면 다시 비교합니다.
- 규칙, 시트나 라이브러리가 `work/`와 다른 사본은 순위에 넣지 않습니다. 보고서에서 회로도의 부품과 연결 변경을 포함한 차이를 하나씩 확인할 수 있으며 길이, 비아와 변경된 넷은 `context_measurements`에 표시됩니다. 이 수치로는 개선 여부를 판단할 수 없습니다. `--explain` 없이 비교할 때는 `current`로 표시된 행만 사용합니다.
- 금지 영역의 제한을 풀거나 패드 랜드를 새로 자르거나 더 줄이는 변경은 항목별로 표시됩니다. 이런 변경이 있는 배선 후보와 엄격 검사를 적용한 편집은 거부하며, 승인해도 채택할 수 없습니다. 엄격 검사를 적용하지 않은 수동 편집은 사용자가 항목마다 승인한 뒤 반영할 수 있습니다.
- `kai edit --check`는 넷이 바뀐 패드를 모두 표시하며, 풋프린트 안에 같은 번호의 패드가 여럿이면 UUID를 함께 적습니다. 번호가 바뀐 패드도 알려 줍니다. 서로 구분할 수 없는 패드는 변경 없음으로 처리하지 않고 불확실하다고 표시합니다. 엄격 DRC 결과는 새로 생긴 위반과, 관련 항목을 이번 수정이 건드려 다시 확인해야 하는 기존 위반으로 나누어 표시합니다. 예: `109 to review: 13 new, 96 known items touched by this edit`. 기존 위반에는 항목이 어떻게 바뀌었는지와 KiCad 측정값이 나빠졌는지를 함께 적습니다. 한 줄은 프로젝트가 무시하는 검사만 `work/`와 비교한 결과입니다. 수정 전 복사본의 기준선이 있으면 모든 검사를 실행 시작 시점과 비교한 줄도 나옵니다. 이 비교에 회로도 일치 검사까지 넣으려면 `--check --strict`로 실행합니다.

USB 주변 변경만 조사한다면 같은 채움 조건으로 `kai pcb dump`를 두 번 실행하고 `kai pcb diff`로 대조합니다. job 요청에서 이에 해당하는 작업 이름은 `pcb.dump`와 `pcb.diff`입니다. 의도한 범위 밖의 변경도 확인합니다. `kai pcb connectivity`와 DRC를 실행하고, 조건이 정의되어 있으면 교차와 귀환 경로도 검사합니다. `kai pcb render`로 같은 배율의 그림을 만듭니다. 직전 단계에서 받은 산출물 경로와 해시를 사용합니다. 요청한 범위를 확인했거나 대상이 불확실하거나 반복해도 새 근거가 없으면 멈춥니다.

회로도 연결이 끊겨 `kai pcb sync`에서 `reference_collision`이 발생하면 `kai pcb relink <RUN> <LABEL>`로 복구 계획을 미리 봅니다. [연결 복구 검사](../skills/kicad-verify-route/references/pcb-edits.md)에 따라 번호가 바뀐 부품과 구별하기 어려운 후보를 확인한 뒤 `--apply <PLAN_SHA256>`으로 편집 사본에 계획을 적용합니다. 참조 번호가 같다는 사실만으로 같은 부품이라고 판단할 수 없습니다. 입력이 바뀌면 다시 미리 봅니다. 연결이 올바르면 같은 사본에 `kai pcb sync <RUN> <LABEL> --continue`를 실행합니다.

## 5. 로컬 진단 해석

[PCB 도구 문서](../skills/kicad-verify-route/references/pcb-tools.md)에서 인자와 출력 경로를 확인합니다. 선택 설치하는 분석기는 별도 사본과 지정된 함수만 사용하며 시간과 메모리를 제한합니다. 이 조치만으로 운영체제 차원의 네트워크 격리를 보장할 수는 없습니다.

| 명령 | 확인할 내용 |
|---|---|
| `kai pcb inspect` | 보드 요약, 객체와 레이어 필터, 미배선 넷과 부분 연결을 확인합니다. 분리된 패드 집합과 영역 채움은 따로 확인합니다. |
| `kai pcb clearance` | 객체 쌍과 레이어, 간격, 측정점을 확인합니다. 모델에는 영역 구리가 빠집니다. 규칙을 모르면 분석 원문이 통과로 표시해도 `UNVERIFIABLE`입니다. |
| `kai pcb mistakes` | 지원 분류, 수행한 검사와 누락을 확인합니다. `--list-categories`는 보드 없이도 동작합니다. 분석 결과가 다르면 출처와 함께 보존합니다. |
| `kai pcb placement analyze` | 가중치, 추정값과 생략한 분류를 확인합니다. 고정 버전 분석기는 비활성 검사에 100점을 부여합니다. 검사 범위가 다르면 원점수 합계를 비교하지 않습니다. |
| `kai pcb placement suggest` | 부품별 제안을 검토합니다. 적용 전에 원점, 고정 부품, 제약과 실측값을 확인합니다. |
| `kai pcb path` | 선택한 패드에서 첫 접점과 각 대상까지의 배선 길이, 비아, 우회, 가지와 루프를 확인합니다. 영역 구리에는 경로 길이가 없습니다. |
| `kai pcb coverage` | 지정한 기준층을 벗어난 배선 길이와 층 전환 지점에서 가장 가까운 기준면 연결을 확인합니다. 평면 형상만 비교하므로 임피던스는 알 수 없습니다. |
| `kai pcb assembly` | 프로젝트 프로필에 적은 플러그, 프로브, 높이 제한, 전원 루프와 누락된 3D 모델, 겹친 구멍, 지정한 방열 패드의 솔더 페이스트를 확인합니다. 치수가 빠지면 결과는 미완료로 남습니다. 모델 목록에는 문제가 있는 항목만 나오고, 장착하는 풋프린트의 수는 상태별(찾음, 없음, 숨김, 읽을 수 없음, 확인 못 함)로 함께 표시합니다. `--all-models`는 전체를 보여 줍니다. |
| `kai pcb lands` | KiCad가 플롯하는 마스크와 페이스트 개구를 기준으로 구멍에서 납땜 가능한 패드 구리와 솔더 페이스트까지의 거리, 솔더 마스크 웹의 폭, 프로필에 적은 단자가 패드에 걸치는 비율을 측정합니다. 가장 가까운 객체 쌍과 수치만 표시하며 합격 여부는 판정하지 않습니다. 도금 전 드릴 지름은 알 수 없습니다. |
| `kai pcb nc-copper` | 미연결(NC) 넷에 있거나 넷이 없는 배선, 비아, 영역 채움, 서로 이어진 고정 탭과 다른 구리에 닿은 구리 도형을 찾습니다. 검토용 목록이며 구리를 지워도 된다는 뜻이 아닙니다. 납땜 강도도 알 수 없습니다. |
| `kai pcb assign` | 컨트롤러 핀, 매트릭스 셀과 LED 순서를 바꿨을 때의 추정값을 비교합니다. 후보에 순위를 매기지 않으며 회로도, 보드와 펌웨어를 바꾸지 않습니다. |
| `kai pcb assign-check` | 직접 고친 뒤 `kai edit --check`로 검사한 회로도가 선택한 후보와 같은지 확인합니다. 빠진 핀, 추가된 핀과 다르게 연결된 핀을 표시합니다. |
| `kai review gallery` | 레이어, 변경 전후, 변경 사항과 저장된 검사 결과 표시, 누락된 3D 모델을 볼 수 있는 오프라인 HTML 페이지입니다. 보드 도면이 들어 있으므로 소유자가 동의한 경우에만 공유합니다. |
| `kai review gallery-index` | 여러 run의 완성된 갤러리를 한 페이지에서 연결합니다. 보드 해시, 보드가 아직 최신인지, 게이트와 최종 판정 상태를 함께 보여 줍니다. 만든 시점의 상태이므로 변경 후에는 다시 만듭니다. |
| `kai review images` | 시트 인스턴스, 레이어, 테마, 흑백 설정과 출력 해시를 확인합니다. 매니페스트에서 누락된 그림을 확인합니다. SVG만 필요하면 `--formats svg`를 사용합니다. |
| `kai pcb route-experiment` | 별도 사본에서 단일 넷을 시험합니다. 다시 읽은 구리, 패드 연결, 변경 범위와 DRC를 검증합니다. 시험 결과를 직접 채택할 수 없습니다. |

## 6. 여러 보드와 run의 근거 확인

`kai drc`가 깨끗해도 제외된 위반, 무시된 검사, `severity ignore`를 쓴 사용자 규칙, 잘린 패드 랜드와 분석기 지적은 남아 있을 수 있습니다. 다음 명령으로 이런 근거를 한곳에서 확인하고 공용 파일 변경이 어디까지 영향을 주는지 살펴봅니다. 설계를 승인하거나 판정을 바꾸는 명령은 없습니다.

| 명령 | 확인할 내용 |
|---|---|
| `kai evidence <RUN> [<RUN> ...]` | 저장된 최종 판정, 게이트, DRC, ERC, 엄격 검사와 분석기 결과를 나란히 봅니다. 상태는 `current`, `stale`, `not_run`, `incomplete`, `unreadable`로 구분합니다. `refresh`에서 갱신할 명령을 확인합니다. `--items`는 결정이 필요한 지적부터 나열하고 `--only <STATE>`로 거를 수 있습니다. |
| `kai evidence <RUN> --since <RUN>` | 같은 보드의 다른 run과 비교해 엄격 DRC에서 새로 생기거나 사라진 위반을 봅니다. 종료 코드 1은 두 결과를 비교하지 못했다는 뜻입니다. |
| `kai drc <RUN> --strict` | 무시된 검사 때문에 드러나지 않은 위반을 임시 사본에서 찾습니다. `severity ignore`를 쓴 사용자 규칙은 여기서도 위반을 숨기므로 `ignoring_custom_rules`에 따로 표시합니다. 처음 수정하기 전에 실행하면 그 결과를 기준선으로 보존하고, 이후 실행부터 새로 생기거나 사라진 위반을 `since_start`에 표시합니다. |
| `kai advisory <RUN>` | 분석기의 금지 영역, 코트야드와 미배선 지적을 정확한 형상과 대조해 확인, 반박, 미해결로 나눕니다. 나머지 지적은 열린 상태로 둡니다. |
| `kai disposition <RUN> <ID> --as <CATEGORY> --reason "<decision>" --author "<who decided>"` | 항목 하나에 대한 소유자의 결정을 `retained`(유지), `explained`(문제 아님), `to-measure`(측정 필요) 중 하나로 작성자와 이유와 함께 기록합니다. 그 항목의 입력이나 선언한 조립 구성이 바뀌면 만료됩니다. |
| `kai evidence <RUN> --template` | 아직 결정하지 않은 지적마다 한 행씩 있는 결정 파일을 출력합니다. 분류, 작성자와 이유는 소유자가 채우도록 비어 있습니다. |
| `kai disposition <RUN> --batch <FILE> [--record <SHA256>]` | 결정 파일을 검사하고 기록할 내용을 보여 주며 아무것도 쓰지 않습니다. 이 미리보기의 `batch_sha256`을 넣으면 모든 행을 한 번에 기록합니다. 근거가 바뀌었거나 중복되거나 빠진 값이 있는 행이 하나라도 있으면 파일 전체를 거부합니다. 같은 명령을 다시 실행해도 바뀌는 것은 없습니다. |
| `kai verify-source <RUN>` | 원본이 run을 만들 때 복사한 상태 그대로인지 확인합니다. 승인받은 반영이라도 복사했던 파일을 바꿨다면 종료 코드는 1이고, 새 파일만 추가했다면 0입니다. `source_state`가 `identical`(같음), `approved_changes`(승인된 변경만 있음), `drift`(기록에 없는 변경), `unverifiable`(확인 불가)을 구분합니다. |
| `kai impact <RUN>` | 변경한 심볼, 풋프린트나 3D 모델을 사용하는 프로젝트와 run을 원본에 반영하기 전에 확인합니다. 종료 코드 1은 확인하지 못한 항목이 있다는 뜻입니다. |
| `kai start <SOURCE> --new --successor-of <RUN> --reason "<why>"` | 다른 run이 공용 파일을 원본에 반영한 뒤 새 run을 시작합니다. 게이트나 판정은 물려받지 않습니다. |
| `kai campaign <FILE>` | 한 변경에 속한 여러 run의 상태와 다음 명령을 봅니다. 다른 run이 쓰는 파일을 반영한 run은 마지막에 닫습니다. |

저장된 DRC, ERC와 넷리스트 결과는 현재 설치된 KiCad를 기준으로 합니다. KiCad를 업데이트하면 `stale`로 바뀌고 `kai status <RUN> --next`가 다시 실행할 검사를 안내합니다.

검증된 릴리스 상태는 라이브러리에도 영향을 받습니다. 마지막 `kai final` 이후 `work/`의 심볼, 풋프린트나 라이브러리 표가 바뀌면 내보낸 결과는 더 이상 `VERIFIED`가 아닙니다. 승인된 변경에 한 번만 쓸 수 있는 계획 해시는 [원본 반영 절차](../skills/kicad-verify-route/references/source-apply.md)에서 확인합니다.

[GitHub 회귀 시험](https://github.com/eerraa/kicad-ai-workbench/tree/main/tests)에는 두 저항의 패드 거리가 10 mm에서 6 mm로 줄지만 연결이 끊기는 변경 사례가 있습니다. 비교 기능은 이 변경을 거부합니다. 이런 예제로 도구의 동작을 확인할 수 있습니다. 사용자 보드의 검증은 별도로 진행해야 합니다.
