# KiCad AI Workbench

[English](README.md) · **한국어** · [CLI 안내](docs/cli-first-workbench.ko.md) · [보안 정책](SECURITY.ko.md) · [변경 기록](CHANGELOG.ko.md) · [기여 안내](CONTRIBUTING.ko.md)

`kai`는 KiCad 10 회로도를 검토하고, PCB 배치를 비교하고, 제조 파일을 준비하는 로컬 CLI입니다. 모든 KiCad 검사는 격리된 사본에서 실행합니다. 직접 명령을 실행하거나 코딩 에이전트에 [영문 워크벤치 스킬](skills/kicad-verify-route/SKILL.md)을 연결할 수 있습니다.

## 실행기와 운영체제별 지원 범위

[GitHub 릴리스](https://github.com/eerraa/kicad-ai-workbench/releases)에서 `-portable.zip`으로 끝나는 파일을 받습니다. [개발](CONTRIBUTING.ko.md)은 별도 Git 작업 폴더에서 진행합니다. 문서의 `kai`는 사용할 설치본의 실행기를 뜻합니다.

| 워크벤치 최상위 폴더 기준 | Windows 포터블 | Windows Git 작업 폴더 | Linux |
|---|---|---|---|
| 설치 버전 확인 | `.\kai.ps1 --version` | `.\kai.ps1 --version` | `./bin/kai --version` |
| 설치 또는 업데이트 | `pwsh -NoProfile -File setup.ps1` | `pwsh -NoProfile -File setup.ps1` | `sh setup.sh` |
| 스킬 연결 | 정션 | 정션 | 심볼릭 링크 |
| 워크벤치의 사용자 PATH 관리 | 미지원 | 선택 | 미지원 |
| job 스키마 조회와 요청 검증 | 지원 | 지원 | 지원 |
| 지속형 job, 네이티브 커널, 예행연습을 포함한 원본 반영 | 지원 | 지원 | 미지원 |

`kai doctor --quick`으로 `install`, `data_root`, `skill.matches_cli`와 운영체제별 지원 기능을 확인합니다. `kai doctor`로 KiCad를 확인하고 Windows에서는 네이티브 커널 등록 상태도 확인합니다. Linux에서 검증한 기본 명령은 `linux_baseline_commands`에 표시됩니다. 첫 검사는 [저항 두 개 예제](examples/two-resistor/README.ko.md)를 따라 진행할 수 있습니다.

## Linux와 Windows 포터블 배포판

ZIP을 쓰기 가능한 전용 폴더에 풉니다. 배포판마다 그 폴더 바로 아래의 `runs/<run-id>/`, `archive/`, `.kai-state/`(비공개 캐시, 하위 도구 설정, 임시 파일)를 사용합니다. run별 임시 파일은 해당 run 안에 둡니다. 실행기는 `KAI_DATA_ROOT`와 예전 설정의 `data_root` 등 저장 경로 지정을 무시합니다. 경로가 안전하지 않거나 쓰기 권한이 없으면 중단합니다. `doctor --quick`으로 절대 경로를 확인합니다.

**Windows**에서는 [Windows 필수 구성 요소](#windows에-설치하기)를 준비하고 압축을 푼 폴더에서 설치합니다. `.\kai.ps1`을 직접 실행합니다. 다른 개발 폴더가 PATH에 등록되어 있으면 `kai`만 입력했을 때 그쪽 실행기가 선택될 수 있습니다.

**Linux**에서는 Python 3, Git, uv 0.13.6 이상, Cairo, KiCad 10.0.x와 같은 버전의 시스템 Python 바인딩을 설치합니다. Debian 13에서 공식 서명된 trixie-backports 저장소를 활성화했다면 관리자가 후보 버전을 확인한 뒤 `apt install -t trixie-backports kicad`로 설치할 수 있습니다. 검사에 데스크톱 세션은 필요하지 않습니다.

```sh
kicad-cli version
/usr/bin/python3 -c 'import pcbnew; print(pcbnew.Version())'
sh setup.sh
./bin/kai doctor --quick
./bin/kai doctor
```

다른 경로는 `--kicad-bin DIR`, `--kicad-python FILE` 또는 `KAI_KICAD_BIN`, `KAI_KICAD_PYTHON`으로 지정합니다. pcbnew는 워크벤치 가상 환경과 분리합니다. 로컬 PCB 분석은 `--with-analysis`, PNG 출력과 PDF 텍스트 추출에 쓰는 예비 모듈(AGPL)은 `--with-pymupdf`를 선택합니다. 설치 중 버전이 고정된 공개 의존성을 내려받으려면 네트워크가 필요합니다.

**이동과 업그레이드** 전에는 실행 중인 명령을 종료하고 전용 폴더 전체를 백업합니다. 새 ZIP의 최상위 폴더 안에 있는 파일과 폴더를 `.kai-portable`까지 포함해 기존 설치 루트에 복사합니다. `runs/`, `archive/`, `.kai-state/`, 비공개 프로필 등 기존 파일은 보존합니다. 대상 폴더에서 필요한 옵션으로 설치 스크립트를 다시 실행합니다. WSL을 포함해 Windows와 Linux 환경은 별도 폴더에 둡니다. 이동한 가상 환경은 다시 만듭니다. 기존 run은 자동으로 가져오거나 이동·삭제하지 않습니다. 이전 run이 있는 설치 폴더를 보존합니다. 이동 후에는 경로, 스킬 연결과 근거를 다시 확인합니다. 사용 중인 폴더와 로그는 공유하지 않습니다.

## Windows에 설치하기

Windows 10 또는 11 x64, [KiCad 10.0.x](https://www.kicad.org/), PowerShell 7(`pwsh`), [uv](https://docs.astral.sh/uv/) 0.13.6 이상, Git이 필요합니다. 경로에 `'`와 `#`이 없는 폴더를 사용합니다. Git 작업 폴더로 설치하려면 PowerShell 7에서 다음 명령을 실행합니다.

```powershell
git clone https://github.com/eerraa/kicad-ai-workbench.git
cd kicad-ai-workbench
pwsh -NoProfile -File setup.ps1
.\kai.ps1 --version
.\kai.ps1 doctor --quick
```

설치 후에도 저장소 폴더를 그대로 둡니다. 설치 스크립트가 `.venv`에 소스와 연결된 패키지를 설치하고, 지정된 버전의 `kicad-happy` 분석 도구와 PNG 출력용 CairoSVG를 준비한 뒤 [네이티브 실행 파일](bin/README.ko.md)을 만듭니다. 기본 설치는 사용자 PATH와 에이전트 설정을 변경하지 않습니다. KiCad를 다른 경로에 설치했다면 `-KiCadBin`에 KiCad의 `bin` 폴더 경로를 지정합니다. 프로세스 관리와 원본 반영에는 Windows API를 사용합니다.

## 호스트 연동 관리

사용할 설치본에서 `kai integrate status`로 실행기와 스킬 연결 위치를 확인합니다. 승인을 받은 뒤 `kai integrate install skill`을 실행하면 `~/.agents/skills/`와 `~/.claude/skills/`에서 같은 스킬 폴더를 참조합니다. 변경 사항은 두 곳에 함께 반영됩니다. 스킬을 캐시하는 에이전트는 다시 시작합니다. 연결 해제에는 `kai integrate uninstall skill`을 사용합니다. 기본 설정에서는 다른 설치본의 스킬 링크를 교체하거나 제거할 수 없습니다.

### Windows Git 작업 폴더 전용

로컬 PCB 분석 도구 설치, 스킬 연결, Windows 사용자 PATH 등록을 한 번에 하려면 워크벤치 저장소에서 다음 명령을 실행합니다.

```powershell
pwsh -NoProfile -File setup.ps1 -WithAnalysis -GlobalSkill -AddToPath
```

PATH만 관리하려면 [Windows 실행기 안내](bin/README.ko.md)를 따릅니다. 새 터미널에서 `kai --version`과 `kai doctor --quick`을 확인합니다.

## Windows 선택 설치 옵션

필요한 옵션을 조합할 수 있습니다. 설치 후 `kai doctor`로 상태를 확인합니다. 의존 패키지가 감지돼도 해당 기능의 실제 작동 여부는 별도로 확인해야 합니다.

| 옵션 | 추가 기능 |
|---|---|
| `-WithAnalysis` | `kicad-tools==0.27.0` 기반 로컬 PCB 진단과 단일 넷 배선 실험 |
| `-WithFreerouting` | 실험용 Freerouting 2.5.0과 휴대용 Temurin JRE 25의 SHA-256을 검증합니다. Freerouting은 선택 설치 항목이며, 설치하면 `kai route`의 기본 배선 엔진이 됩니다. |
| `-WithNative` | Visual Studio Build Tools의 C++ x64 도구로 빌드하는 격자 배선 및 지오데식 계산 커널. 빌드 실패 시 설치를 중단하려면 `-RequireNative`를 사용합니다. |
| `-WithPyMuPDF` | PNG 출력과 PDF 텍스트 추출에 쓰는 예비 모듈(AGPL-3.0). SVG 내보내기에는 별도 렌더러가 필요 없습니다. |

## 데이터시트 PDF 읽기

`kai pdftotext`는 pypdf를 사용합니다. pypdf가 의존 모듈 누락을 보고하면 선택 설치한 PyMuPDF로 일반 텍스트를 추출하고 쪽수를 셀 수 있습니다. 암호 없이 열리고 복사가 허용된 PDF에서만 동작하며, pypdf 캐시를 사용하지 않고 `-layout`을 지원하지 않습니다. `kai doctor --quick`의 `capabilities.pdf_text_fallback.installed_version`에서 설치 버전을 확인하세요. 실제 추출 여부는 `kai pdftotext -f 1 -l 1 part.pdf -`로 첫 쪽을 읽어 확인합니다.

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

**출력물을 승인하기 전에 검토 근거를 확인합니다.** ERC와 DRC를 통과해도 회로가 의도대로 작동한다고 단정할 수 없습니다. `kai review-merge`는 검토한 입력의 해시를 기록합니다. 회로도 게이트에서 `PASS`를 받으려면 현재 입력이 근거와 일치해야 하며, 확인된 오류의 ID를 사유에 인용해야 합니다. 해시로 연결된 입력이 바뀌면 승인이 무효화됩니다. 유효한 근거에 연결된 승인이 없으면 PCB 출력물은 `UNVERIFIED EXPERIMENT`로 분류됩니다. [최종 검사와 내보내기(영문)](skills/kicad-verify-route/references/release.md), [보관 절차(영문)](skills/kicad-verify-route/references/runs.md#closing-and-retention)를 참고합니다.

## 원본과 데이터 보호하기

Windows에서 원본 파일을 변경하는 명령은 [`kai source-apply`(영문)](skills/kicad-verify-route/references/source-apply.md)뿐입니다. 사용자가 대상 파일과 원본 반영 의사를 명확히 밝혔다면 해당 범위는 이미 승인된 것입니다. `--approval`에 요청 문구를 그대로 기록하고, `--dry-run` 결과를 검토한 뒤 반환된 SHA-256을 `--plan`에 지정합니다. 원본 반영 명령은 KiCad 잠금을 검사하고 디렉터리 핸들을 고정한 뒤 백업을 만듭니다. 셸 권한을 가진 에이전트도 승인 문구를 입력할 수 있습니다. 호스트의 승인 설정과 `--plan-only`의 한계는 [보안 정책](SECURITY.ko.md)에서 확인합니다.

설계 사본, 제조 출력물, 다운로드한 PDF, `profiles/local/`, 설정과 실행 데이터는 Git에 커밋하지 않습니다. 개발용 Git 작업 폴더에서만 테스트 격리에 `KAI_DATA_ROOT`를 사용할 수 있습니다.

## 라이선스

워크벤치에는 [Apache License 2.0](LICENSE)이 적용됩니다. 외부 도구와 의존 패키지의 라이선스는 [제3자 고지](THIRD_PARTY_NOTICES.ko.md)에서 확인합니다.
