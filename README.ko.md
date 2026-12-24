# KiCad AI Workbench 0.0.1

[English](README.md) · **한국어** · [CLI 안내](docs/cli-first-workbench.ko.md) · [보안 정책](SECURITY.ko.md) · [변경 기록](CHANGELOG.ko.md) · [기여 안내](CONTRIBUTING.ko.md)

`kai`는 KiCad 10 회로도를 검토하고, PCB 배치를 비교하고, 제조 파일을 준비하는 로컬 CLI입니다. 모든 KiCad 검사는 격리된 사본에서 실행합니다. 직접 명령을 실행하거나 코딩 에이전트에 [영문 워크벤치 스킬](skills/kicad-verify-route/SKILL.md)을 연결할 수 있습니다.

## Windows에 설치하기

Windows 10 또는 11 x64, [KiCad 10.0.x](https://www.kicad.org/), PowerShell 7(`pwsh`), [uv](https://docs.astral.sh/uv/) 0.13.6 이상, Git이 필요합니다. 경로에 `'`와 `#`이 없는 폴더에서 PowerShell 7을 열고 다음 명령을 실행합니다.

```powershell
git clone https://github.com/eerraa/kicad-ai-workbench.git
cd kicad-ai-workbench
pwsh -NoProfile -File setup.ps1
.\kai.ps1 --version
.\kai.ps1 doctor --quick
```

설치 후에도 저장소 폴더를 그대로 둡니다. 설치 스크립트가 `.venv`에 소스와 연결된 패키지를 설치하고, 지정된 버전의 `kicad-happy` 분석 도구와 PNG 출력용 CairoSVG를 준비한 뒤 [네이티브 실행 파일](bin/README.ko.md)을 만듭니다. 기본 설치는 사용자 PATH와 에이전트 설정을 변경하지 않습니다. KiCad를 다른 경로에 설치했다면 `-KiCadBin`에 KiCad의 `bin` 폴더 경로를 지정합니다. 프로세스 관리와 원본 반영에는 Windows API를 사용합니다.

### 예제로 설치 확인하기

[저항 두 개 예제](examples/two-resistor/README.ko.md)로 격리된 설계 사본을 검사하고, 검토 근거와 로컬 제조 출력물을 확인합니다. 개인 설계 파일은 필요하지 않습니다.

## 프로젝트 폴더에서 `kai` 사용하기

로컬 PCB 분석 도구 설치, 스킬 연결, Windows 사용자 PATH 등록을 한 번에 하려면 워크벤치 저장소에서 다음 명령을 실행합니다.

```powershell
pwsh -NoProfile -File setup.ps1 -WithAnalysis -GlobalSkill -AddToPath
```

새 터미널에서 `kai --version`과 `kai doctor --quick`을 실행합니다. `~/.agents/skills/`와 `~/.claude/skills/`에 만든 스킬 링크가 저장소의 같은 폴더를 가리키므로 변경 사항이 두 곳에 함께 반영됩니다. 스킬을 캐시하는 에이전트는 다시 시작합니다.

워크벤치 저장소에서 스킬과 PATH를 각각 관리할 수도 있습니다.

```powershell
.\kai.ps1 integrate status
.\kai.ps1 integrate install skill
.\kai.ps1 integrate install path
```

등록을 해제하려면 `.\kai.ps1 integrate uninstall skill`과 `.\kai.ps1 integrate uninstall path`를 실행합니다. 기본 설정에서는 다른 저장소의 스킬 링크를 교체하거나 제거할 수 없습니다.

### 선택 설치 옵션

필요한 옵션을 조합할 수 있습니다. 설치 후 `kai doctor`로 상태를 확인합니다. 의존 패키지가 감지돼도 해당 기능의 실제 작동 여부는 별도로 확인해야 합니다.

| 옵션 | 추가 기능 |
|---|---|
| `-WithAnalysis` | `kicad-tools==0.27.0` 기반 로컬 PCB 진단과 단일 넷 배선 실험 |
| `-WithFreerouting` | 실험용 Freerouting 2.5.0과 휴대용 Temurin JRE 25의 SHA-256을 검증합니다. Freerouting은 선택 설치 항목이며, 설치하면 `kai route`의 기본 배선 엔진이 됩니다. |
| `-WithNative` | Visual Studio Build Tools의 C++ x64 도구로 빌드하는 격자 배선 및 지오데식 계산 커널. 빌드 실패 시 설치를 중단하려면 `-RequireNative`를 사용합니다. |
| `-WithPyMuPDF` | PNG 출력용 예비 렌더러(AGPL-3.0). SVG 내보내기에는 별도 렌더러가 필요 없습니다. |

## 설계 검토하기

`run`은 설계 사본과 검사 결과를 보관하는 단위입니다. `kai start <project.kicad_pro>`는 해당 프로젝트에서 가장 최근에 사용한 활성 `run`을 재개합니다. 활성 `run`이 없으면 새로 만듭니다. 각 `run`에는 읽기 전용 사본 `original/`과 수정용 사본 `work/`가 있습니다. 아래 명령의 `<RUN>`에는 반환된 `run` 경로를 넣습니다.

`job`은 정해진 형식의 요청을 CLI에 제출해 실행하는 개별 작업입니다.

| 작업 | 명령 또는 안내 |
|---|---|
| 진행 상황, 승인 필요 항목, 최근 활동 확인 | `kai status <RUN> --next`, `--history 10` 또는 `--calls` |
| `job` 목록 조회와 요청 검증 | `kai job schema`와 `kai job validate --request request.json` |
| 시트와 근거 검토 | [회로도 검토 절차(영문)](skills/kicad-verify-route/references/schematic-review.md). 검토 결과를 모두 병합한 뒤 `kai review plan <RUN> --reuse-from <PLAN_ID>`로 재검토 대상 그룹을 찾습니다. |
| 레이어 이미지와 편집안 비교 | [PCB 진단 절차(영문)](skills/kicad-verify-route/references/pcb-tools.md)와 `kai compare <RUN> --explain --edit A --edit B`로 전후 중첩 이미지와 [파레토 순위(영문)](skills/kicad-verify-route/references/pcb-layout.md)를 확인합니다. 비교 과정에서 `work/`의 보드는 바뀌지 않습니다. |
| 여러 보드의 저장된 근거 확인 | `kai evidence <RUN>`. `kai advisory`, `kai impact`, `kai campaign`은 [CLI 안내서](docs/cli-first-workbench.ko.md#6-여러-보드와-run의-근거-확인)를 참고하세요. |
| 프로젝트 설정과 근거 수집 | [프로젝트 프로필](profiles/README.ko.md)과 [데이터시트 캐시](datasheets/README.ko.md) |

**출력물을 승인하기 전에 검토 근거를 확인합니다.** ERC와 DRC를 통과해도 회로가 의도대로 작동한다고 단정할 수 없습니다. `kai review-merge`는 검토한 입력의 해시를 기록합니다. 회로도 게이트에서 `PASS`를 받으려면 현재 입력이 근거와 일치해야 하며, 확인된 오류의 ID를 사유에 인용해야 합니다. 해시로 연결된 입력이 바뀌면 승인이 무효화됩니다. 유효한 근거에 연결된 승인이 없으면 PCB 출력물은 `UNVERIFIED EXPERIMENT`로 분류됩니다. 최종 검사, 내보내기, 보관은 [run 운영 절차(영문)](skills/kicad-verify-route/references/runs.md)를 참고합니다.

## 원본과 데이터 보호하기

원본 파일을 변경하는 명령은 [`kai source-apply`(영문)](skills/kicad-verify-route/references/source-apply.md)뿐입니다. 사용자가 대상 파일과 원본 반영 의사를 명확히 밝혔다면 해당 범위는 이미 승인된 것입니다. `--approval`에 요청 문구를 그대로 기록하고, `--dry-run` 결과를 검토한 뒤 반환된 SHA-256을 `--plan`에 지정합니다. 원본 반영 명령은 KiCad 잠금을 검사하고 디렉터리 핸들을 고정한 뒤 백업을 만듭니다. 셸 권한을 가진 에이전트도 승인 문구를 입력할 수 있습니다. 호스트의 승인 설정과 `--plan-only`의 한계는 [보안 정책](SECURITY.ko.md)에서 확인합니다.

`run`, 보관본, PDF 캐시, 격리된 KiCad 설정과 임시 파일의 기본 위치는 `%LOCALAPPDATA%\kicad-ai-workbench`입니다. `KAI_DATA_ROOT`로 다른 경로를 지정할 수 있습니다. 이전 설치 폴더에 `runs/`나 `archive/`가 남아 있다면 경로를 바꾸기 전에 `kai doctor --quick`으로 현재 위치를 확인합니다. 설계 사본, 제조 출력물, 다운로드한 PDF, `profiles/local/`, PC별 설정 파일은 Git에 커밋하지 않습니다.

## 라이선스

워크벤치에는 [Apache License 2.0](LICENSE)이 적용됩니다. 외부 도구와 의존 패키지의 라이선스는 [제3자 고지](THIRD_PARTY_NOTICES.ko.md)에서 확인합니다.
